import { LitElement, html, nothing, svg, type TemplateResult } from "lit";
import type { ChatMessage, PendingActionSummary, PendingActionType } from "../types.js";
import type { VoiceCallStatus, VoiceStatusDetail } from "./call-client.js";
import type { VoiceCallState, VoiceErrorPayload, VoiceOutcomePayload } from "./protocol.js";
import { voiceCallStyles } from "./voice-styles.js";

export interface VoiceCallClientLike extends EventTarget {
  readonly status: VoiceCallStatus;
  readonly muted: boolean;
  start(): Promise<void>;
  end(): void;
  setMuted(muted: boolean): void;
}

export interface VoiceClientHandlers {
  onStatus: (detail: VoiceStatusDetail) => void;
  onState: (state: VoiceCallState) => void;
  onCallerCaption: (detail: { text: string; final: boolean }) => void;
  onAgentCaption: (detail: { reply_id: number; text: string; final: boolean }) => void;
  onProposal: (summary: PendingActionSummary) => void;
  onOutcome: (outcome: VoiceOutcomePayload) => void;
  onError: (detail: VoiceErrorPayload) => void;
}

/** Subscribe to all VoiceCallClient events and return a single AbortController to detach them. */
export function bindVoiceClientEvents(
  client: VoiceCallClientLike,
  handlers: VoiceClientHandlers
): AbortController {
  const controller = new AbortController();
  const opts = { signal: controller.signal };
  client.addEventListener(
    "status",
    (ev: Event) => {
      handlers.onStatus((ev as CustomEvent<VoiceStatusDetail>).detail);
    },
    opts
  );
  client.addEventListener(
    "state",
    (ev: Event) => {
      handlers.onState((ev as CustomEvent<{ state: VoiceCallState }>).detail.state);
    },
    opts
  );
  client.addEventListener(
    "caller-caption",
    (ev: Event) => {
      handlers.onCallerCaption((ev as CustomEvent<{ text: string; final: boolean }>).detail);
    },
    opts
  );
  client.addEventListener(
    "agent-caption",
    (ev: Event) => {
      handlers.onAgentCaption(
        (ev as CustomEvent<{ reply_id: number; text: string; final: boolean }>).detail
      );
    },
    opts
  );
  client.addEventListener(
    "proposal",
    (ev: Event) => {
      handlers.onProposal(
        (ev as CustomEvent<{ summary: PendingActionSummary }>).detail.summary
      );
    },
    opts
  );
  client.addEventListener(
    "outcome",
    (ev: Event) => {
      handlers.onOutcome((ev as CustomEvent<{ outcome: VoiceOutcomePayload }>).detail.outcome);
    },
    opts
  );
  client.addEventListener(
    "error",
    (ev: Event) => {
      handlers.onError((ev as CustomEvent<VoiceErrorPayload>).detail);
    },
    opts
  );
  return controller;
}

/** Pure caption-list update for a caller_caption frame (replaces partial text, clears id on final). */
export function applyVoiceCallerCaption(
  messages: ChatMessage[],
  activeId: string | null,
  detail: { text: string; final: boolean },
  makeId: () => string
): { messages: ChatMessage[]; activeId: string | null } {
  const trimmed = detail.text.trim();
  if (!trimmed && !detail.final) {
    return { messages, activeId };
  }
  let nextMessages = messages;
  let nextId = activeId;
  if (activeId) {
    nextMessages = trimmed
      ? messages.map((m) => (m.id === activeId ? { ...m, text: detail.text } : m))
      : messages.filter((m) => m.id !== activeId);
  } else if (trimmed) {
    const id = makeId();
    nextMessages = [
      ...messages,
      {
        id,
        role: "user",
        text: detail.text,
        timestamp: new Date().toISOString(),
        source: "voice",
      },
    ];
    nextId = detail.final ? null : id;
  }
  return { messages: nextMessages, activeId: detail.final ? null : nextId };
}

