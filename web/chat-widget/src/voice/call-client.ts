import {
  MicCaptureError,
  micErrorMessage,
  startMicCapture,
  type CapturedAudioFrame,
  type MicCaptureSession,
} from "./capture.js";
import { VoiceAudioPlayer } from "./player.js";
import {
  buildVoiceWebSocketUrl,
  decodeAudioDownFrame,
  encodeClientMessage,
  errorFromCloseCode,
  parseGatewayMessage,
  UPSTREAM_FRAME_BYTES,
  type GatewayVoiceMessage,
  type VoiceEndReason,
  type VoiceErrorPayload,
} from "./protocol.js";

export type VoiceCallStatus = "idle" | "connecting" | "live" | "ending" | "ended";

export interface VoiceStatusDetail {
  status: Exclude<VoiceCallStatus, "idle">;
  max_seconds?: number;
  reason?: VoiceEndReason;
}

export interface VoiceCallClientOptions {
  apiBase?: string;
  wsUrl?: string;
  loudnessThreshold?: number;
  maxBufferedBytes?: number;
  endWaitMs?: number;
  workletUrl?: string;
  createAudioContext?: () => AudioContext;
  createWebSocket?: (url: string) => WebSocket;
  getUserMedia?: (constraints: MediaStreamConstraints) => Promise<MediaStream>;
  createWorkletNode?: (context: AudioContext, name: string) => AudioWorkletNode;
  pageTarget?: EventTarget;
  isSecureContext?: boolean;
  hasMediaDevices?: boolean;
  now?: () => number;
}

const DEFAULT_LOUDNESS_THRESHOLD = 0.015;
const DEFAULT_MAX_BUFFERED_BYTES = 256 * 1024;
const DEFAULT_END_WAIT_MS = 15_000;
const WS_OPEN = 1;
const WS_CONNECTING = 0;
const SILENT_UPSTREAM_FRAME = new Uint8Array(UPSTREAM_FRAME_BYTES);

export class VoiceCallClient extends EventTarget {
  private readonly options: VoiceCallClientOptions;
  private readonly loudnessThreshold: number;
  private readonly maxBufferedBytes: number;
  private readonly endWaitMs: number;
  private readonly now: () => number;

  private _status: VoiceCallStatus = "idle";
  private _muted = false;
  private startPromise: Promise<void> | null = null;
  private startAbort: AbortController | null = null;
  private audioContext: AudioContext | null = null;
  private micSession: MicCaptureSession | null = null;
  private player: VoiceAudioPlayer | null = null;
  private ws: WebSocket | null = null;
  private endWaitTimer: ReturnType<typeof setTimeout> | null = null;
  private pageHideBound = false;

  private readyReceived = false;
  private lastServerErrorCode: string | null = null;
  private lastLoudFrameAtMs: number | null = null;
  private pendingLatencyAnchorMs: number | null = null;

  private readonly handlePageHide = (): void => {
    this.abortAndTeardown(true);
  };

  constructor(options: VoiceCallClientOptions = {}) {
    super();
    this.options = options;
    this.loudnessThreshold = options.loudnessThreshold ?? DEFAULT_LOUDNESS_THRESHOLD;
    this.maxBufferedBytes = options.maxBufferedBytes ?? DEFAULT_MAX_BUFFERED_BYTES;
    this.endWaitMs = options.endWaitMs ?? DEFAULT_END_WAIT_MS;
    this.now = options.now ?? (() => performance.now());
  }

  get status(): VoiceCallStatus {
    return this._status;
  }

  get muted(): boolean {
    return this._muted;
  }

  start(): Promise<void> {
    if (this._status === "connecting" || this._status === "live" || this._status === "ending") {
      return this.startPromise ?? Promise.resolve();
    }
    this.resetCallState();
    this.setStatus({ status: "connecting" });

    // Create and resume AudioContext synchronously inside the click handler (F27).
    const audioContext = this.createAudioContext();
    if (!audioContext) {
      this.emitError({ code: "unsupported", message: micErrorMessage("unsupported") });
      this.finishEnded();
      return Promise.resolve();
    }
    this.audioContext = audioContext;
    void audioContext.resume().catch(() => undefined);

    const abortController = new AbortController();
    this.startAbort = abortController;
    this.bindPageHide();

    // Invoke startMicCapture synchronously so getUserMedia starts inside the click turn.
    const micPromise = startMicCapture({
      context: audioContext,
      onFrame: (frame) => {
        this.handleMicFrame(frame);
      },
      onTrackEnded: () => {
        this.handleTrackEnded();
      },
      signal: abortController.signal,
      workletUrl: this.options.workletUrl,
      getUserMedia: this.options.getUserMedia,
      createWorkletNode: this.options.createWorkletNode,
      isSecureContext: this.options.isSecureContext,
      hasMediaDevices: this.options.hasMediaDevices,
    });

    const run = this.completeStart(audioContext, abortController, micPromise);
    this.startPromise = run;
    return run;
  }

