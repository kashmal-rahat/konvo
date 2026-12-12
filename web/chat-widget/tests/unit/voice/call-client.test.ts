import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { VoiceCallClient } from "../../../src/voice/call-client.js";
import { encodeAudioDownFrame } from "../../../src/voice/protocol.js";
import {
  FakeAudioContext,
  FakeAudioWorkletNode,
  FakeMediaStream,
  FakeMediaStreamTrack,
  FakeWebSocket,
  makePcm16Silence,
} from "./fakes.js";

interface TestRig {
  client: VoiceCallClient;
  pageTarget: EventTarget;
  contexts: FakeAudioContext[];
  sockets: FakeWebSocket[];
  tracks: FakeMediaStreamTrack[];
  worklets: FakeAudioWorkletNode[];
  events: { type: string; detail: unknown }[];
  now: { value: number };
  setGetUserMedia: (fn: (c: MediaStreamConstraints) => Promise<MediaStream>) => void;
}

function createRig(options?: {
  isSecureContext?: boolean;
  hasMediaDevices?: boolean;
  outputLatency?: number;
  maxBufferedBytes?: number;
  endWaitMs?: number;
}): TestRig {
  const pageTarget = new EventTarget();
  const contexts: FakeAudioContext[] = [];
  const sockets: FakeWebSocket[] = [];
  const tracks: FakeMediaStreamTrack[] = [];
  const worklets: FakeAudioWorkletNode[] = [];
  const events: { type: string; detail: unknown }[] = [];
  const now = { value: 1000 };

  let gumImpl: (constraints: MediaStreamConstraints) => Promise<MediaStream> = () => {
    const track = new FakeMediaStreamTrack();
    tracks.push(track);
    return Promise.resolve(new FakeMediaStream([track]) as unknown as MediaStream);
  };

  const client = new VoiceCallClient({
    wsUrl: "wss://clinic.example.com/v1/chat/sessions/current/voice",
    pageTarget,
    isSecureContext: options?.isSecureContext ?? true,
    hasMediaDevices: options?.hasMediaDevices ?? true,
    maxBufferedBytes: options?.maxBufferedBytes,
    endWaitMs: options?.endWaitMs,
    now: () => now.value,
    createAudioContext: () => {
      const ctx = new FakeAudioContext({
        state: "suspended",
        outputLatency: options?.outputLatency ?? 0,
      });
      contexts.push(ctx);
      return ctx as unknown as AudioContext;
    },
    createWebSocket: (url: string) => {
      const ws = new FakeWebSocket(url);
      sockets.push(ws);
      return ws as unknown as WebSocket;
    },
    getUserMedia: (constraints) => gumImpl(constraints),
    createWorkletNode: (_ctx, name) => {
      const node = new FakeAudioWorkletNode(name);
      worklets.push(node);
      return node as unknown as AudioWorkletNode;
    },
  });

  for (const type of [
    "status",
    "state",
    "caller-caption",
    "agent-caption",
    "proposal",
    "outcome",
    "error",
  ]) {
    client.addEventListener(type, (ev) => {
      events.push({ type, detail: (ev as CustomEvent).detail });
    });
  }

  return {
    client,
    pageTarget,
    contexts,
    sockets,
    tracks,
    worklets,
    events,
    now,
    setGetUserMedia: (fn) => {
      gumImpl = fn;
    },
  };
}

