import type {
  ChatActionEventType,
  ChatHistoryResponse,
  ChatSessionResponse,
  DoneSsePayload,
  ErrorSsePayload,
  HandoffSsePayload,
  PendingActionSummary,
  ProblemDetail,
  SlotsSsePayload,
  SseEvent,
  TokenSsePayload,
} from "./types.js";
import { VOICE_CONFIG_PATH } from "./voice/protocol.js";

export class ChatApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryAfterSeconds?: number;

  constructor(
    message: string,
    options: { status: number; code: string; retryAfterSeconds?: number }
  ) {
    super(message);
    this.name = "ChatApiError";
    this.status = options.status;
    this.code = options.code;
    this.retryAfterSeconds = options.retryAfterSeconds;
  }
}

export interface StreamOutcome {
  turnInProgress: boolean;
}

const KNOWN_SSE_EVENTS = new Set([
  "token",
  "slots",
  "pending_action",
  "handoff",
  "done",
  "error",
]);

function parseSseFrame(rawFrame: string): SseEvent | null { // eslint-disable-line complexity
  const lines = rawFrame.split(/\r?\n/);
  let eventName = "";
  const dataLines: string[] = [];

  for (const line of lines) {
    if (!line || line.startsWith(":")) {
      continue;
    }
    const colonIdx = line.indexOf(":");
    if (colonIdx === -1) {
      continue;
    }
    const field = line.slice(0, colonIdx).trim();
    let value = line.slice(colonIdx + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }
    if (field === "event") {
      eventName = value.trim();
    } else if (field === "data") {
      dataLines.push(value);
    }
  }

  if (!eventName || !KNOWN_SSE_EVENTS.has(eventName) || dataLines.length === 0) {
    return null;
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(dataLines.join("\n"));
  } catch {
    return null;
  }

  if (typeof parsed !== "object" || parsed === null) {
    return null;
  }

  switch (eventName) {
    case "token":
      return { event: "token", data: parsed as TokenSsePayload };
    case "slots":
      return { event: "slots", data: parsed as SlotsSsePayload };
    case "pending_action":
      return { event: "pending_action", data: parsed as PendingActionSummary };
    case "handoff":
      return { event: "handoff", data: parsed as HandoffSsePayload };
    case "done":
      return { event: "done", data: parsed as DoneSsePayload };
    case "error":
      return { event: "error", data: parsed as ErrorSsePayload };
    default:
      return null;
  }
}

export async function* parseSseStream(
  stream: ReadableStream<Uint8Array>
): AsyncGenerator<SseEvent, void, void> {
  const reader = stream.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) {
        buffer += decoder.decode();
        break;
      }
      buffer += decoder.decode(value, { stream: true });

      let match = /\r?\n\r?\n/.exec(buffer);
      while (match !== null) {
        const frameText = buffer.slice(0, match.index);
        buffer = buffer.slice(match.index + match[0].length);
        const event = parseSseFrame(frameText);
        if (event !== null) {
          yield event;
        }
        match = /\r?\n\r?\n/.exec(buffer);
      }
    }

    if (buffer.trim().length > 0) {
      const trailing = parseSseFrame(buffer);
      if (trailing !== null) {
        yield trailing;
      }
    }
  } finally {
    reader.releaseLock();
  }
}

async function parseProblemError(response: Response): Promise<ChatApiError> { // eslint-disable-line complexity
  let problem: ProblemDetail = {};
  try {
    const raw: unknown = await response.json();
    if (typeof raw === "object" && raw !== null) {
      problem = raw;
    }
  } catch {
    // Non-JSON error body
  }

  const retryHeader = response.headers.get("Retry-After");
  const parsedRetry = retryHeader ? Number.parseInt(retryHeader, 10) : Number.NaN;
  const retryAfterSeconds =
    Number.isFinite(parsedRetry) && parsedRetry > 0 ? parsedRetry : undefined;

  const code =
    typeof problem.code === "string" && problem.code.length > 0
      ? problem.code
      : response.status === 401
        ? "session_expired"
        : response.status === 409
          ? "turn_in_progress"
          : response.status === 429
            ? "rate_limited"
            : "http_error";

  const detail =
    typeof problem.detail === "string" && problem.detail.length > 0
      ? problem.detail
      : `Request failed with status ${String(response.status)}.`;

  return new ChatApiError(detail, {
    status: response.status,
    code,
    retryAfterSeconds,
  });
}