/** Pure caption-list update for an agent_caption frame (appends partials, replaces on final). */
export function applyVoiceAgentCaption(
  messages: ChatMessage[],
  replyMap: Map<number, string>,
  detail: { reply_id: number; text: string; final: boolean },
  makeId: () => string
): ChatMessage[] {
  const existingId = replyMap.get(detail.reply_id);
  if (!existingId) {
    if (!detail.text.trim()) {
      return messages;
    }
    const id = makeId();
    replyMap.set(detail.reply_id, id);
    return [
      ...messages,
      {
        id,
        role: "assistant",
        text: detail.text,
        timestamp: new Date().toISOString(),
        source: "voice",
      },
    ];
  }
  if (detail.final) {
    return detail.text.trim()
      ? messages.map((m) => (m.id === existingId ? { ...m, text: detail.text } : m))
      : messages.filter((m) => m.id !== existingId || Boolean(m.outcome));
  }
  return messages.map((m) =>
    m.id === existingId ? { ...m, text: m.text + detail.text } : m
  );
}

export interface VoiceCallSnapshot {
  readonly status: VoiceCallStatus;
  readonly callState: VoiceCallState;
  readonly muted: boolean;
  readonly proposal: PendingActionSummary | null;
}

export interface VoiceControllerHost {
  createClient(): VoiceCallClientLike;
  makeId(prefix: string): string;
  getMessages(): ChatMessage[];
  setMessages(messages: ChatMessage[]): void;
  onSnapshot(snapshot: VoiceCallSnapshot): void;
  onError(text: string): void;
  onSessionExpired(): void;
  onAnnounce(text: string): void;
  onCallStarted(): void;
  onCallEnded(options: { reachedLive: boolean; hadError: boolean; endingChat: boolean }): void;
}

/** Coordinates one voice call's VoiceCallClient, captions, proposals, outcomes, and teardown. */
export class VoiceCallSessionController {
  private readonly host: VoiceControllerHost;
  private client: VoiceCallClientLike | null = null;
  private abort: AbortController | null = null;
  private status: VoiceCallStatus = "idle";
  private callState: VoiceCallState = "listening";
  private muted = false;
  private proposal: PendingActionSummary | null = null;
  private reachedLive = false;
  private hadError = false;
  private spokenYesAwaitingOutcome = false;
  private endingChat = false;
  private activeCallerCaptionId: string | null = null;
  private readonly agentCaptionIds = new Map<number, string>();
  private endResolvers: (() => void)[] = [];

  constructor(host: VoiceControllerHost) {
    this.host = host;
  }

  get isActive(): boolean {
    return this.status === "connecting" || this.status === "live" || this.status === "ending";
  }

  start(): void {
    if (this.isActive) {
      return;
    }
    this.reachedLive = false;
    this.hadError = false;
    this.spokenYesAwaitingOutcome = false;
    this.endingChat = false;
    this.activeCallerCaptionId = null;
    this.agentCaptionIds.clear();
    this.proposal = null;
    this.muted = false;
    this.callState = "listening";
    this.status = "connecting";
    this.publish();

    const client = this.host.createClient();
    this.attach(client);
    // Start synchronously inside the click handler so AudioContext/mic prompt qualify (F27).
    void client.start();
    this.host.onCallStarted();
  }

  toggleMute(): void {
    if (!this.client || this.status === "ending") {
      return;
    }
    this.muted = !this.muted;
    this.client.setMuted(this.muted);
    this.publish();
  }

  end(): void {
    this.client?.end();
  }

  endForChatClose(): Promise<void> {
    if (!this.isActive || !this.client) {
      return Promise.resolve();
    }
    this.endingChat = true;
    return new Promise<void>((resolve) => {
      this.endResolvers.push(resolve);
      this.client?.end();
    });
  }

  dispose(): void {
    if (this.client) {
      this.endingChat = true;
      this.client.end();
      this.detach();
    }
  }

