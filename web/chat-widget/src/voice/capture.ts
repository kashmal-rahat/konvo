export type MicErrorCode =
  | "mic_blocked"
  | "mic_missing"
  | "mic_in_use"
  | "unsupported"
  | "mic_failed";

export interface CapturedAudioFrame {
  pcm: ArrayBuffer;
  rms: number;
}

export interface MicCaptureSession {
  stop(): void;
}

export interface VoiceSupportEnv {
  isSecureContext?: boolean;
  mediaDevices?: Pick<MediaDevices, "getUserMedia"> | undefined;
  audioContextCtor?: unknown;
  audioWorkletNodeCtor?: unknown;
}

export interface MicCaptureOptions {
  context: AudioContext;
  onFrame: (frame: CapturedAudioFrame) => void;
  onTrackEnded: () => void;
  signal?: AbortSignal;
  workletUrl?: string;
  getUserMedia?: (constraints: MediaStreamConstraints) => Promise<MediaStream>;
  createWorkletNode?: (context: AudioContext, name: string) => AudioWorkletNode;
  isSecureContext?: boolean;
  hasMediaDevices?: boolean;
}

// Keep the file name in a variable so Vite does not inline it as a data: URL (F32).
const WORKLET_FILE = "riverbend-voice-capture.js";
const WORKLET_PROCESSOR_NAME = "riverbend-voice-capture";

export const MIC_AUDIO_CONSTRAINTS: MediaStreamConstraints = {
  audio: {
    echoCancellation: true,
    noiseSuppression: true,
    autoGainControl: true,
    channelCount: 1,
  },
};

const MIC_ERROR_MESSAGES: Record<MicErrorCode, string> = {
  mic_blocked:
    "Your browser is blocking the microphone. Allow it in the browser's site settings, or type instead.",
  mic_missing: "No microphone was found. You can type instead.",
  mic_in_use: "The microphone isn't working. Close other apps that use it, or type instead.",
  unsupported: "Voice isn't supported in this browser. Please type instead.",
  mic_failed: "The microphone isn't working. Close other apps that use it, or type instead.",
};

export class MicCaptureError extends Error {
  readonly code: MicErrorCode;

  constructor(code: MicErrorCode, message?: string) {
    super(message ?? MIC_ERROR_MESSAGES[code]);
    this.name = "MicCaptureError";
    this.code = code;
  }
}

export function micErrorMessage(code: MicErrorCode): string {
  return MIC_ERROR_MESSAGES[code];
}

export function defaultWorkletUrl(): string {
  return new URL(WORKLET_FILE, import.meta.url).href;
}

function pickEnv(
  env: VoiceSupportEnv | undefined,
  key: keyof VoiceSupportEnv,
  fallback: unknown
): unknown {
  return env && key in env ? env[key] : fallback;
}

export function isVoiceCaptureSupported(env?: VoiceSupportEnv): boolean {
  const secure = env?.isSecureContext ?? globalThis.isSecureContext;
  if (!secure) {
    return false;
  }
  const mediaDevices = pickEnv(env, "mediaDevices", globalThis.navigator.mediaDevices) as
    | Pick<MediaDevices, "getUserMedia">
    | undefined;
  if (typeof mediaDevices?.getUserMedia !== "function") {
    return false;
  }
  const audioCtxCtor = pickEnv(env, "audioContextCtor", globalThis.AudioContext);
  const workletNodeCtor = pickEnv(env, "audioWorkletNodeCtor", globalThis.AudioWorkletNode);
  return typeof audioCtxCtor === "function" && typeof workletNodeCtor === "function";
}

export function mapGetUserMediaError(err: unknown): MicErrorCode {
  if (err instanceof MicCaptureError) {
    return err.code;
  }
  const name =
    typeof err === "object" && err !== null && "name" in err ? err.name : undefined;
  switch (name) {
    case "NotAllowedError":
      return "mic_blocked";
    case "NotFoundError":
      return "mic_missing";
    case "NotReadableError":
      return "mic_in_use";
    default:
      return "mic_failed";
  }
}

function createAbortError(): Error {
  const err = new Error("Microphone capture start was cancelled.");
  err.name = "AbortError";
  return err;
}

function stopStreamTracks(stream: MediaStream): void {
  for (const track of stream.getTracks()) {
    track.stop();
  }
}

function raceWithAbort<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) {
    return promise;
  }
  if (signal.aborted) {
    return Promise.reject(createAbortError());
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = (): void => {
      reject(createAbortError());
    };
    signal.addEventListener("abort", onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (reason: unknown) => {
        signal.removeEventListener("abort", onAbort);
        reject(reason instanceof Error ? reason : new Error(String(reason)));
      }
    );
  });
}

