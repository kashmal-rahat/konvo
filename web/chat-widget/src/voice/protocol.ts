import type {
  ActionOutcomePayload,
  PendingActionSummary,
  PendingActionType,
} from "../types.js";

export const VOICE_CONFIG_PATH = "/v1/voice/config";
export const VOICE_WS_PATH = "/v1/chat/sessions/current/voice";

export const UPSTREAM_SAMPLE_RATE = 16_000;
export const DOWNSTREAM_SAMPLE_RATE = 24_000;
export const UPSTREAM_FRAME_SAMPLES = 1_024;
export const UPSTREAM_FRAME_BYTES = UPSTREAM_FRAME_SAMPLES * 2;
export const MAX_UPSTREAM_AUDIO_FRAME_BYTES = 6_400;
export const AUDIO_FRAME_HEADER_BYTES = 4;

export type VoiceCallState = "listening" | "thinking" | "working" | "speaking";

export type VoiceEndReason =
  | "caller_ended"
  | "disconnected"
  | "silence"
  | "time_limit"
  | "turn_limit"
  | "session_ended"
  | "lease_lost"
  | "slow_client"
  | "error";

export interface VoiceOutcomePayload extends ActionOutcomePayload {
  message: string;
}

export interface VoiceErrorPayload {
  code: string;
  message: string;
}

export type ClientVoiceMessage =
  | { type: "playback_done"; reply_id: number }
  | { type: "latency"; reply_id: number; ms: number }
  | { type: "end" };

export type GatewayVoiceMessage =
  | { type: "ready"; max_seconds: number }
  | { type: "state"; state: VoiceCallState }
  | { type: "caller_caption"; text: string; final: boolean }
  | { type: "agent_caption"; reply_id: number; text: string; final: boolean }
  | { type: "reply_end"; reply_id: number }
  | { type: "clear" }
  | { type: "proposal"; summary: PendingActionSummary }
  | { type: "outcome"; outcome: VoiceOutcomePayload }
  | { type: "ending"; reason: VoiceEndReason }
  | { type: "error"; code: string; message: string };

export interface DecodedAudioDownFrame {
  replyId: number;
  pcmBytes: Uint8Array;
}

const VALID_STATES = new Set<string>(["listening", "thinking", "working", "speaking"]);

const VALID_END_REASONS = new Set<string>([
  "caller_ended",
  "disconnected",
  "silence",
  "time_limit",
  "turn_limit",
  "session_ended",
  "lease_lost",
  "slow_client",
  "error",
]);

const VALID_ACTION_TYPES = new Set<string>([
  "book",
  "reschedule",
  "cancel",
  "confirm",
  "replace",
]);

const VALID_OUTCOME_STATUSES = new Set<string>([
  "succeeded",
  "failed",
  "declined",
  "unknown",
]);

const CLOSE_CODE_MAP: ReadonlyMap<number, VoiceErrorPayload | null> = new Map([
  [1000, null],
  [4400, { code: "invalid_message", message: "Something went wrong" }],
  [4401, { code: "session_expired", message: "Session expired, start a new chat" }],
  [4408, { code: "rate_limited", message: "Too many attempts, wait a minute" }],
  [4409, { code: "turn_in_progress", message: "Wait for the current reply, then try again" }],
  [
    4429,
    { code: "voice_limit_reached", message: "Today's voice limit is reached, please type" },
  ],
  [4503, { code: "voice_busy", message: "All lines are busy, please type" }],
  [1011, { code: "voice_unavailable", message: "Voice isn't available, please type" }],
]);

const UNEXPECTED_CLOSE_ERROR: VoiceErrorPayload = {
  code: "connection_lost",
  message: "Call ended unexpectedly",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isPositiveInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 1;
}

function parseProposalSummary(raw: unknown): PendingActionSummary | null {
  if (!isRecord(raw)) {
    return null;
  }
  const { pending_action_id, action_type, readback, expires_at, advisory_note } = raw;
  if (
    typeof pending_action_id !== "string" ||
    typeof action_type !== "string" ||
    !VALID_ACTION_TYPES.has(action_type) ||
    typeof readback !== "string" ||
    typeof expires_at !== "string"
  ) {
    return null;
  }
  if (advisory_note !== undefined && advisory_note !== null && typeof advisory_note !== "string") {
    return null;
  }
  const summary: PendingActionSummary = {
    pending_action_id,
    action_type: action_type as PendingActionType,
    readback,
    expires_at,
  };
  if (advisory_note !== undefined) {
    summary.advisory_note = advisory_note;
  }
  return summary;
}

function parseOutcomePayload(raw: unknown): VoiceOutcomePayload | null {
  if (!isRecord(raw)) {
    return null;
  }
  const { status, message, action_type, confirmation_code, appointment_id, code } = raw;
  if (
    typeof status !== "string" ||
    !VALID_OUTCOME_STATUSES.has(status) ||
    typeof message !== "string"
  ) {
    return null;
  }
  const out: VoiceOutcomePayload = {
    status: status as ActionOutcomePayload["status"],
    message,
  };
  if (typeof action_type === "string" && VALID_ACTION_TYPES.has(action_type)) {
    out.action_type = action_type as PendingActionType;
  }
  if (typeof confirmation_code === "string") {
    out.confirmation_code = confirmation_code;
  }
  if (typeof appointment_id === "string") {
    out.appointment_id = appointment_id;
  }
  if (typeof code === "string") {
    out.code = code;
  }
  return out;
}