  private publish(): void {
    this.host.onSnapshot({
      status: this.status,
      callState: this.callState,
      muted: this.muted,
      proposal: this.proposal,
    });
  }

  private attach(client: VoiceCallClientLike): void {
    this.detach();
    this.client = client;
    this.abort = bindVoiceClientEvents(client, {
      onStatus: (detail) => {
        this.handleStatus(detail);
      },
      onState: (state) => {
        this.callState = state;
        this.publish();
      },
      onCallerCaption: (detail) => {
        this.handleCallerCaption(detail);
      },
      onAgentCaption: (detail) => {
        this.handleAgentCaption(detail);
      },
      onProposal: (summary) => {
        this.proposal = summary;
        this.spokenYesAwaitingOutcome = false;
        this.publish();
      },
      onOutcome: (outcome) => {
        this.handleOutcome(outcome);
      },
      onError: (detail) => {
        this.handleError(detail);
      },
    });
  }

  private detach(): void {
    this.abort?.abort();
    this.abort = null;
    this.client = null;
  }

  private handleStatus(detail: VoiceStatusDetail): void {
    this.status = detail.status;
    if (detail.status === "live") {
      this.reachedLive = true;
      this.publish();
      return;
    }
    if (detail.status === "ended") {
      this.finalize();
      return;
    }
    this.publish();
  }

  private finalize(): void {
    this.detach();
    const summary = {
      reachedLive: this.reachedLive,
      hadError: this.hadError,
      endingChat: this.endingChat,
    };
    this.status = "idle";
    this.callState = "listening";
    this.muted = false;
    this.proposal = null;
    this.activeCallerCaptionId = null;
    this.agentCaptionIds.clear();
    this.spokenYesAwaitingOutcome = false;
    this.endingChat = false;
    this.publish();

    const resolvers = this.endResolvers;
    this.endResolvers = [];
    for (const resolve of resolvers) {
      resolve();
    }
    this.host.onCallEnded(summary);
  }

  private handleCallerCaption(detail: { text: string; final: boolean }): void {
    const updated = applyVoiceCallerCaption(
      this.host.getMessages(),
      this.activeCallerCaptionId,
      detail,
      () => this.host.makeId("vusr")
    );
    this.host.setMessages(updated.messages);
    this.activeCallerCaptionId = updated.activeId;
    if (detail.final && this.proposal !== null && isSpokenYesText(detail.text)) {
      this.spokenYesAwaitingOutcome = true;
    }
  }

  private handleAgentCaption(detail: {
    reply_id: number;
    text: string;
    final: boolean;
  }): void {
    const next = applyVoiceAgentCaption(
      this.host.getMessages(),
      this.agentCaptionIds,
      detail,
      () => this.host.makeId("vast")
    );
    this.host.setMessages(next);
  }

  private handleOutcome(outcome: VoiceOutcomePayload): void {
    this.spokenYesAwaitingOutcome = false;
    if (outcome.status !== "unknown") {
      this.proposal = null;
      this.publish();
    }
    this.host.setMessages([
      ...this.host.getMessages(),
      {
        id: this.host.makeId("vout"),
        role: "assistant",
        text: outcome.message,
        timestamp: new Date().toISOString(),
        source: "voice",
        outcome,
      },
    ]);
    this.host.onAnnounce(
      outcome.status === "unknown" ? `Not yet confirmed. ${outcome.message}` : outcome.message
    );
  }

  private handleError(detail: VoiceErrorPayload): void {
    this.hadError = true;
    const text = voiceErrorText(detail.code, {
      afterSpokenYes: this.spokenYesAwaitingOutcome,
    });
    if (text === null) {
      this.proposal = null;
      this.publish();
      this.host.onSessionExpired();
      return;
    }
    this.host.onError(text);
  }
}

export const VOICE_CALL_ENDED_NOTICE =
  "Call ended. The chat doesn't see what was said in the call.";

const SPOKEN_YES_DROP_SUFFIX =
  "If you had just confirmed a change, ask in the chat before booking again.";

