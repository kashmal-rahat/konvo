// @vitest-environment node
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { build as viteBuild } from "vite";
import { describe, expect, it, vi } from "vitest";
import {
  defaultWorkletUrl,
  isVoiceCaptureSupported,
  mapGetUserMediaError,
  MicCaptureError,
  startMicCapture,
} from "../../../src/voice/capture.js";
import {
  FakeAudioContext,
  FakeAudioWorkletNode,
  FakeMediaStream,
  FakeMediaStreamTrack,
} from "./fakes.js";

function makeDomError(name: string, message = name): Error {
  const err = new Error(message);
  err.name = name;
  return err;
}

describe("voice capture (AC 4 & F32)", () => {
  it("checks browser support for secure context, mediaDevices, and AudioWorklet", () => {
    const dummyMedia = { getUserMedia: vi.fn() };
    const dummyCtor = function Dummy() {
      /* noop */
    };
    expect(
      isVoiceCaptureSupported({
        isSecureContext: true,
        mediaDevices: dummyMedia,
        audioContextCtor: dummyCtor,
        audioWorkletNodeCtor: dummyCtor,
      })
    ).toBe(true);

    expect(
      isVoiceCaptureSupported({
        isSecureContext: false,
        mediaDevices: dummyMedia,
        audioContextCtor: dummyCtor,
        audioWorkletNodeCtor: dummyCtor,
      })
    ).toBe(false);

    expect(
      isVoiceCaptureSupported({
        isSecureContext: true,
        mediaDevices: undefined,
        audioContextCtor: dummyCtor,
        audioWorkletNodeCtor: dummyCtor,
      })
    ).toBe(false);

    expect(
      isVoiceCaptureSupported({
        isSecureContext: true,
        mediaDevices: dummyMedia,
        audioContextCtor: dummyCtor,
        audioWorkletNodeCtor: undefined,
      })
    ).toBe(false);
  });

  it("maps every getUserMedia error name to the V5.1 UI error code", () => {
    expect(mapGetUserMediaError(makeDomError("NotAllowedError"))).toBe("mic_blocked");
    expect(mapGetUserMediaError(makeDomError("NotFoundError"))).toBe("mic_missing");
    expect(mapGetUserMediaError(makeDomError("NotReadableError"))).toBe("mic_in_use");
    expect(mapGetUserMediaError(makeDomError("OverconstrainedError"))).toBe("mic_failed");
    expect(mapGetUserMediaError(new Error("boom"))).toBe("mic_failed");
    expect(mapGetUserMediaError("plain string")).toBe("mic_failed");
    expect(mapGetUserMediaError(new MicCaptureError("unsupported"))).toBe("unsupported");
  });

  it("requests exact audio constraints and forwards worklet frames", async () => {
    const ctx = new FakeAudioContext();
    const track = new FakeMediaStreamTrack();
    const stream = new FakeMediaStream([track]);
    const workletNode = new FakeAudioWorkletNode("riverbend-voice-capture");
    const getUserMedia = vi.fn(() => Promise.resolve(stream as unknown as MediaStream));
    const received: { byteLength: number; rms: number }[] = [];
    const onTrackEnded = vi.fn();

    const session = await startMicCapture({
      context: ctx as unknown as AudioContext,
      onFrame: (f) => received.push({ byteLength: f.pcm.byteLength, rms: f.rms }),
      onTrackEnded,
      getUserMedia,
      createWorkletNode: () => workletNode as unknown as AudioWorkletNode,
      isSecureContext: true,
      hasMediaDevices: true,
    });

    expect(getUserMedia).toHaveBeenCalledWith({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
      },
    });
    expect(ctx.addModuleUrls).toHaveLength(1);
    expect(ctx.addModuleUrls[0]).toMatch(/riverbend-voice-capture\.js$/);
    expect(ctx.createdGains).toHaveLength(1);
    expect(ctx.createdGains[0]!.gain.value).toBe(0);

    workletNode.port.emit({ pcm: new ArrayBuffer(2048), rms: 0.25 });
    expect(received).toEqual([{ byteLength: 2048, rms: 0.25 }]);

    session.stop();
    expect(track.stop).toHaveBeenCalledTimes(1);
    expect(workletNode.disconnected).toBe(true);
    expect(ctx.createdMediaSources[0]!.disconnected).toBe(true);
    expect(ctx.createdGains[0]!.disconnected).toBe(true);
    expect(onTrackEnded).not.toHaveBeenCalled();
  });

  it("throws unsupported when insecure, missing mediaDevices, or missing audioWorklet", async () => {
    const ctx = new FakeAudioContext();
    await expect(
      startMicCapture({
        context: ctx as unknown as AudioContext,
        onFrame: vi.fn(),
        onTrackEnded: vi.fn(),
        isSecureContext: false,
        hasMediaDevices: true,
      })
    ).rejects.toMatchObject({ code: "unsupported" });

    await expect(
      startMicCapture({
        context: ctx as unknown as AudioContext,
        onFrame: vi.fn(),
        onTrackEnded: vi.fn(),
        isSecureContext: true,
        hasMediaDevices: false,
      })
    ).rejects.toMatchObject({ code: "unsupported" });

    const noWorkletCtx = new FakeAudioContext({ hasAudioWorklet: false });
    await expect(
      startMicCapture({
        context: noWorkletCtx as unknown as AudioContext,
        onFrame: vi.fn(),
        onTrackEnded: vi.fn(),
        getUserMedia: vi.fn(),
        isSecureContext: true,
        hasMediaDevices: true,
      })
    ).rejects.toMatchObject({ code: "unsupported" });
  });

  it("maps NotAllowedError, NotFoundError, NotReadableError, and unknown errors", async () => {
    const cases: [string, string][] = [
      ["NotAllowedError", "mic_blocked"],
      ["NotFoundError", "mic_missing"],
      ["NotReadableError", "mic_in_use"],
      ["SecurityError", "mic_failed"],
    ];

    for (const [domName, expectedCode] of cases) {
      const ctx = new FakeAudioContext();
      await expect(
        startMicCapture({
          context: ctx as unknown as AudioContext,
          onFrame: vi.fn(),
          onTrackEnded: vi.fn(),
          getUserMedia: vi.fn(() => Promise.reject(makeDomError(domName))),
          isSecureContext: true,
          hasMediaDevices: true,
        })
      ).rejects.toMatchObject({ code: expectedCode });
    }
  });

  it("is cancellable while the permission prompt is pending and stops late-arriving tracks at once", async () => {
    const ctx = new FakeAudioContext();
    const controller = new AbortController();
    let resolvePrompt!: (stream: MediaStream) => void;
    const promptPromise = new Promise<MediaStream>((resolve) => {
      resolvePrompt = resolve;
    });

    const capturePromise = startMicCapture({
      context: ctx as unknown as AudioContext,
      onFrame: vi.fn(),
      onTrackEnded: vi.fn(),
      signal: controller.signal,
      getUserMedia: () => promptPromise,
      isSecureContext: true,
      hasMediaDevices: true,
    });

    controller.abort();
    await expect(capturePromise).rejects.toMatchObject({ name: "AbortError" });

    // Permission is granted AFTER cancel -> tracks must be stopped immediately.
    const lateTrack = new FakeMediaStreamTrack();
    resolvePrompt(new FakeMediaStream([lateTrack]) as unknown as MediaStream);
    await Promise.resolve();
    await Promise.resolve();
    expect(lateTrack.stop).toHaveBeenCalledTimes(1);
    expect(ctx.addModuleUrls).toHaveLength(0);
  });

  it("stops tracks if cancelled while audioWorklet.addModule is pending", async () => {
    const ctx = new FakeAudioContext();
    let resolveAddModule!: () => void;
    ctx.addModuleImpl = () =>
      new Promise<void>((resolve) => {
        resolveAddModule = resolve;
      });

    const track = new FakeMediaStreamTrack();
    const controller = new AbortController();

    const capturePromise = startMicCapture({
      context: ctx as unknown as AudioContext,
      onFrame: vi.fn(),
      onTrackEnded: vi.fn(),
      signal: controller.signal,
      getUserMedia: () =>
        Promise.resolve(new FakeMediaStream([track]) as unknown as MediaStream),
      isSecureContext: true,
      hasMediaDevices: true,
    });

    // Wait a tick for addModule to begin
    await Promise.resolve();
    await Promise.resolve();
    controller.abort();

    await expect(capturePromise).rejects.toMatchObject({ name: "AbortError" });
    expect(track.stop).toHaveBeenCalledTimes(1);
    resolveAddModule();
  });

  it("notifies onTrackEnded once and cleans up when a live track ends mid-call", async () => {
    const ctx = new FakeAudioContext();
    const track = new FakeMediaStreamTrack();
    const workletNode = new FakeAudioWorkletNode("riverbend-voice-capture");
    const onTrackEnded = vi.fn();

    await startMicCapture({
      context: ctx as unknown as AudioContext,
      onFrame: vi.fn(),
      onTrackEnded,
      getUserMedia: () =>
        Promise.resolve(new FakeMediaStream([track]) as unknown as MediaStream),
      createWorkletNode: () => workletNode as unknown as AudioWorkletNode,
      isSecureContext: true,
      hasMediaDevices: true,
    });

    track.simulateEnded();
    track.simulateEnded();

    expect(onTrackEnded).toHaveBeenCalledTimes(1);
    expect(workletNode.disconnected).toBe(true);
    expect(track.stop).toHaveBeenCalledTimes(1);
  });

  it("keeps the worklet file name in a variable so Vite never inlines a data: URL (F32)", () => {
    const url = defaultWorkletUrl();
    expect(url.startsWith("data:")).toBe(false);
    expect(url.endsWith("/riverbend-voice-capture.js")).toBe(true);

    const src = readFileSync(
      resolve(import.meta.dirname, "../../../src/voice/capture.ts"),
      "utf-8"
    );
    expect(src).not.toMatch(/new\s+URL\(\s*["'][^"']*riverbend-voice-capture\.js["']/);
    expect(src).toMatch(/new\s+URL\(\s*WORKLET_FILE\s*,\s*import\.meta\.url\s*\)/);
  });

  it("produces no inline data: URL when bundled by Vite in ES library mode (F32)", async () => {
    const result = await viteBuild({
      configFile: false,
      logLevel: "silent",
      build: {
        write: false,
        target: "es2022",
        lib: {
          entry: resolve(import.meta.dirname, "../../../src/voice/capture.ts"),
          formats: ["es"],
          fileName: () => "capture-check.js",
        },
      },
    });
    const outputs = Array.isArray(result) ? result : [result];
    let code = "";
    for (const bundle of outputs) {
      if ("output" in bundle) {
        for (const chunk of bundle.output) {
          if (chunk.type === "chunk") {
            code += chunk.code;
          }
        }
      }
    }
    expect(code).toContain("riverbend-voice-capture.js");
    expect(code).toContain("import.meta.url");
    expect(code).not.toContain("data:");
  });
});