describe("VoiceCallClient (AC 4, AC 5, AC 6)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("creates and resumes AudioContext synchronously before first await and only opens WS after mic succeeds (F27)", async () => {
    const rig = createRig();
    let resolveGum!: (stream: MediaStream) => void;
    const track = new FakeMediaStreamTrack();
    rig.tracks.push(track);
    rig.setGetUserMedia(
      () =>
        new Promise<MediaStream>((resolve) => {
          resolveGum = resolve;
        })
    );

    const startPromise = rig.client.start();

    // Before first await resolves: AudioContext already created and resume() already called!
    expect(rig.contexts).toHaveLength(1);
    expect(rig.contexts[0]!.resumeCount).toBe(1);
    expect(rig.sockets).toHaveLength(0);
    expect(rig.events).toEqual([{ type: "status", detail: { status: "connecting" } }]);

    resolveGum(new FakeMediaStream([track]) as unknown as MediaStream);
    await startPromise;

    expect(rig.sockets).toHaveLength(1);
    expect(rig.sockets[0]!.binaryType).toBe("arraybuffer");
  });

  it("does not open a WebSocket when microphone permission is refused and cleans up AudioContext", async () => {
    const rig = createRig();
    rig.setGetUserMedia(() => {
      const err = new Error("Denied");
      err.name = "NotAllowedError";
      return Promise.reject(err);
    });

    await rig.client.start();

    expect(rig.sockets).toHaveLength(0);
    expect(rig.contexts).toHaveLength(1);
    expect(rig.contexts[0]!.closeCount).toBe(1);
    expect(rig.events.find((e) => e.type === "error")?.detail).toMatchObject({
      code: "mic_blocked",
    });
    expect(rig.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });
  });

  it("gates audio until ready, supports muting with silent frames, and drops frames when bufferedAmount > 256 KB", async () => {
    const rig = createRig();
    await rig.client.start();
    const ws = rig.sockets[0]!;
    const worklet = rig.worklets[0]!;

    ws.simulateOpen();
    // Before ready: dropped
    worklet.port.emit({ pcm: new Uint8Array(2048).fill(7).buffer, rms: 0.2 });
    expect(ws.sentBinary).toHaveLength(0);

    // Ready arrives -> live
    ws.simulateJson({ type: "ready", max_seconds: 600 });
    expect(rig.events.at(-1)).toEqual({
      type: "status",
      detail: { status: "live", max_seconds: 600 },
    });

    // Unmuted: live audio sent
    worklet.port.emit({ pcm: new Uint8Array(2048).fill(7).buffer, rms: 0.2 });
    expect(ws.sentBinary).toHaveLength(1);
    expect(ws.sentBinary[0]![0]).toBe(7);

    // Muted: silent 2048-byte zero frame sent
    rig.client.setMuted(true);
    worklet.port.emit({ pcm: new Uint8Array(2048).fill(9).buffer, rms: 0.4 });
    expect(ws.sentBinary).toHaveLength(2);
    expect(ws.sentBinary[1]!.byteLength).toBe(2048);
    expect(ws.sentBinary[1]!.every((b) => b === 0)).toBe(true);

    // Backpressure: bufferedAmount > 256 KB drops frames
    ws.bufferedAmount = 256 * 1024 + 1;
    worklet.port.emit({ pcm: new Uint8Array(2048).fill(5).buffer, rms: 0.2 });
    expect(ws.sentBinary).toHaveLength(2);

    // Backpressure clears -> resumes sending
    ws.bufferedAmount = 256 * 1024;
    rig.client.setMuted(false);
    worklet.port.emit({ pcm: new Uint8Array(2048).fill(3).buffer, rms: 0.2 });
    expect(ws.sentBinary).toHaveLength(3);
    expect(ws.sentBinary[2]![0]).toBe(3);

    ws.simulateClose(1000);
  });

  it("forwards §5.4 messages, sends playback_done, handles clear, and measures browser latency", async () => {
    const rig = createRig({ outputLatency: 0 });
    await rig.client.start();
    const ws = rig.sockets[0]!;
    const ctx = rig.contexts[0]!;
    const worklet = rig.worklets[0]!;
    ws.simulateOpen();
    ws.simulateJson({ type: "ready", max_seconds: 600 });

    // Greeting (reply 1) before any caller speech -> no latency message sent
    ctx.currentTime = 1.0;
    ws.simulateBinary(encodeAudioDownFrame(1, makePcm16Silence(2400)));
    ws.simulateJson({ type: "reply_end", reply_id: 1 });
    ctx.currentTime = 1.25;
    ctx.scheduledSources[0]!.triggerEnded();
    expect(ws.sentText.map((t): unknown => JSON.parse(t))).toEqual([
      { type: "playback_done", reply_id: 1 },
    ]);

    // Caller speaks loudly at t=2000, quiet at t=2500, final caller_caption at t=2600
    rig.now.value = 2000;
    ctx.currentTime = 2.0;
    worklet.port.emit({ pcm: new Uint8Array(2048).buffer, rms: 0.2 });
    rig.now.value = 2500;
    ctx.currentTime = 2.5;
    worklet.port.emit({ pcm: new Uint8Array(2048).buffer, rms: 0.001 });
    rig.now.value = 2600;
    ctx.currentTime = 2.6;
    ws.simulateJson({ type: "caller_caption", text: "Book tomorrow", final: true });

    // First audio of reply 2 arrives at t=3200, scheduled with 100 ms jitter buffer -> 3300 ms
    // Latency = 3300 - 2000 = 1300 ms
    rig.now.value = 3200;
    ctx.currentTime = 3.2;
    ws.simulateJson({ type: "state", state: "speaking" });
    ws.simulateJson({ type: "agent_caption", reply_id: 2, text: "Sure.", final: true });
    ws.simulateBinary(encodeAudioDownFrame(2, makePcm16Silence(2400)));
    ws.simulateJson({ type: "clear" }); // interrupted! reply 2 must NOT send playback_done
    ws.simulateJson({ type: "reply_end", reply_id: 2 });

    ws.simulateJson({
      type: "proposal",
      summary: {
        pending_action_id: "pa-1",
        action_type: "book",
        readback: "Book Follow-up",
        expires_at: "2026-12-01T09:10:00Z",
        advisory_note: null,
      },
    });
    ws.simulateJson({
      type: "outcome",
      outcome: {
        status: "succeeded",
        action_type: "book",
        confirmation_code: "7KQ4M2XD",
        message: "Booked!",
      },
    });

    expect(ws.sentText.map((t): unknown => JSON.parse(t))).toEqual([
      { type: "playback_done", reply_id: 1 },
      { type: "latency", reply_id: 2, ms: 1300 },
    ]);
    expect(rig.events.find((e) => e.type === "state")?.detail).toEqual({ state: "speaking" });
    expect(rig.events.find((e) => e.type === "caller-caption")?.detail).toEqual({
      text: "Book tomorrow",
      final: true,
    });
    expect(rig.events.find((e) => e.type === "agent-caption")?.detail).toEqual({
      reply_id: 2,
      text: "Sure.",
      final: true,
    });
    expect(rig.events.find((e) => e.type === "proposal")?.detail).toMatchObject({
      summary: { pending_action_id: "pa-1" },
    });
    expect(rig.events.find((e) => e.type === "outcome")?.detail).toMatchObject({
      outcome: { confirmation_code: "7KQ4M2XD", message: "Booked!" },
    });

    ws.simulateClose(1000);
  });

  it("maps every §5.4 close code (including 1006 and 1012) to the right error without duplicates (AC 5)", async () => {
    const expected: [number, { code: string; message: string } | null][] = [
      [1000, null],
      [4400, { code: "invalid_message", message: "Something went wrong" }],
      [4401, { code: "session_expired", message: "Session expired, start a new chat" }],
      [4408, { code: "rate_limited", message: "Too many attempts, wait a minute" }],
      [4409, { code: "turn_in_progress", message: "Wait for the current reply, then try again" }],
      [4429, { code: "voice_limit_reached", message: "Today's voice limit is reached, please type" }],
      [4503, { code: "voice_busy", message: "All lines are busy, please type" }],
      [1011, { code: "voice_unavailable", message: "Voice isn't available, please type" }],
      [1006, { code: "connection_lost", message: "Call ended unexpectedly" }],
      [1012, { code: "connection_lost", message: "Call ended unexpectedly" }],
    ];

    for (const [closeCode, expectedErr] of expected) {
      const rig = createRig();
      await rig.client.start();
      const ws = rig.sockets[0]!;
      ws.simulateOpen();
      ws.simulateClose(closeCode);

      const errEvents = rig.events.filter((e) => e.type === "error");
      if (expectedErr === null) {
        expect(errEvents).toHaveLength(0);
      } else {
        expect(errEvents).toEqual([{ type: "error", detail: expectedErr }]);
      }
      // Never auto-reconnects
      expect(rig.sockets).toHaveLength(1);
      // Fully cleaned up
      expect(rig.tracks[0]!.stop).toHaveBeenCalledTimes(1);
      expect(rig.contexts[0]!.closeCount).toBe(1);
    }

    // Server sends explicit error JSON frame then matching close code -> emitted once
    const dedupRig = createRig();
    await dedupRig.client.start();
    const ws = dedupRig.sockets[0]!;
    ws.simulateOpen();
    ws.simulateJson({
      type: "error",
      code: "voice_busy",
      message: "All lines are busy, please type",
    });
    ws.simulateClose(4503);
    expect(dedupRig.events.filter((e) => e.type === "error")).toHaveLength(1);
  });

  it("end() stops mic immediately, sends end, receives late outcome, and closes cleanly on close or 15 s timeout (AC 6)", async () => {
    const rig = createRig();
    await rig.client.start();
    const ws = rig.sockets[0]!;
    ws.simulateOpen();
    ws.simulateJson({ type: "ready", max_seconds: 600 });

    rig.client.end();
    rig.client.end(); // idempotent

    // Mic stopped immediately and end sent
    expect(rig.tracks[0]!.stop).toHaveBeenCalledTimes(1);
    expect(ws.sentText.map((t): unknown => JSON.parse(t))).toEqual([{ type: "end" }]);
    expect(rig.events.at(-1)).toEqual({
      type: "status",
      detail: { status: "ending", reason: "caller_ended" },
    });

    // Late outcome arrives before close
    ws.simulateJson({
      type: "outcome",
      outcome: { status: "succeeded", confirmation_code: "ABC12345", message: "Done" },
    });
    expect(rig.events.find((e) => e.type === "outcome")).toBeDefined();

    ws.simulateClose(1000);
    expect(rig.contexts[0]!.closeCount).toBe(1);
    expect(rig.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });

    // Timeout case: server never closes after end() -> forced close after 15 s
    const timeoutRig = createRig();
    await timeoutRig.client.start();
    const ws2 = timeoutRig.sockets[0]!;
    ws2.simulateOpen();
    ws2.simulateJson({ type: "ready", max_seconds: 600 });

    timeoutRig.client.end();
    vi.advanceTimersByTime(14_999);
    expect(ws2.closeCalls).toHaveLength(0);
    expect(timeoutRig.contexts[0]!.closeCount).toBe(0);

    vi.advanceTimersByTime(1);
    expect(ws2.closeCalls).toHaveLength(1);
    expect(timeoutRig.contexts[0]!.closeCount).toBe(1);
    expect(timeoutRig.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });
  });

  it("ends cleanly on pagehide, track ended, and cancel during prompt, leaving nothing running (AC 6)", async () => {
    // 1. pagehide during live call
    const rig1 = createRig();
    await rig1.client.start();
    rig1.sockets[0]!.simulateOpen();
    rig1.sockets[0]!.simulateJson({ type: "ready", max_seconds: 600 });
    rig1.pageTarget.dispatchEvent(new Event("pagehide"));

    expect(rig1.tracks[0]!.stop).toHaveBeenCalledTimes(1);
    expect(rig1.sockets[0]!.closeCalls).toHaveLength(1);
    expect(rig1.contexts[0]!.closeCount).toBe(1);
    expect(rig1.worklets[0]!.disconnected).toBe(true);
    expect(rig1.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });

    // 2. Mic track ends mid-call -> mic_failed, sends end, receives late outcome, closes cleanly
    const rig2 = createRig();
    await rig2.client.start();
    rig2.sockets[0]!.simulateOpen();
    rig2.sockets[0]!.simulateJson({ type: "ready", max_seconds: 600 });
    rig2.tracks[0]!.simulateEnded();

    expect(rig2.events.filter((e) => e.type === "error")).toEqual([
      {
        type: "error",
        detail: expect.objectContaining({ code: "mic_failed" }),
      },
    ]);
    expect(rig2.sockets[0]!.sentText.map((t): unknown => JSON.parse(t))).toContainEqual({
      type: "end",
    });
    expect(rig2.client.status).toBe("ending");
    expect(rig2.sockets[0]!.closeCalls).toHaveLength(0);
    expect(rig2.contexts[0]!.closeCount).toBe(0);

    rig2.sockets[0]!.simulateJson({
      type: "outcome",
      outcome: { status: "succeeded", confirmation_code: "MIC99999", message: "Booked" },
    });
    expect(rig2.events.find((e) => e.type === "outcome")?.detail).toMatchObject({
      outcome: { confirmation_code: "MIC99999" },
    });

    rig2.sockets[0]!.simulateClose(1000);
    expect(rig2.tracks[0]!.stop).toHaveBeenCalledTimes(1);
    expect(rig2.worklets[0]!.disconnected).toBe(true);
    expect(rig2.contexts[0]!.closeCount).toBe(1);
    expect(rig2.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });

    // 3. Cancel during unanswered permission prompt
    const rig3 = createRig();
    let resolvePrompt!: (s: MediaStream) => void;
    rig3.setGetUserMedia(
      () =>
        new Promise<MediaStream>((resolve) => {
          resolvePrompt = resolve;
        })
    );
    const startP = rig3.client.start();
    rig3.client.end();
    await startP;

    const lateTrack = new FakeMediaStreamTrack();
    resolvePrompt(new FakeMediaStream([lateTrack]) as unknown as MediaStream);
    await Promise.resolve();
    await Promise.resolve();

    expect(lateTrack.stop).toHaveBeenCalledTimes(1);
    expect(rig3.sockets).toHaveLength(0);
    expect(rig3.contexts[0]!.closeCount).toBe(1);
    expect(rig3.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });

    // 4. end() when idle is a safe no-op, and a dropped call does not auto-reconnect but allows manual restart
    const rig4 = createRig();
    rig4.client.end();
    expect(rig4.events).toHaveLength(0);

    await rig4.client.start();
    rig4.sockets[0]!.simulateOpen();
    rig4.sockets[0]!.simulateClose(1006);
    expect(rig4.sockets).toHaveLength(1);
    expect(rig4.client.status).toBe("ended");

    // Manual new call succeeds cleanly
    await rig4.client.start();
    expect(rig4.sockets).toHaveLength(2);
    rig4.sockets[1]!.simulateOpen();
    rig4.sockets[1]!.simulateJson({ type: "ready", max_seconds: 600 });
    expect(rig4.client.status).toBe("live");
    rig4.sockets[1]!.simulateClose(1000);
  });

  it("tears down after 15 s when server sends ending and no close arrives", async () => {
    const rig = createRig();
    await rig.client.start();
    const ws = rig.sockets[0]!;
    ws.simulateOpen();
    ws.simulateJson({ type: "ready", max_seconds: 600 });

    ws.simulateJson({ type: "ending", reason: "silence" });
    expect(rig.client.status).toBe("ending");

    vi.advanceTimersByTime(14_999);
    expect(rig.tracks[0]!.stop).toHaveBeenCalledTimes(0);
    expect(ws.closeCalls).toHaveLength(0);
    expect(rig.contexts[0]!.closeCount).toBe(0);

    vi.advanceTimersByTime(1);
    expect(rig.tracks[0]!.stop).toHaveBeenCalledTimes(1);
    expect(ws.closeCalls).toHaveLength(1);
    expect(rig.contexts[0]!.closeCount).toBe(1);
    expect(rig.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });
  });

  it("end() during server-started ending stops mic immediately without sending end and tears down on close or at 15 s", async () => {
    // Close path
    const rig1 = createRig();
    await rig1.client.start();
    const ws1 = rig1.sockets[0]!;
    ws1.simulateOpen();
    ws1.simulateJson({ type: "ready", max_seconds: 600 });

    ws1.simulateJson({ type: "ending", reason: "time_limit" });
    expect(rig1.tracks[0]!.stop).toHaveBeenCalledTimes(0);

    rig1.client.end();
    rig1.client.end(); // repeated call stays harmless
    expect(rig1.tracks[0]!.stop).toHaveBeenCalledTimes(1);
    expect(ws1.sentText).toEqual([]);
    expect(rig1.client.status).toBe("ending");

    ws1.simulateClose(1000);
    expect(rig1.contexts[0]!.closeCount).toBe(1);
    expect(rig1.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });

    // Timeout path: server never closes after end() during server-started ending
    const rig2 = createRig();
    await rig2.client.start();
    const ws2 = rig2.sockets[0]!;
    ws2.simulateOpen();
    ws2.simulateJson({ type: "ready", max_seconds: 600 });

    ws2.simulateJson({ type: "ending", reason: "time_limit" });
    vi.advanceTimersByTime(5_000);
    rig2.client.end();
    expect(rig2.tracks[0]!.stop).toHaveBeenCalledTimes(1);
    expect(ws2.sentText).toEqual([]);

    vi.advanceTimersByTime(9_999);
    expect(ws2.closeCalls).toHaveLength(0);
    expect(rig2.contexts[0]!.closeCount).toBe(0);

    vi.advanceTimersByTime(1);
    expect(ws2.closeCalls).toHaveLength(1);
    expect(rig2.contexts[0]!.closeCount).toBe(1);
    expect(rig2.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });
  });

  it("keeps playing closing reply audio and sending playback_done during server ending", async () => {
    const rig = createRig({ outputLatency: 0 });
    await rig.client.start();
    const ws = rig.sockets[0]!;
    const ctx = rig.contexts[0]!;
    ws.simulateOpen();
    ws.simulateJson({ type: "ready", max_seconds: 600 });

    ws.simulateJson({ type: "ending", reason: "silence" });
    expect(rig.client.status).toBe("ending");

    // Closing phrase arrives while in ending state
    ctx.currentTime = 1.0;
    ws.simulateBinary(encodeAudioDownFrame(4, makePcm16Silence(2400)));
    ws.simulateJson({ type: "reply_end", reply_id: 4 });
    expect(ctx.scheduledSources).toHaveLength(1);

    ctx.currentTime = 1.25;
    ctx.scheduledSources[0]!.triggerEnded();
    expect(ws.sentText.map((t): unknown => JSON.parse(t))).toEqual([
      { type: "playback_done", reply_id: 4 },
    ]);

    ws.simulateClose(1000);
    expect(rig.contexts[0]!.closeCount).toBe(1);
  });

  it("when mic track ends mid-call, waits up to 15 s for late outcome/close and tears down immediately if still connecting", async () => {
    // 1. Mid-call track ended with no server close -> tears down at 15 s
    const rig1 = createRig();
    await rig1.client.start();
    const ws1 = rig1.sockets[0]!;
    ws1.simulateOpen();
    ws1.simulateJson({ type: "ready", max_seconds: 600 });

    rig1.tracks[0]!.simulateEnded();
    expect(rig1.events.filter((e) => e.type === "error")).toHaveLength(1);
    expect(ws1.sentText.map((t): unknown => JSON.parse(t))).toEqual([{ type: "end" }]);
    expect(rig1.client.status).toBe("ending");

    vi.advanceTimersByTime(14_999);
    expect(ws1.closeCalls).toHaveLength(0);
    expect(rig1.contexts[0]!.closeCount).toBe(0);

    vi.advanceTimersByTime(1);
    expect(ws1.closeCalls).toHaveLength(1);
    expect(rig1.contexts[0]!.closeCount).toBe(1);
    expect(rig1.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });

    // 2. Track ends while socket is still CONNECTING (not open yet) -> immediate teardown
    const rig2 = createRig();
    await rig2.client.start();
    const ws2 = rig2.sockets[0]!;
    // Socket has not opened yet (readyState === CONNECTING)
    rig2.tracks[0]!.simulateEnded();

    expect(rig2.events.filter((e) => e.type === "error")).toEqual([
      {
        type: "error",
        detail: expect.objectContaining({ code: "mic_failed" }),
      },
    ]);
    expect(ws2.sentText).toEqual([]);
    expect(ws2.closeCalls).toHaveLength(1);
    expect(rig2.contexts[0]!.closeCount).toBe(1);
    expect(rig2.events.at(-1)).toEqual({ type: "status", detail: { status: "ended" } });
  });
});