function isAbortError(err: unknown): boolean {
  return typeof err === "object" && err !== null && "name" in err && err.name === "AbortError";
}

function resolveGetUserMedia(
  options: MicCaptureOptions
): (c: MediaStreamConstraints) => Promise<MediaStream> {
  const secure = options.isSecureContext ?? globalThis.isSecureContext;
  if (!secure) {
    throw new MicCaptureError("unsupported");
  }
  const worklet = (options.context as { audioWorklet?: { addModule?: unknown } }).audioWorklet;
  if (typeof worklet?.addModule !== "function") {
    throw new MicCaptureError("unsupported");
  }
  if (options.hasMediaDevices === false) {
    throw new MicCaptureError("unsupported");
  }
  if (options.getUserMedia) {
    return options.getUserMedia;
  }
  const md = (globalThis.navigator as { mediaDevices?: MediaDevices } | undefined)?.mediaDevices;
  if (typeof md?.getUserMedia !== "function") {
    throw new MicCaptureError("unsupported");
  }
  return (constraints) => md.getUserMedia(constraints);
}

function isCapturedFrame(data: unknown): data is CapturedAudioFrame {
  return (
    typeof data === "object" &&
    data !== null &&
    "pcm" in data &&
    "rms" in data &&
    (data as { pcm: unknown }).pcm instanceof ArrayBuffer &&
    typeof (data as { rms: unknown }).rms === "number"
  );
}

async function acquireStream(
  getUserMediaFn: (constraints: MediaStreamConstraints) => Promise<MediaStream>,
  signal?: AbortSignal
): Promise<MediaStream> {
  const rawPromise = getUserMediaFn(MIC_AUDIO_CONSTRAINTS);
  // If cancelled before the prompt settles, stop any late-arriving tracks immediately.
  rawPromise.then(
    (stream) => {
      if (signal?.aborted) {
        stopStreamTracks(stream);
      }
    },
    () => undefined
  );
  try {
    return await raceWithAbort(rawPromise, signal);
  } catch (err: unknown) {
    if (signal?.aborted && isAbortError(err)) {
      throw err;
    }
    throw new MicCaptureError(mapGetUserMediaError(err));
  }
}

function wireWorkletGraph(
  options: MicCaptureOptions,
  stream: MediaStream
): MicCaptureSession {
  const source = options.context.createMediaStreamSource(stream);
  const workletNode = options.createWorkletNode
    ? options.createWorkletNode(options.context, WORKLET_PROCESSOR_NAME)
    : new AudioWorkletNode(options.context, WORKLET_PROCESSOR_NAME, {
        numberOfInputs: 1,
        numberOfOutputs: 1,
        channelCount: 1,
      });
  const silentGain = options.context.createGain();
  silentGain.gain.value = 0;

  let stopped = false;
  const tracks = stream.getAudioTracks();

  const stop = (): void => {
    if (stopped) {
      return;
    }
    stopped = true;
    for (const track of tracks) {
      track.removeEventListener("ended", handleTrackEnded);
    }
    workletNode.port.onmessage = null;
    workletNode.port.postMessage({ type: "stop" });
    source.disconnect();
    workletNode.disconnect();
    silentGain.disconnect();
    stopStreamTracks(stream);
  };

  const handleTrackEnded = (): void => {
    if (stopped) {
      return;
    }
    stop();
    options.onTrackEnded();
  };

  workletNode.port.onmessage = (event: MessageEvent): void => {
    if (!stopped && isCapturedFrame(event.data)) {
      options.onFrame(event.data);
    }
  };
  for (const track of tracks) {
    track.addEventListener("ended", handleTrackEnded);
  }

  source.connect(workletNode);
  workletNode.connect(silentGain);
  silentGain.connect(options.context.destination);

  return { stop };
}

export async function startMicCapture(
  options: MicCaptureOptions
): Promise<MicCaptureSession> {
  if (options.signal?.aborted) {
    throw createAbortError();
  }
  const getUserMediaFn = resolveGetUserMedia(options);
  const stream = await acquireStream(getUserMediaFn, options.signal);

  const workletUrl = options.workletUrl ?? defaultWorkletUrl();
  try {
    await raceWithAbort(options.context.audioWorklet.addModule(workletUrl), options.signal);
    if (options.signal?.aborted) {
      throw createAbortError();
    }
    return wireWorkletGraph(options, stream);
  } catch (err: unknown) {
    stopStreamTracks(stream);
    if (options.signal?.aborted && isAbortError(err)) {
      throw err;
    }
    if (err instanceof MicCaptureError) {
      throw err;
    }
    throw new MicCaptureError("mic_failed");
  }
}