const PROPOSAL_HEADINGS: Record<PendingActionType, string> = {
  book: "Confirm your booking",
  reschedule: "Confirm your reschedule",
  cancel: "Confirm cancellation",
  confirm: "Confirm your attendance",
  replace: "Confirm appointment change",
};

const VOICE_ERROR_MESSAGES: Readonly<Record<string, string>> = {
  mic_blocked:
    "Your browser is blocking the microphone. Allow it in the browser's site settings, or type instead.",
  mic_missing: "No microphone was found. You can type instead.",
  mic_in_use: "The microphone isn't working. Close other apps that use it, or type instead.",
  mic_failed: "The microphone isn't working. Close other apps that use it, or type instead.",
  unsupported: "Voice isn't supported in this browser. Please type instead.",
  voice_limit_reached: "Today's voice limit has been reached. Please type instead.",
  voice_busy: "All voice lines are busy. Please type instead, or try again in a few minutes.",
  rate_limited: "Too many attempts. Please wait a minute.",
  turn_in_progress: "Please wait for the current reply to finish, then try again.",
  voice_unavailable: "The call was interrupted. You can call again or type.",
  invalid_message: "The call was interrupted. You can call again or type.",
  connection_lost: "The call was interrupted. You can call again or type.",
};

const DROP_ERROR_CODES = new Set(["voice_unavailable", "invalid_message", "connection_lost"]);

