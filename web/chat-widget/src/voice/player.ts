import { DOWNSTREAM_SAMPLE_RATE, pcm16LeToFloat32 } from "./protocol.js";

export interface VoiceAudioPlayerOptions {
  context: AudioContext;
  onPlaybackDone: (replyId: number) => void;
  onFirstAudio?: (replyId: number, scheduledAtMs: number) => void;
  jitterBufferSeconds?: number;
  now?: () => number;
}

interface ReplyState {
  replyId: number;
  queuedChunks: Float32Array[];
  activeSources: Set<AudioBufferSourceNode>;
  hasScheduledChunk: boolean;
  replyEndReceived: boolean;
  lastBufferEndedAtMs: number | null;
  latencyTimer: ReturnType<typeof setTimeout> | null;
  done: boolean;
}

const DEFAULT_JITTER_BUFFER_SECONDS = 0.1;

export class VoiceAudioPlayer {
  private readonly context: AudioContext;
  private readonly onPlaybackDone: (replyId: number) => void;
  private readonly onFirstAudio?: (replyId: number, scheduledAtMs: number) => void;
  private readonly jitterBufferSeconds: number;
  private readonly now: () => number;
  private readonly replies = new Map<number, ReplyState>();
  private readonly completedReplyIds = new Set<number>();

  private nextStartTime = 0;
  private highestSeenReplyId = 0;
  private lastClearedReplyId = 0;
  private disposed = false;

  private readonly handleStateChange = (): void => {
    if (!this.disposed && this.context.state === "running") {
      this.flushAll();
    }
  };

  constructor(options: VoiceAudioPlayerOptions) {
    this.context = options.context;
    this.onPlaybackDone = options.onPlaybackDone;
    this.onFirstAudio = options.onFirstAudio;
    this.jitterBufferSeconds = options.jitterBufferSeconds ?? DEFAULT_JITTER_BUFFER_SECONDS;
    this.now = options.now ?? (() => performance.now());
    this.context.addEventListener("statechange", this.handleStateChange);
  }

  enqueue(replyId: number, pcmBytes: Uint8Array): void {
    if (this.disposed || replyId <= this.lastClearedReplyId) {
      return;
    }
    this.highestSeenReplyId = Math.max(this.highestSeenReplyId, replyId);
    const samples = pcm16LeToFloat32(pcmBytes);
    if (samples.length === 0) {
      return;
    }
    const state = this.getOrCreateReply(replyId);
    if (state.done) {
      return;
    }
    state.queuedChunks.push(samples);
    if (this.context.state === "running") {
      this.flushReply(state);
    }
  }

  markReplyEnd(replyId: number): void {
    if (
      this.disposed ||
      replyId <= this.lastClearedReplyId ||
      this.completedReplyIds.has(replyId)
    ) {
      return;
    }
    this.highestSeenReplyId = Math.max(this.highestSeenReplyId, replyId);
    const state = this.getOrCreateReply(replyId);
    state.replyEndReceived = true;
    if (this.context.state === "running") {
      this.flushReply(state);
      this.maybeCompleteReply(state);
    }
  }

  clear(): void {
    this.lastClearedReplyId = Math.max(this.lastClearedReplyId, this.highestSeenReplyId);
    for (const state of this.replies.values()) {
      this.cancelReply(state);
    }
    this.replies.clear();
    this.nextStartTime = 0;
  }

  dispose(): void {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    this.clear();
    this.context.removeEventListener("statechange", this.handleStateChange);
  }

  private getOrCreateReply(replyId: number): ReplyState {
    let state = this.replies.get(replyId);
    if (!state) {
      state = {
        replyId,
        queuedChunks: [],
        activeSources: new Set(),
        hasScheduledChunk: false,
        replyEndReceived: false,
        lastBufferEndedAtMs: null,
        latencyTimer: null,
        done: false,
      };
      this.replies.set(replyId, state);
    }
    return state;
  }