function parseLifecycleGatewayMessage(
  type: string,
  obj: Record<string, unknown>
): GatewayVoiceMessage | null {
  switch (type) {
    case "ready":
      return isPositiveInt(obj.max_seconds)
        ? { type: "ready", max_seconds: obj.max_seconds }
        : null;
    case "state":
      return typeof obj.state === "string" && VALID_STATES.has(obj.state)
        ? { type: "state", state: obj.state as VoiceCallState }
        : null;
    case "ending":
      return typeof obj.reason === "string" && VALID_END_REASONS.has(obj.reason)
        ? { type: "ending", reason: obj.reason as VoiceEndReason }
        : null;
    case "error":
      return typeof obj.code === "string" && typeof obj.message === "string"
        ? { type: "error", code: obj.code, message: obj.message }
        : null;
    default:
      return null;
  }
}

function parsePlaybackGatewayMessage(
  type: string,
  obj: Record<string, unknown>
): GatewayVoiceMessage | null {
  if (type === "clear") {
    return { type: "clear" };
  }
  if (type === "reply_end") {
    return isPositiveInt(obj.reply_id)
      ? { type: "reply_end", reply_id: obj.reply_id }
      : null;
  }
  return null;
}

function parsePayloadGatewayMessage(
  type: string,
  obj: Record<string, unknown>
): GatewayVoiceMessage | null {
  switch (type) {
    case "caller_caption":
      return typeof obj.text === "string" && typeof obj.final === "boolean"
        ? { type: "caller_caption", text: obj.text, final: obj.final }
        : null;
    case "agent_caption":
      return isPositiveInt(obj.reply_id) &&
        typeof obj.text === "string" &&
        typeof obj.final === "boolean"
        ? {
            type: "agent_caption",
            reply_id: obj.reply_id,
            text: obj.text,
            final: obj.final,
          }
        : null;
    case "proposal": {
      const summary = parseProposalSummary(obj.summary);
      return summary ? { type: "proposal", summary } : null;
    }
    case "outcome": {
      const outcome = parseOutcomePayload(obj.outcome);
      return outcome ? { type: "outcome", outcome } : null;
    }
    default:
      return null;
  }
}

export function encodeClientMessage(message: ClientVoiceMessage): string {
  switch (message.type) {
    case "playback_done":
      return JSON.stringify({ type: "playback_done", reply_id: message.reply_id });
    case "latency":
      return JSON.stringify({
        type: "latency",
        reply_id: message.reply_id,
        ms: message.ms,
      });
    case "end":
      return JSON.stringify({ type: "end" });
  }
}

export function parseGatewayMessage(rawText: string): GatewayVoiceMessage | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawText);
  } catch {
    return null;
  }
  if (!isRecord(parsed) || typeof parsed.type !== "string") {
    return null;
  }
  return (
    parseLifecycleGatewayMessage(parsed.type, parsed) ??
    parsePlaybackGatewayMessage(parsed.type, parsed) ??
    parsePayloadGatewayMessage(parsed.type, parsed)
  );
}

export function decodeAudioDownFrame(
  data: ArrayBuffer | Uint8Array
): DecodedAudioDownFrame | null {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
  if (bytes.byteLength < AUDIO_FRAME_HEADER_BYTES) {
    return null;
  }
  const pcmLen = bytes.byteLength - AUDIO_FRAME_HEADER_BYTES;
  if (pcmLen % 2 !== 0) {
    return null;
  }
  const view = new DataView(bytes.buffer, bytes.byteOffset, AUDIO_FRAME_HEADER_BYTES);
  const replyId = view.getUint32(0, true);
  const pcmBytes = bytes.subarray(AUDIO_FRAME_HEADER_BYTES);
  return { replyId, pcmBytes };
}

export function encodeAudioDownFrame(replyId: number, pcmBytes: Uint8Array): Uint8Array {
  const frame = new Uint8Array(AUDIO_FRAME_HEADER_BYTES + pcmBytes.byteLength);
  const view = new DataView(frame.buffer);
  view.setUint32(0, replyId >>> 0, true);
  frame.set(pcmBytes, AUDIO_FRAME_HEADER_BYTES);
  return frame;
}

export function pcm16LeToFloat32(pcmBytes: Uint8Array): Float32Array {
  const sampleCount = Math.floor(pcmBytes.byteLength / 2);
  const out = new Float32Array(sampleCount);
  const view = new DataView(pcmBytes.buffer, pcmBytes.byteOffset, sampleCount * 2);
  for (let i = 0; i < sampleCount; i += 1) {
    out[i] = view.getInt16(i * 2, true) / 32_768;
  }
  return out;
}

export function errorFromCloseCode(code: number): VoiceErrorPayload | null {
  const mapped = CLOSE_CODE_MAP.get(code);
  if (mapped !== undefined) {
    return mapped === null ? null : { ...mapped };
  }
  return { ...UNEXPECTED_CLOSE_ERROR };
}

function stripTrailingSlashes(raw: string): string {
  const trimmed = raw.trim();
  let end = trimmed.length;
  while (end > 0 && trimmed[end - 1] === "/") {
    end -= 1;
  }
  return trimmed.slice(0, end);
}

export function buildVoiceWebSocketUrl(
  apiBase = "",
  locationLike?: Pick<Location, "protocol" | "host">
): string {
  const cleaned = stripTrailingSlashes(apiBase);
  if (cleaned.startsWith("https://")) {
    return `wss://${cleaned.slice("https://".length)}${VOICE_WS_PATH}`;
  }
  if (cleaned.startsWith("http://")) {
    return `ws://${cleaned.slice("http://".length)}${VOICE_WS_PATH}`;
  }
  if (cleaned !== "" && !cleaned.startsWith("/")) {
    throw new Error("apiBase must be empty, a relative path, or an http(s) URL.");
  }
  const loc = locationLike ?? globalThis.location;
  const wsProto = loc.protocol === "https:" ? "wss:" : "ws:";
  return `${wsProto}//${loc.host}${cleaned}${VOICE_WS_PATH}`;
}