export class ChatApiClient {
  private readonly baseUrl: string;
  private readonly fetchImpl: typeof fetch;

  constructor(apiBase = "", fetchImpl?: typeof fetch) {
    const trimmed = apiBase.trim();
    let end = trimmed.length;
    while (end > 0 && trimmed[end - 1] === "/") {
      end -= 1;
    }
    const cleaned = trimmed.slice(0, end);
    if (
      cleaned !== "" &&
      !cleaned.startsWith("/") &&
      !cleaned.startsWith("http://") &&
      !cleaned.startsWith("https://")
    ) {
      throw new Error("apiBase must be empty, a relative path, or an http(s) URL.");
    }
    this.baseUrl = cleaned;
    this.fetchImpl = fetchImpl ?? ((...args) => globalThis.fetch(...args));
  }

  private url(path: string): string {
    return `${this.baseUrl}${path}`;
  }

  async createSession(
    accessCode?: string,
    signal?: AbortSignal
  ): Promise<ChatSessionResponse> {
    const hasCode = typeof accessCode === "string" && accessCode.length > 0;
    const headers: Record<string, string> = hasCode
      ? { Accept: "application/json", "Content-Type": "application/json" }
      : { Accept: "application/json" };
    const init: RequestInit = {
      method: "POST",
      credentials: "include",
      headers,
      signal,
    };
    if (hasCode) {
      init.body = JSON.stringify({ access_code: accessCode });
    }
    const response = await this.fetchImpl(this.url("/v1/chat/sessions"), init);
    if (!response.ok) {
      throw await parseProblemError(response);
    }
    return (await response.json()) as ChatSessionResponse;
  }

  async getHistory(signal?: AbortSignal): Promise<ChatHistoryResponse | null> {
    const response = await this.fetchImpl(
      this.url("/v1/chat/sessions/current/history"),
      {
        method: "GET",
        credentials: "include",
        headers: { Accept: "application/json" },
        signal,
      }
    );
    if (response.status === 401) {
      return null;
    }
    if (!response.ok) {
      throw await parseProblemError(response);
    }
    return (await response.json()) as ChatHistoryResponse;
  }

  async getVoiceConfig(signal?: AbortSignal): Promise<{ enabled: boolean }> {
    const response = await this.fetchImpl(this.url(VOICE_CONFIG_PATH), {
      method: "GET",
      headers: { Accept: "application/json" },
      signal,
    });
    if (!response.ok) {
      throw await parseProblemError(response);
    }
    const data = (await response.json()) as { enabled?: unknown };
    return { enabled: data.enabled === true };
  }

  async endSession(signal?: AbortSignal): Promise<void> {
    const response = await this.fetchImpl(
      this.url("/v1/chat/sessions/current:end"),
      {
        method: "POST",
        credentials: "include",
        headers: { Accept: "application/json" },
        signal,
      }
    );
    if (!response.ok && response.status !== 401) {
      throw await parseProblemError(response);
    }
  }

  async streamTextMessage(
    text: string,
    onEvent: (event: SseEvent) => void,
    signal?: AbortSignal
  ): Promise<StreamOutcome> {
    return this.streamPayload({ text }, onEvent, signal);
  }

  async streamActionEvent(
    event: ChatActionEventType,
    pendingActionId: string,
    onEvent: (event: SseEvent) => void,
    signal?: AbortSignal
  ): Promise<StreamOutcome> {
    return this.streamPayload(
      { event, pending_action_id: pendingActionId },
      onEvent,
      signal
    );
  }

  private async streamPayload(
    body: Record<string, string>,
    onEvent: (event: SseEvent) => void,
    signal?: AbortSignal
  ): Promise<StreamOutcome> {
    const response = await this.fetchImpl(
      this.url("/v1/chat/sessions/current/messages"),
      {
        method: "POST",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          Accept: "text/event-stream",
        },
        body: JSON.stringify(body),
        signal,
      }
    );

    if (response.status === 409) {
      const err = await parseProblemError(response);
      if (err.code === "turn_in_progress") {
        return { turnInProgress: true };
      }
      throw err;
    }

    if (!response.ok) {
      throw await parseProblemError(response);
    }

    if (!response.body) {
      throw new ChatApiError("Streaming response body was empty.", {
        status: response.status,
        code: "empty_stream",
      });
    }

    for await (const sseEvent of parseSseStream(response.body)) {
      onEvent(sseEvent);
    }
    return { turnInProgress: false };
  }
}