const SPOKEN_YES_RE =
  /\b(?:yes|yeah|yep|yup|correct|confirm|go ahead|sounds good|that's right|that is right|book it|cancel it|reschedule it|replace it|do it|please do)\b/i;

export function voiceStatusLabel(status: VoiceCallStatus, state: VoiceCallState): string {
  if (status === "connecting") {
    return "Connecting";
  }
  if (status === "ending") {
    return "Ending";
  }
  switch (state) {
    case "listening":
      return "Listening";
    case "thinking":
      return "Thinking";
    case "working":
      return "Checking";
    case "speaking":
      return "Speaking";
  }
}

function statusIndicatorClass(status: VoiceCallStatus, state: VoiceCallState): string {
  if (status === "connecting") {
    return "connecting";
  }
  if (status === "ending") {
    return "ending";
  }
  return state;
}

/**
 * Pick the patient-facing message solely from `error.code` (ignoring server `message`, V5.2 §4).
 * Returns `null` for `session_expired`, which opens the existing expired-session screen.
 */
export function voiceErrorText(
  code: string,
  options?: { afterSpokenYes?: boolean }
): string | null {
  if (code === "session_expired") {
    return null;
  }
  const base = VOICE_ERROR_MESSAGES[code] ?? VOICE_ERROR_MESSAGES.connection_lost ?? "";
  const isDrop = !(code in VOICE_ERROR_MESSAGES) || DROP_ERROR_CODES.has(code);
  if (options?.afterSpokenYes && isDrop) {
    return `${base} ${SPOKEN_YES_DROP_SUFFIX}`;
  }
  return base;
}

export function isSpokenYesText(text: string): boolean {
  return SPOKEN_YES_RE.test(text);
}

function renderIcon(paths: TemplateResult): TemplateResult {
  return html`<svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
    ${paths}
  </svg>`;
}

const VOICE_ICONS = {
  mic: () =>
    renderIcon(
      svg`<rect x="9" y="2" width="6" height="11" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/>`
    ),
  micOff: () =>
    renderIcon(
      svg`<path d="M2 2l20 20"/><path d="M9 9v1a3 3 0 0 0 5.12 2.12M15 9.34V5a3 3 0 0 0-5.94-.6"/><path d="M17 16.95A7 7 0 0 1 5 10M12 17v4M8 21h8"/>`
    ),
  phoneOff: () =>
    renderIcon(
      svg`<path d="M10.68 13.31a16 16 0 0 0 3.41 2.6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7 2 2 0 0 1 1.72 2v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.42 19.42 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91"/><path d="M22 2L2 22"/>`
    ),
  clock: () => renderIcon(svg`<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>`),
};

export class VoiceCallView extends LitElement {
  static override styles = voiceCallStyles;

  static override properties = {
    status: { type: String },
    callState: { type: String, attribute: "call-state" },
    muted: { type: Boolean },
    proposal: { attribute: false },
  };

  status: VoiceCallStatus = "connecting";
  callState: VoiceCallState = "listening";
  muted = false;
  proposal: PendingActionSummary | null = null;

  focusEndCall(): void {
    void this.updateComplete.then(() => {
      this.shadowRoot?.querySelector<HTMLButtonElement>('[data-testid="voice-end-btn"]')?.focus();
    });
  }

  private handleToggleMute(): void {
    this.dispatchEvent(new CustomEvent("voice-toggle-mute", { bubbles: true, composed: true }));
  }

  private handleEndCall(): void {
    this.dispatchEvent(new CustomEvent("voice-end-call", { bubbles: true, composed: true }));
  }

  private renderProposal(): TemplateResult | typeof nothing {
    const proposal = this.proposal;
    if (!proposal) {
      return nothing;
    }
    return html`
      <section
        class="voice-proposal-card"
        data-testid="voice-proposal-card"
        aria-labelledby="voice-proposal-heading"
      >
        <p class="voice-proposal-eyebrow">Ready to confirm</p>
        <h3 id="voice-proposal-heading" class="voice-proposal-heading">
          ${PROPOSAL_HEADINGS[proposal.action_type]}
        </h3>
        <p class="voice-proposal-readback" data-testid="voice-proposal-readback">
          ${proposal.readback}
        </p>
        ${proposal.advisory_note
          ? html`
              <p class="voice-proposal-advisory" data-testid="voice-proposal-advisory">
                ${VOICE_ICONS.clock()}<span>${proposal.advisory_note}</span>
              </p>
            `
          : nothing}
        <p class="voice-proposal-hint" data-testid="voice-proposal-hint">
          Say yes to confirm, or say what to change.
        </p>
      </section>
    `;
  }

  override render(): TemplateResult {
    const label = voiceStatusLabel(this.status, this.callState);
    const indicatorCls = statusIndicatorClass(this.status, this.callState);
    const muteDisabled = this.status === "ending";

    return html`
      ${this.renderProposal()}
      <div class="voice-bar" role="region" aria-label="Voice call controls" data-testid="voice-bar">
        <div class="voice-status-group">
          <span class="voice-indicator ${indicatorCls}" aria-hidden="true"></span>
          <span class="voice-status-text" data-testid="voice-status">${label}</span>
          ${this.muted
            ? html`<span class="voice-muted-tag" data-testid="voice-muted-tag">Muted</span>`
            : nothing}
        </div>
        <div class="voice-controls">
          <button
            type="button"
            class="voice-mute-btn"
            data-testid="voice-mute-btn"
            aria-pressed=${this.muted ? "true" : "false"}
            ?disabled=${muteDisabled}
            @click=${() => {
              this.handleToggleMute();
            }}
          >
            ${this.muted ? VOICE_ICONS.micOff() : VOICE_ICONS.mic()}
            <span>${this.muted ? "Unmute" : "Mute"}</span>
          </button>
          <button
            type="button"
            class="voice-end-btn"
            data-testid="voice-end-btn"
            @click=${() => {
              this.handleEndCall();
            }}
          >
            ${VOICE_ICONS.phoneOff()}
            <span>End call</span>
          </button>
        </div>
      </div>
    `;
  }
}

if (typeof customElements !== "undefined" && !customElements.get("riverbend-voice-call-view")) {
  customElements.define("riverbend-voice-call-view", VoiceCallView);
}

declare global {
  interface HTMLElementTagNameMap {
    "riverbend-voice-call-view": VoiceCallView;
  }
}