  private flushAll(): void {
    const orderedIds = Array.from(this.replies.keys()).sort((a, b) => a - b);
    for (const id of orderedIds) {
      const state = this.replies.get(id);
      if (!state) {
        continue;
      }
      this.flushReply(state);
      this.maybeCompleteReply(state);
    }
  }

  private flushReply(state: ReplyState): void {
    while (state.queuedChunks.length > 0 && this.context.state === "running") {
      const chunk = state.queuedChunks.shift();
      if (chunk) {
        this.scheduleChunk(state, chunk);
      }
    }
  }

  private scheduleChunk(state: ReplyState, samples: Float32Array): void {
    const buffer = this.context.createBuffer(1, samples.length, DOWNSTREAM_SAMPLE_RATE);
    buffer.getChannelData(0).set(samples);

    const source = this.context.createBufferSource();
    source.buffer = buffer;
    source.connect(this.context.destination);

    const currentTime = this.context.currentTime;
    const isFirstChunk = !state.hasScheduledChunk;
    const startTime = isFirstChunk
      ? Math.max(this.nextStartTime, currentTime + this.jitterBufferSeconds)
      : Math.max(this.nextStartTime, currentTime);

    this.nextStartTime = startTime + buffer.duration;
    state.hasScheduledChunk = true;
    state.activeSources.add(source);

    source.onended = (): void => {
      source.onended = null;
      source.disconnect();
      state.activeSources.delete(source);
      if (this.disposed || state.replyId <= this.lastClearedReplyId) {
        return;
      }
      if (state.activeSources.size === 0 && state.queuedChunks.length === 0) {
        state.lastBufferEndedAtMs = this.context.state === "running" ? this.now() : null;
      }
      this.maybeCompleteReply(state);
    };

    source.start(startTime);

    if (isFirstChunk && this.onFirstAudio) {
      const leadMs = Math.max(0, (startTime - currentTime) * 1000);
      this.onFirstAudio(state.replyId, this.now() + leadMs);
    }
  }

  private outputLatencyMs(): number {
    const raw: unknown = this.context.outputLatency;
    if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
      return raw * 1000;
    }
    return 0;
  }

  private maybeCompleteReply(state: ReplyState): void {
    if (
      this.disposed ||
      state.done ||
      !state.replyEndReceived ||
      state.replyId <= this.lastClearedReplyId ||
      state.queuedChunks.length > 0 ||
      state.activeSources.size > 0 ||
      this.context.state !== "running" ||
      state.latencyTimer !== null
    ) {
      return;
    }

    const latencyMs = this.outputLatencyMs();
    const elapsedMs =
      state.lastBufferEndedAtMs === null ? 0 : Math.max(0, this.now() - state.lastBufferEndedAtMs);
    const remainingMs = Math.max(0, latencyMs - elapsedMs);

    if (remainingMs <= 0) {
      this.finishReply(state);
      return;
    }

    state.latencyTimer = setTimeout(() => {
      state.latencyTimer = null;
      if (
        this.disposed ||
        state.done ||
        state.replyId <= this.lastClearedReplyId
      ) {
        return;
      }
      if (this.context.state !== "running") {
        state.lastBufferEndedAtMs = null;
        return;
      }
      this.finishReply(state);
    }, remainingMs);
  }

  private finishReply(state: ReplyState): void {
    state.done = true;
    this.completedReplyIds.add(state.replyId);
    this.replies.delete(state.replyId);
    this.onPlaybackDone(state.replyId);
  }

  private cancelReply(state: ReplyState): void {
    if (state.latencyTimer !== null) {
      clearTimeout(state.latencyTimer);
      state.latencyTimer = null;
    }
    state.queuedChunks.length = 0;
    for (const source of state.activeSources) {
      source.onended = null;
      try {
        source.stop();
      } catch {
        // Ignore sources that already stopped.
      }
      source.disconnect();
    }
    state.activeSources.clear();
  }
}