  end(): void {
    if (this._status === "idle" || this._status === "ended") {
      return;
    }

    if (this._status === "ending") {
      this.stopMic();
      this.startEndWaitTimer();
      return;
    }

    if (this.ws?.readyState === WS_OPEN) {
      this.stopMic();
      this.setStatus({ status: "ending", reason: "caller_ended" });
      this.sendJson({ type: "end" });
      this.startEndWaitTimer();
      return;
    }

    this.abortAndTeardown(true);
  }

  setMuted(muted: boolean): void {
    this._muted = muted;
  }

  private async completeStart(
    audioContext: AudioContext,
    abortController: AbortController,
    micPromise: Promise<MicCaptureSession>
  ): Promise<void> {
    let micSession: MicCaptureSession;
    try {
      micSession = await micPromise;
    } catch (err: unknown) {
      if (abortController.signal.aborted || this._status === "ended") {
        this.abortAndTeardown(false);
        return;
      }
      const code = err instanceof MicCaptureError ? err.code : "mic_failed";
      this.emitError({ code, message: micErrorMessage(code) });
      this.abortAndTeardown(false);
      return;
    }

    if (abortController.signal.aborted || this._status !== "connecting") {
      micSession.stop();
      this.abortAndTeardown(false);
      return;
    }
    this.micSession = micSession;
    this.player = new VoiceAudioPlayer({
      context: audioContext,
      onPlaybackDone: (replyId) => {
        this.sendJson({ type: "playback_done", reply_id: replyId });
      },
      onFirstAudio: (replyId, scheduledAtMs) => {
        this.reportLatencyIfPending(replyId, scheduledAtMs);
      },
      now: this.now,
    });
    this.openWebSocket();
  }

  private openWebSocket(): void {
    const url = this.options.wsUrl ?? buildVoiceWebSocketUrl(this.options.apiBase);
    let ws: WebSocket;
    try {
      ws = this.options.createWebSocket ? this.options.createWebSocket(url) : new WebSocket(url);
    } catch {
      this.emitError({ code: "connection_lost", message: "Call ended unexpectedly" });
      this.abortAndTeardown(false);
      return;
    }

    ws.binaryType = "arraybuffer";
    this.ws = ws;

    ws.onmessage = (event: MessageEvent): void => {
      this.handleSocketMessage(event.data);
    };
    ws.onclose = (event: CloseEvent): void => {
      this.handleSocketClose(event.code);
    };
    ws.onerror = (): void => {
      // Standard WebSocket fires onclose right after onerror; error is emitted there.
    };
  }

  private handleMicFrame(frame: CapturedAudioFrame): void {
    if (
      !this.readyReceived ||
      this._status !== "live" ||
      this.ws?.readyState !== WS_OPEN
    ) {
      return;
    }
    if (this.ws.bufferedAmount > this.maxBufferedBytes) {
      return;
    }
    if (this._muted) {
      this.ws.send(SILENT_UPSTREAM_FRAME);
      return;
    }
    if (frame.rms >= this.loudnessThreshold) {
      this.lastLoudFrameAtMs = this.now();
    }
    this.ws.send(frame.pcm);
  }

  private handleTrackEnded(): void {
    this.micSession = null;
    if (this._status === "ended" || this._status === "idle") {
      return;
    }
    this.emitError({ code: "mic_failed", message: micErrorMessage("mic_failed") });
    this.end();
  }

  private handleSocketMessage(data: unknown): void {
    if (data instanceof ArrayBuffer || data instanceof Uint8Array) {
      const decoded = decodeAudioDownFrame(data);
      if (decoded) {
        this.player?.enqueue(decoded.replyId, decoded.pcmBytes);
      }
      return;
    }
    if (typeof data !== "string") {
      return;
    }
    const msg = parseGatewayMessage(data);
    if (!msg) {
      return;
    }
    this.dispatchGatewayMessage(msg);
  }

  private dispatchGatewayMessage(msg: GatewayVoiceMessage): void {
    if (this.handleCallLifecycleMessage(msg)) {
      return;
    }
    this.handleCallMediaMessage(msg);
  }

  private handleCallLifecycleMessage(msg: GatewayVoiceMessage): boolean {
    switch (msg.type) {
      case "ready":
        this.readyReceived = true;
        if (this._status === "connecting") {
          this.setStatus({ status: "live", max_seconds: msg.max_seconds });
        }
        return true;
      case "state":
        this.emit("state", { state: msg.state });
        return true;
      case "ending":
        if (this._status === "connecting" || this._status === "live") {
          this.setStatus({ status: "ending", reason: msg.reason });
        }
        if (this._status !== "ended") {
          this.startEndWaitTimer();
        }
        return true;
      case "error":
        this.lastServerErrorCode = msg.code;
        this.emitError({ code: msg.code, message: msg.message });
        return true;
      default:
        return false;
    }
  }

  private handleCallMediaMessage(msg: GatewayVoiceMessage): void {
    switch (msg.type) {
      case "caller_caption":
        if (msg.final && this.lastLoudFrameAtMs !== null) {
          this.pendingLatencyAnchorMs = this.lastLoudFrameAtMs;
          this.lastLoudFrameAtMs = null;
        }
        this.emit("caller-caption", { text: msg.text, final: msg.final });
        return;
      case "agent_caption":
        this.emit("agent-caption", {
          reply_id: msg.reply_id,
          text: msg.text,
          final: msg.final,
        });
        return;
      case "reply_end":
        this.player?.markReplyEnd(msg.reply_id);
        return;
      case "clear":
        this.player?.clear();
        return;
      case "proposal":
        this.emit("proposal", { summary: msg.summary });
        return;
      case "outcome":
        this.emit("outcome", { outcome: msg.outcome });
        return;
      default:
        return;
    }
  }

  private handleSocketClose(code: number): void {
    if (this._status === "ended") {
      return;
    }
    const mapped = errorFromCloseCode(code);
    if (mapped !== null && this.lastServerErrorCode === null) {
      this.emitError(mapped);
    }
    this.abortAndTeardown(false);
  }

  private reportLatencyIfPending(replyId: number, scheduledAtMs: number): void {
    if (this.pendingLatencyAnchorMs === null) {
      return;
    }
    const ms = Math.max(0, Math.round(scheduledAtMs - this.pendingLatencyAnchorMs));
    this.pendingLatencyAnchorMs = null;
    this.sendJson({ type: "latency", reply_id: replyId, ms });
  }

  private sendJson(message: Parameters<typeof encodeClientMessage>[0]): void {
    if (this.ws?.readyState === WS_OPEN) {
      this.ws.send(encodeClientMessage(message));
    }
  }

  private createAudioContext(): AudioContext | null {
    if (this.options.createAudioContext) {
      return this.options.createAudioContext();
    }
    if (typeof globalThis.AudioContext !== "function") {
      return null;
    }
    return new globalThis.AudioContext();
  }

  private startEndWaitTimer(): void {
    if (this.endWaitTimer !== null) {
      return;
    }
    this.endWaitTimer = setTimeout(() => {
      this.endWaitTimer = null;
      this.abortAndTeardown(true);
    }, this.endWaitMs);
  }

  private stopMic(): void {
    if (this.micSession) {
      const session = this.micSession;
      this.micSession = null;
      session.stop();
    }
  }

  private abortAndTeardown(closeSocket: boolean): void {
    if (this.startAbort && !this.startAbort.signal.aborted) {
      this.startAbort.abort();
    }
    this.startAbort = null;

    if (this.endWaitTimer !== null) {
      clearTimeout(this.endWaitTimer);
      this.endWaitTimer = null;
    }

    this.stopMic();

    if (this.player) {
      const player = this.player;
      this.player = null;
      player.dispose();
    }

    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      if (closeSocket && (ws.readyState === WS_OPEN || ws.readyState === WS_CONNECTING)) {
        ws.close(1000);
      }
    }

    if (this.audioContext) {
      const ctx = this.audioContext;
      this.audioContext = null;
      if (ctx.state !== "closed") {
        void ctx.close().catch(() => undefined);
      }
    }

    this.unbindPageHide();
    this.finishEnded();
  }

  private finishEnded(): void {
    this.startPromise = null;
    if (this._status !== "ended") {
      this.setStatus({ status: "ended" });
    }
  }

  private resetCallState(): void {
    this.readyReceived = false;
    this.lastServerErrorCode = null;
    this.lastLoudFrameAtMs = null;
    this.pendingLatencyAnchorMs = null;
  }

  private pageTarget(): EventTarget | undefined {
    return this.options.pageTarget ?? (typeof window !== "undefined" ? window : undefined);
  }

  private bindPageHide(): void {
    const target = this.pageTarget();
    if (target && !this.pageHideBound) {
      target.addEventListener("pagehide", this.handlePageHide);
      this.pageHideBound = true;
    }
  }

  private unbindPageHide(): void {
    const target = this.pageTarget();
    if (target && this.pageHideBound) {
      target.removeEventListener("pagehide", this.handlePageHide);
      this.pageHideBound = false;
    }
  }

  private setStatus(detail: VoiceStatusDetail): void {
    this._status = detail.status;
    this.emit("status", detail);
  }

  private emitError(detail: VoiceErrorPayload): void {
    this.emit("error", detail);
  }

  private emit(type: string, detail: unknown): void {
    this.dispatchEvent(new CustomEvent(type, { detail }));
  }
}
