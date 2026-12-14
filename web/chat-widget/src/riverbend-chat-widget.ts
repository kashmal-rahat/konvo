import {
  LitElement,
  css,
  html,
  nothing,
  svg,
  type PropertyValues,
  type TemplateResult,
} from "lit";
import { renderSafeMarkdown } from "./markdown.js";
import { ChatApiClient, ChatApiError } from "./sse-client.js";
import { widgetStyles } from "./styles.js";
import type {
  ActionOutcomePayload,
  AppointmentSlot,
  ChatMessage,
  PendingActionSummary,
  SseEvent,
} from "./types.js";
import { VoiceCallClient } from "./voice/call-client.js";
import { isVoiceCaptureSupported } from "./voice/capture.js";
import {
  VOICE_CALL_ENDED_NOTICE,
  VoiceCallSessionController,
  type VoiceCallClientLike,
  type VoiceCallSnapshot,
  type VoiceCallView,
} from "./voice/voice-call-view.js";
import { voiceWidgetStyles } from "./voice/voice-styles.js";

function nextId(prefix: string): string {
  return `${prefix}-${String(Date.now())}-${Math.random().toString(36).slice(2, 8)}`;
}

const DEFAULT_CLINIC_TIME_ZONE = "America/Denver";

/** Decorative inline SVG icons (no icon library; CSP-safe, no style attributes). */
function icon(paths: TemplateResult, name?: string): TemplateResult {
  return html`<svg
    class="icon"
    viewBox="0 0 24 24"
    data-icon=${name ?? nothing}
    aria-hidden="true"
    focusable="false"
  >
    ${paths}
  </svg>`;
}

const ICONS = {
  calendarPlus: () =>
    icon(svg`<rect x="4" y="5" width="16" height="16" rx="2"/><path d="M16 3v4M8 3v4M4 11h16M12 14v4M10 16h4"/>`),
  refresh: () =>
    icon(svg`<path d="M20 11a8 8 0 0 0-14.9-4M4 4v3.5h3.5M4 13a8 8 0 0 0 14.9 4M20 20v-3.5h-3.5"/>`),
  shieldCheck: () =>
    icon(svg`<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>`),
  mapPin: () =>
    icon(svg`<path d="M12 21s-7-6.2-7-11a7 7 0 0 1 14 0c0 4.8-7 11-7 11z"/><circle cx="12" cy="10" r="2.5"/>`),
  chevronRight: () => icon(svg`<path d="M9 6l6 6-6 6"/>`),
  alertCircle: () => icon(svg`<circle cx="12" cy="12" r="9"/><path d="M12 8v4M12 16h.01"/>`),
  calendar: () =>
    icon(svg`<rect x="4" y="5" width="16" height="16" rx="2"/><path d="M16 3v4M8 3v4M4 11h16"/>`),
  clock: () => icon(svg`<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>`),
  check: () => icon(svg`<path d="M5 12l5 5 9-10"/>`),
  copy: () =>
    icon(svg`<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>`),
  arrowUp: () => icon(svg`<path d="M12 19V5M5 12l7-7 7 7"/>`),
  phone: () =>
    icon(
      svg`<path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z"/>`,
      "phone"
    ),
};

interface QuickStartTile {
  label: string;
  message: string;
  renderIcon: () => TemplateResult;
}

/** Quick-start tiles only send ordinary chat text; they never call APIs or skip any checks. */
const QUICK_START_TILES: readonly QuickStartTile[] = [
  {
    label: "Book a visit",
    message: "I'd like to book an appointment.",
    renderIcon: ICONS.calendarPlus,
  },
  {
    label: "Reschedule or cancel",
    message: "I need to reschedule or cancel an appointment.",
    renderIcon: ICONS.refresh,
  },
  {
    label: "Insurance we accept",
    message: "Which insurance plans do you accept?",
    renderIcon: ICONS.shieldCheck,
  },
  {
    label: "Hours, parking, directions",
    message: "What are your hours, parking, and directions?",
    renderIcon: ICONS.mapPin,
  },
];

const PENDING_HEADINGS: Record<PendingActionSummary["action_type"], string> = {
  book: "Confirm your booking",
  reschedule: "Confirm your reschedule",
  cancel: "Confirm cancellation",
  confirm: "Confirm your attendance",
  replace: "Confirm appointment change",
};

interface SlotDayGroup {
  key: string;
  label: string;
  slots: { slot: AppointmentSlot; timeLabel: string }[];
}

/**
 * Group slots by local day for display. Pills show the time only; the full server
 * `display_label` stays in the accessible name. Falls back to the label on any formatting error.
 */
function groupSlotsByDay(slots: AppointmentSlot[], timeZone: string): SlotDayGroup[] {
  const groups: SlotDayGroup[] = [];
  let dayKeyFmt: Intl.DateTimeFormat;
  let dayLabelFmt: Intl.DateTimeFormat;
  let timeFmt: Intl.DateTimeFormat;
  try {
    dayKeyFmt = new Intl.DateTimeFormat("en-CA", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    });
    dayLabelFmt = new Intl.DateTimeFormat("en-US", {
      timeZone,
      weekday: "short",
      month: "short",
      day: "numeric",
    });
    timeFmt = new Intl.DateTimeFormat("en-US", { timeZone, hour: "numeric", minute: "2-digit" });
  } catch {
    return [
      {
        key: "all",
        label: "Available times",
        slots: slots.map((slot) => ({ slot, timeLabel: slot.display_label })),
      },
    ];
  }

  for (const slot of slots) {
    const start = new Date(slot.starts_at);
    let key = "unknown";
    let label = "Available times";
    let timeLabel = slot.display_label;
    if (!Number.isNaN(start.getTime())) {
      key = dayKeyFmt.format(start);
      label = dayLabelFmt.format(start);
      timeLabel = timeFmt.format(start);
    }
    let group = groups.find((g) => g.key === key);
    if (!group) {
      group = { key, label, slots: [] };
      groups.push(group);
    }
    group.slots.push({ slot, timeLabel });
  }
  return groups;
}

export class RiverbendChatWidget extends LitElement {
  static override styles = css`
    ${widgetStyles}
    ${voiceWidgetStyles}
  `;

  static override properties = {
    apiBase: { type: String, attribute: "api-base" },
    widgetTitle: { type: String, attribute: "widget-title" },
    fallbackContact: { type: String, attribute: "fallback-contact" },
    messages: { state: true },
    pendingAction: { state: true },
    degradedBanner: { state: true },
    errorMessage: { state: true },
    draftText: { state: true },
    isInitializing: { state: true },
    isStreaming: { state: true },
    accessCodeRequired: { state: true },
    accessCodeError: { state: true },
    isSubmittingAccessCode: { state: true },
    sessionEnded: { state: true },
    sessionExpired: { state: true },
    showEndDialog: { state: true },
    copiedCode: { state: true },
    srAnnouncement: { state: true },
    voiceEnabled: { state: true },
    voiceSnapshot: { state: true },
  };

  apiBase = "";
  widgetTitle = "Riverbend Scheduling Assistant";
  fallbackContact = "";

  /** Injectable voice helpers (overridden only in unit tests). */
  checkVoiceSupported: () => boolean = () => isVoiceCaptureSupported();
  createVoiceClient: (apiBase: string) => VoiceCallClientLike = (apiBase) =>
    new VoiceCallClient({ apiBase });

  private messages: ChatMessage[] = [];
  private pendingAction: PendingActionSummary | null = null;
  private degradedBanner: string | null = null;
  private errorMessage: string | null = null;
  private draftText = "";
  private isInitializing = true;
  private isStreaming = false;
  private accessCodeRequired = false;
  private accessCodeError: string | null = null;
  private isSubmittingAccessCode = false;
  private sessionEnded = false;
  private sessionExpired = false;
  private showEndDialog = false;
  private copiedCode: string | null = null;
  private srAnnouncement = "";
  private voiceEnabled = false;
  private voiceSnapshot: VoiceCallSnapshot = {
    status: "idle",
    callState: "listening",
    muted: false,
    proposal: null,
  };

  private client: ChatApiClient = new ChatApiClient("");
  private abortController: AbortController | null = null;
  private voiceConfigAbort: AbortController | null = null;
  private copyResetTimer: ReturnType<typeof setTimeout> | null = null;
  private readonly voiceController = new VoiceCallSessionController({
    createClient: () => this.createVoiceClient(this.apiBase),
    makeId: (prefix) => nextId(prefix),
    getMessages: () => this.messages,
    setMessages: (messages) => {
      this.messages = messages;
      void this.updateComplete.then(() => {
        this.scrollLogToBottom();
      });
    },
    onSnapshot: (snapshot) => {
      this.voiceSnapshot = snapshot;
    },
    onError: (text) => {
      this.errorMessage = text;
      this.announce(text);
    },
    onSessionExpired: () => {
      this.sessionExpired = true;
      this.pendingAction = null;
      this.errorMessage = null;
      this.announce("Your session has expired. Start a new chat to continue.");
      void this.updateComplete.then(() => {
        this.shadowRoot
          ?.querySelector<HTMLButtonElement>('[data-testid="start-new-chat-btn"]')
          ?.focus();
      });
    },
    onAnnounce: (text) => {
      this.announce(text);
    },
    onCallStarted: () => {
      void this.updateComplete.then(() => {
        this.shadowRoot?.querySelector<VoiceCallView>("riverbend-voice-call-view")?.focusEndCall();
      });
    },
    onCallEnded: (summary) => {
      this.handleVoiceCallEnded(summary);
    },
  });

  override connectedCallback(): void {
    super.connectedCallback();
    this.client = new ChatApiClient(this.apiBase);
    void this.initializeSession();
    void this.loadVoiceConfig();
  }

  override disconnectedCallback(): void {
    super.disconnectedCallback();
    this.abortController?.abort();
    this.voiceConfigAbort?.abort();
    this.voiceConfigAbort = null;
    this.voiceController.dispose();
    if (this.copyResetTimer !== null) {
      clearTimeout(this.copyResetTimer);
      this.copyResetTimer = null;
    }
  }

  protected override willUpdate(changed: PropertyValues<this>): void {
    if (changed.has("apiBase")) {
      this.client = new ChatApiClient(this.apiBase);
    }
  }

  private announce(message: string): void {
    this.srAnnouncement = "";
    queueMicrotask(() => {
      this.srAnnouncement = message;
    });
  }

  private scrollLogToBottom(): void {
    const log = this.shadowRoot?.querySelector<HTMLElement>(".chat-log");
    if (log) {
      log.scrollTop = log.scrollHeight;
    }
  }

  private focusAccessCodeInput(): void {
    void this.updateComplete.then(() => {
      this.shadowRoot
        ?.querySelector<HTMLInputElement>('[data-testid="access-code-input"]')
        ?.focus();
    });
  }

  private formatRateLimitWait(retryAfterSeconds?: number): string {
    return retryAfterSeconds
      ? ` Please wait ${String(retryAfterSeconds)} seconds and try again.`
      : " Please wait a moment and try again.";
  }

  private async probeSessionCreation(announceNew: boolean): Promise<boolean> {
    try {
      await this.client.createSession();
      this.accessCodeRequired = false;
      this.accessCodeError = null;
      this.messages = [];
      this.pendingAction = null;
      if (announceNew) {
        this.announce("Started a new scheduling chat session.");
      }
      return true;
    } catch (err) {
      if (
        err instanceof ChatApiError &&
        err.status === 403 &&
        err.code === "access_code_required"
      ) {
        this.accessCodeRequired = true;
        this.accessCodeError = null;
        this.errorMessage = null;
        return false;
      }
      this.handleApiFailure(err);
      return false;
    }
  }

  private async initializeSession(): Promise<void> {
    this.isInitializing = true;
    this.errorMessage = null;
    this.accessCodeError = null;
    this.sessionEnded = false;
    this.sessionExpired = false;

    try {
      const history = await this.client.getHistory();
      if (history !== null) {
        this.accessCodeRequired = false;
        this.messages = history.messages.map((item) => ({
          id: nextId("hist"),
          role: item.role,
          text: item.text,
          timestamp: item.timestamp,
        }));
        this.pendingAction = history.pending_action;
      } else {
        await this.probeSessionCreation(false);
      }
    } catch (err) {
      this.handleApiFailure(err);
    } finally {
      this.isInitializing = false;
      await this.updateComplete;
      if (!this.accessCodeRequired) {
        this.scrollLogToBottom();
      }
    }
  }

  private async startNewChat(): Promise<void> {
    this.messages = [];
    this.pendingAction = null;
    this.degradedBanner = null;
    this.errorMessage = null;
    this.accessCodeError = null;
    this.draftText = "";
    this.sessionEnded = false;
    this.sessionExpired = false;
    this.copiedCode = null;
    this.isInitializing = true;

    let sessionOpened = false;
    try {
      sessionOpened = await this.probeSessionCreation(true);
    } finally {
      this.isInitializing = false;
      await this.updateComplete;
      if (this.accessCodeRequired) {
        this.focusAccessCodeInput();
      } else if (sessionOpened) {
        this.shadowRoot?.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')?.focus();
      }
    }
  }

  private async handleAccessCodeSubmit(event: Event): Promise<void> { // eslint-disable-line complexity
    event.preventDefault();
    if (this.isSubmittingAccessCode) {
      return;
    }

    const inputEl = this.shadowRoot?.querySelector<HTMLInputElement>(
      '[data-testid="access-code-input"]'
    );
    // Keep the access code strictly in a local variable for this single request.
    const rawCode = inputEl?.value.trim() ?? "";
    if (!rawCode) {
      this.accessCodeError = "Please enter your access code.";
      this.focusAccessCodeInput();
      return;
    }

    this.isSubmittingAccessCode = true;
    this.accessCodeError = null;
    this.errorMessage = null;

    try {
      await this.client.createSession(rawCode);
      if (inputEl) {
        inputEl.value = "";
      }
      this.accessCodeRequired = false;
      this.accessCodeError = null;
      this.messages = [];
      this.pendingAction = null;
      this.announce("Access code accepted. Chat session started.");
      await this.updateComplete;
      this.shadowRoot?.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')?.focus();
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        return;
      }
      if (err instanceof ChatApiError) {
        if (err.code === "access_code_invalid") {
          this.accessCodeError =
            "That access code was not recognized. Please check the code and try again.";
        } else {
          if (inputEl) {
            inputEl.value = "";
          }
          if (err.code === "access_code_required") {
            this.accessCodeError = "Please enter your access code.";
          } else if (err.code === "rate_limited") {
            this.accessCodeError = `Too many incorrect access code attempts.${this.formatRateLimitWait(err.retryAfterSeconds)}`;
          } else if (err.code === "validation_error" && err.status === 422) {
            this.accessCodeError = "Please enter a valid access code.";
          } else {
            this.accessCodeError =
              "We could not start your chat session right now. Please refresh and try again.";
          }
        }
      } else {
        const contactSuffix = this.fallbackContact.trim()
          ? ` or contact ${this.fallbackContact.trim()}`
          : " or contact the outpatient scheduling desk";
        this.accessCodeError = `We could not verify your access code right now. Please try again shortly${contactSuffix}.`;
      }
      this.focusAccessCodeInput();
    } finally {
      this.isSubmittingAccessCode = false;
    }
  }

  private handleApiFailure(err: unknown): void {
    if (err instanceof DOMException && err.name === "AbortError") {
      return;
    }
    if (err instanceof ChatApiError) {
      if (err.code === "session_expired" || err.status === 401) {
        this.sessionExpired = true;
        this.pendingAction = null;
        this.errorMessage = null;
        this.announce("Your session has expired. Start a new chat to continue.");
        void this.updateComplete.then(() => {
          this.shadowRoot
            ?.querySelector<HTMLButtonElement>('[data-testid="start-new-chat-btn"]')
            ?.focus();
        });
        return;
      }
      if (err.code === "rate_limited" || err.status === 429) {
        const waitText = err.retryAfterSeconds
          ? ` Please wait ${String(err.retryAfterSeconds)} seconds and try again.`
          : " Please wait a moment and try again.";
        this.errorMessage = `Too many requests right now.${waitText}`;
        return;
      }
      this.errorMessage = err.message;
      return;
    }
    const contactSuffix = this.fallbackContact.trim()
      ? ` or contact ${this.fallbackContact.trim()}`
      : " or contact the outpatient scheduling desk";
    this.errorMessage = `We could not reach online scheduling right now. Please try again shortly${contactSuffix}.`;
  }

  private async sendText(rawText: string): Promise<void> {
    const trimmed = rawText.trim();
    if (
      !trimmed ||
      this.isStreaming ||
      this.isInitializing ||
      this.sessionEnded ||
      this.sessionExpired ||
      this.isVoiceCallActive
    ) {
      return;
    }

    this.errorMessage = null;
    this.draftText = "";
    const userMessage: ChatMessage = {
      id: nextId("usr"),
      role: "user",
      text: trimmed,
      timestamp: new Date().toISOString(),
    };
    const assistantId = nextId("ast");
    const assistantMessage: ChatMessage = {
      id: assistantId,
      role: "assistant",
      text: "",
      timestamp: new Date().toISOString(),
    };

    this.messages = [...this.messages, userMessage, assistantMessage];
    this.isStreaming = true;
    await this.updateComplete;
    this.scrollLogToBottom();

    this.abortController = new AbortController();
    const turnState = { pendingReceived: false };

    try {
      const outcome = await this.client.streamTextMessage(
        trimmed,
        (sseEvent) => {
          if (sseEvent.event === "pending_action") {
            turnState.pendingReceived = true;
          }
          this.applySseEvent(assistantId, sseEvent);
        },
        this.abortController.signal
      );

      if (outcome.turnInProgress) {
        // Absorb 409 turn_in_progress cleanly: remove unprocessed turn bubbles, restore draft, avoid scary alerts
        this.messages = this.messages.filter(
          (m) => m.id !== assistantId && m.id !== userMessage.id
        );
        this.draftText = trimmed;
        this.announce("Previous request is still finishing. Please wait a moment.");
      } else {
        this.pruneEmptyAssistantBubble(assistantId);
      }
    } catch (err) {
      this.pruneEmptyAssistantBubble(assistantId);
      this.handleApiFailure(err);
    } finally {
      this.isStreaming = false;
      this.abortController = null;
      await this.updateComplete;
      this.scrollLogToBottom();
      if (turnState.pendingReceived) {
        this.focusPendingCard();
      }
    }
  }

  private async handleActionButton(eventType: "confirm" | "decline"): Promise<void> {
    const currentPending = this.pendingAction;
    if (
      !currentPending ||
      this.isStreaming ||
      this.sessionEnded ||
      this.sessionExpired ||
      this.isVoiceCallActive
    ) {
      return;
    }

    this.errorMessage = null;
    const userLabel = eventType === "confirm" ? "Confirmed" : "Requested a change";
    const userMessage: ChatMessage = {
      id: nextId("usr"),
      role: "user",
      text: userLabel,
      timestamp: new Date().toISOString(),
    };
    const assistantId = nextId("ast");
    const assistantMessage: ChatMessage = {
      id: assistantId,
      role: "assistant",
      text: "",
      timestamp: new Date().toISOString(),
    };

    this.messages = [...this.messages, userMessage, assistantMessage];
    this.isStreaming = true;
    await this.updateComplete;
    this.scrollLogToBottom();

    this.abortController = new AbortController();
    try {
      const outcome = await this.client.streamActionEvent(
        eventType,
        currentPending.pending_action_id,
        (sseEvent) => {
          this.applySseEvent(assistantId, sseEvent);
        },
        this.abortController.signal
      );

      if (outcome.turnInProgress) {
        this.messages = this.messages.filter((m) => m.id !== assistantId && m.id !== userMessage.id);
        this.announce("Previous action is still processing. Please wait a moment.");
      } else {
        this.pruneEmptyAssistantBubble(assistantId);
      }
    } catch (err) {
      this.pruneEmptyAssistantBubble(assistantId);
      this.handleApiFailure(err);
    } finally {
      this.isStreaming = false;
      this.abortController = null;
      await this.updateComplete;
      this.scrollLogToBottom();
      if (eventType === "decline") {
        this.shadowRoot?.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')?.focus();
      }
    }
  }

  private applySseEvent(assistantId: string, sseEvent: SseEvent): void { // eslint-disable-line complexity
    switch (sseEvent.event) {
      case "token":
        this.updateAssistantMessage(assistantId, (msg) => ({
          ...msg,
          text: msg.text + sseEvent.data.text,
        }));
        break;
      case "slots":
        this.updateAssistantMessage(assistantId, (msg) => ({
          ...msg,
          slots: sseEvent.data.slots,
          slotsTimeZone: sseEvent.data.time_zone ?? undefined,
          hasMoreSlots: Boolean(sseEvent.data.next_cursor),
        }));
        this.announce(
          `${String(sseEvent.data.slots.length)} available appointment times shown.`
        );
        break;
      case "pending_action":
        this.pendingAction = sseEvent.data;
        this.announce("Action confirmation required. Review the readback card below.");
        break;
      case "handoff":
        this.updateAssistantMessage(assistantId, (msg) => ({
          ...msg,
          handoff: sseEvent.data,
        }));
        break;
      case "error":
        if (sseEvent.data.code === "session_expired") {
          this.sessionExpired = true;
          this.pendingAction = null;
        } else {
          this.errorMessage = sseEvent.data.message;
        }
        break;
      case "done": {
        if (sseEvent.data.degraded) {
          const contactSuffix = this.fallbackContact.trim()
            ? ` Please contact ${this.fallbackContact.trim()}.`
            : " Please try again shortly or contact the outpatient scheduling desk.";
          this.degradedBanner =
            sseEvent.data.banner ??
            `Online scheduling is temporarily unavailable.${contactSuffix}`;
        }
        const outcome = sseEvent.data.outcome;
        if (outcome) {
          this.updateAssistantMessage(assistantId, (msg) => ({
            ...msg,
            outcome,
          }));
          if (outcome.status !== "unknown") {
            this.pendingAction = null;
          }
          if (outcome.status === "succeeded" && outcome.confirmation_code) {
            this.announce(
              `Appointment confirmed. Your confirmation code is ${outcome.confirmation_code}.`
            );
          }
        }
        if (sseEvent.data.pending_active === false && this.pendingAction !== null) {
          this.pendingAction = null;
          if (!outcome) {
            this.announce("Pending confirmation card is no longer active and has been closed.");
          }
        }
        break;
      }
    }
  }

  private updateAssistantMessage(
    assistantId: string,
    updater: (msg: ChatMessage) => ChatMessage
  ): void {
    this.messages = this.messages.map((m) => (m.id === assistantId ? updater(m) : m));
    void this.updateComplete.then(() => {
      this.scrollLogToBottom();
    });
  }

  private pruneEmptyAssistantBubble(assistantId: string): void {
    this.messages = this.messages.filter((m) => {
      if (m.id !== assistantId) {
        return true;
      }
      return (
        m.text.trim().length > 0 ||
        Boolean(m.slots?.length) ||
        Boolean(m.handoff) ||
        Boolean(m.outcome)
      );
    });
  }

  private focusPendingCard(): void {
    const heading = this.shadowRoot?.querySelector<HTMLElement>('[data-testid="pending-heading"]');
    heading?.focus();
  }

  private handleSelectSlot(messageId: string, slot: AppointmentSlot): void {
    if (this.slotsDisabled) {
      return;
    }
    this.messages = this.messages.map((m) =>
      m.id === messageId ? { ...m, selectedSlotId: slot.slot_id } : m
    );
    // Send clean human-readable label (never expose opaque HMAC slot_id in patient bubbles)
    void this.sendText(`I'd like to select ${slot.display_label}`);
  }

  /** Quick-start tiles and "More times" only send ordinary chat text through sendText. */
  private handleQuickMessage(text: string): void {
    if (this.isVoiceCallActive) {
      return;
    }
    void this.sendText(text);
  }

  /**
   * Only the most recent set of slot pills stays selectable. Older sets are stale, and so is the
   * latest set once a change has been completed after it (an outcome card follows it).
   */
  private get latestSlotsMessageId(): string | null {
    for (let i = this.messages.length - 1; i >= 0; i -= 1) {
      const m = this.messages[i];
      if (m?.outcome) {
        return null;
      }
      if (m?.slots && m.slots.length > 0) {
        return m.id;
      }
    }
    return null;
  }

  private async handleCopyCode(code: string): Promise<void> {
    try {
      const clipboard = navigator.clipboard as Clipboard | undefined;
      if (clipboard && typeof clipboard.writeText === "function") {
        await clipboard.writeText(code);
      } else {
        throw new Error("Clipboard API unavailable");
      }
      this.copiedCode = code;
      this.announce("Confirmation code copied to clipboard.");
      if (this.copyResetTimer !== null) {
        clearTimeout(this.copyResetTimer);
      }
      this.copyResetTimer = setTimeout(() => {
        this.copiedCode = null;
      }, 3000);
    } catch {
      this.announce(`Unable to access clipboard. Please write down code ${code}.`);
    }
  }

  private openEndDialog(): void {
    this.showEndDialog = true;
    void this.updateComplete.then(() => {
      this.shadowRoot
        ?.querySelector<HTMLButtonElement>('[data-testid="cancel-end-chat-btn"]')
        ?.focus();
    });
  }

  private closeEndDialog(): void {
    this.showEndDialog = false;
    void this.updateComplete.then(() => {
      this.shadowRoot?.querySelector<HTMLButtonElement>('[data-testid="end-chat-btn"]')?.focus();
    });
  }

  private handleDialogKeydown(event: KeyboardEvent): void { // eslint-disable-line complexity
    if (event.key === "Escape") {
      event.preventDefault();
      this.closeEndDialog();
      return;
    }
    if (event.key === "Tab") {
      const focusables = Array.from(
        this.shadowRoot?.querySelectorAll<HTMLElement>('[role="dialog"] button') ?? []
      );
      if (focusables.length < 2) {
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = this.shadowRoot?.activeElement;
      if (event.shiftKey && active === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first?.focus();
      }
    }
  }

  private async confirmEndChat(): Promise<void> {
    this.showEndDialog = false;
    await this.voiceController.endForChatClose();
    this.abortController?.abort();
    try {
      await this.client.endSession();
    } catch {
      // Clear local state regardless so patient privacy is protected immediately
    }
    this.messages = [];
    this.pendingAction = null;
    this.degradedBanner = null;
    this.errorMessage = null;
    this.draftText = "";
    this.copiedCode = null;
    this.isStreaming = false;
    this.sessionEnded = true;
    this.sessionExpired = false;
    this.announce("Chat ended and conversation cleared.");
    await this.updateComplete;
    this.shadowRoot
      ?.querySelector<HTMLButtonElement>('[data-testid="start-new-chat-btn"]')
      ?.focus();
  }

  private get isVoiceCallActive(): boolean {
    const s = this.voiceSnapshot.status;
    return s === "connecting" || s === "live" || s === "ending";
  }

  private get canShowVoiceButton(): boolean {
    return this.voiceEnabled && this.checkVoiceSupported();
  }

  private async loadVoiceConfig(): Promise<void> {
    if (!this.checkVoiceSupported()) {
      this.voiceEnabled = false;
      return;
    }
    this.voiceConfigAbort?.abort();
    const controller = new AbortController();
    this.voiceConfigAbort = controller;
    try {
      const cfg = await this.client.getVoiceConfig(controller.signal);
      if (!controller.signal.aborted) {
        this.voiceEnabled = cfg.enabled;
      }
    } catch {
      if (!controller.signal.aborted) {
        this.voiceEnabled = false;
      }
    }
  }

  private startVoiceCall(): void {
    if (this.composerDisabled || this.pendingAction !== null || !this.canShowVoiceButton) {
      return;
    }
    this.errorMessage = null;
    this.voiceController.start();
  }

  private handleVoiceCallEnded(summary: {
    reachedLive: boolean;
    hadError: boolean;
    endingChat: boolean;
  }): void {
    if (summary.endingChat || this.sessionEnded || this.sessionExpired) {
      return;
    }
    if (summary.reachedLive) {
      this.messages = [
        ...this.messages,
        {
          id: nextId("vnotice"),
          role: "assistant",
          text: VOICE_CALL_ENDED_NOTICE,
          timestamp: new Date().toISOString(),
          kind: "voice-notice",
        },
      ];
      if (!summary.hadError) {
        this.announce(VOICE_CALL_ENDED_NOTICE);
      }
    }
    void this.updateComplete.then(() => {
      this.scrollLogToBottom();
      const target =
        this.shadowRoot?.querySelector<HTMLElement>('[data-testid="start-voice-btn"]') ??
        this.shadowRoot?.querySelector<HTMLElement>('[data-testid="chat-input"]');
      target?.focus();
    });
  }

  private handleInput(event: Event): void {
    const target = event.target as HTMLTextAreaElement;
    this.draftText = target.value;
  }

  private handleInputKeydown(event: KeyboardEvent): void {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      void this.sendText(this.draftText);
    }
  }

  private handleSubmit(event: Event): void {
    event.preventDefault();
    void this.sendText(this.draftText);
  }

  private renderOutcomeCard(
    outcome: ActionOutcomePayload,
    isVoice = false
  ): TemplateResult | typeof nothing {
    if (outcome.status === "unknown" && isVoice) {
      return html`
        <div
          class="outcome-card outcome-card-unknown"
          data-testid="outcome-card"
          data-outcome-status="unknown"
          role="region"
          aria-label="Appointment request not yet confirmed"
        >
          <p class="outcome-title">
            <span class="outcome-check">${ICONS.clock()}</span>
            Not yet confirmed
          </p>
          <p class="outcome-hint">
            Your request was submitted, but confirmation has not arrived yet. Please check your
            appointment status before booking again.
          </p>
        </div>
      `;
    }
    if (outcome.status !== "succeeded" || !outcome.confirmation_code) {
      return nothing;
    }
    const code = outcome.confirmation_code;
    const isCopied = this.copiedCode === code;
    return html`
      <div
        class="outcome-card"
        data-testid="outcome-card"
        role="region"
        aria-label="Appointment confirmation code"
      >
        <p class="outcome-title">
          <span class="outcome-check">${ICONS.check()}</span>
          You're all set
        </p>
        <p class="outcome-label">Confirmation code</p>
        <div class="outcome-code-row">
          <span class="confirmation-code" data-testid="confirmation-code">${code}</span>
          <button
            type="button"
            class="copy-code-btn"
            data-testid="copy-code-btn"
            @click=${() => {
              void this.handleCopyCode(code);
            }}
          >
            ${isCopied ? ICONS.check() : ICONS.copy()}<span
              >${isCopied ? "Copied!" : "Copy confirmation code"}</span
            >
          </button>
        </div>
        <p class="outcome-hint">
          Save or copy this code before ending chat — we do not send email or text copies.
        </p>
      </div>
    `;
  }

  private renderSlots(message: ChatMessage): TemplateResult | typeof nothing {
    if (!message.slots || message.slots.length === 0) {
      return nothing;
    }
    // Older pill sets, and any set while a Confirm card is open, are stale: keep them visible
    // (with the chosen pill highlighted) but not selectable.
    const isStale =
      message.id !== this.latestSlotsMessageId || this.pendingAction !== null;
    const disabled = this.slotsDisabled || isStale;
    const groups = groupSlotsByDay(
      message.slots,
      message.slotsTimeZone ?? DEFAULT_CLINIC_TIME_ZONE
    );
    // The API's default page spreads slots across days (often one per day). Tile those days in a
    // compact grid; keep the stacked layout when several times share a day (preferred-time search).
    const compact = groups.length > 1 && groups.every((g) => g.slots.length <= 2);
    return html`
      <div
        class="slots-group"
        role="group"
        aria-label="Available appointment times"
        data-testid="slots-group"
      >
        <div class="slot-days ${compact ? "compact" : ""}">
        ${groups.map(
          (group) => html`
            <div class="slot-day">
              <p class="slot-day-heading">${ICONS.calendar()}${group.label}</p>
              <div class="slot-pills">
                ${group.slots.map(
                  ({ slot, timeLabel }) => html`
                    <button
                      type="button"
                      class="slot-card"
                      data-testid="slot-card"
                      aria-pressed=${message.selectedSlotId === slot.slot_id ? "true" : "false"}
                      ?disabled=${disabled}
                      @click=${() => {
                        this.handleSelectSlot(message.id, slot);
                      }}
                    >
                      <span aria-hidden="true">${timeLabel}</span>
                      <span class="sr-only"
                        >${slot.display_label}, ${slot.duration_minutes} min</span
                      >
                    </button>
                  `
                )}
              </div>
            </div>
          `
        )}
        </div>
        ${message.hasMoreSlots && !isStale
          ? html`
              <div>
                <button
                  type="button"
                  class="more-times-btn"
                  data-testid="more-times-btn"
                  ?disabled=${disabled}
                  @click=${() => {
                    this.handleQuickMessage("Show me more times");
                  }}
                >
                  More times
                </button>
              </div>
            `
          : nothing}
      </div>
    `;
  }

  private renderMessage(message: ChatMessage): TemplateResult {
    if (message.kind === "voice-notice") {
      return html`
        <div class="voice-notice" data-testid="voice-call-ended-notice">${message.text}</div>
      `;
    }
    const senderLabel = message.role === "user" ? "You" : "Scheduling Assistant";
    const isVoice = message.source === "voice";
    const renderAssistantBody = message.role === "assistant" && !isVoice;
    return html`
      <div class="message-row ${message.role}" data-testid="message-${message.role}">
        <span class="message-sender sr-only">${senderLabel}</span>
        ${isVoice ? html`<span class="voice-badge" data-testid="voice-badge">Voice</span>` : nothing}
        ${message.text
          ? renderAssistantBody
            ? html`<div class="message-bubble">${renderSafeMarkdown(message.text)}</div>`
            : html`<div class="message-bubble">${message.text}</div>`
          : nothing}
        ${this.renderSlots(message)}
        ${message.handoff
          ? html`
              <div
                class="handoff-card"
                data-testid="handoff-card"
                role="region"
                aria-label="Clinic staff contact details"
              >
                <p>Contact Riverbend Outpatient Scheduling</p>
                <p><strong>Phone:</strong> ${message.handoff.clinic_phone}</p>
                <p><strong>Hours:</strong> ${message.handoff.office_hours_summary}</p>
                <p>
                  No outbound callback queue is active — please call our scheduling desk during
                  office hours.
                </p>
              </div>
            `
          : nothing}
        ${message.outcome ? this.renderOutcomeCard(message.outcome, isVoice) : nothing}
      </div>
    `;
  }

  private renderPendingAction(): TemplateResult | typeof nothing {
    if (!this.pendingAction || this.sessionEnded || this.sessionExpired || this.isVoiceCallActive) {
      return nothing;
    }
    return html`
      <section
        class="pending-card"
        data-testid="pending-action-card"
        aria-labelledby="pending-action-heading"
      >
        <p class="pending-eyebrow">Ready to confirm</p>
        <h3
          id="pending-action-heading"
          class="pending-heading"
          data-testid="pending-heading"
          tabindex="-1"
        >
          ${PENDING_HEADINGS[this.pendingAction.action_type]}
        </h3>
        <p class="pending-readback" data-testid="pending-readback">${this.pendingAction.readback}</p>
        ${this.pendingAction.advisory_note
          ? html`<p class="pending-advisory" data-testid="pending-advisory">
              ${ICONS.clock()}<span>${this.pendingAction.advisory_note}</span>
            </p>`
          : nothing}
        <div class="pending-actions">
          <button
            type="button"
            class="primary-btn"
            data-testid="confirm-action-btn"
            ?disabled=${this.isStreaming}
            @click=${() => {
              void this.handleActionButton("confirm");
            }}
          >
            Confirm
          </button>
          <button
            type="button"
            class="secondary-btn"
            data-testid="decline-action-btn"
            ?disabled=${this.isStreaming}
            @click=${() => {
              void this.handleActionButton("decline");
            }}
          >
            Change
          </button>
        </div>
      </section>
    `;
  }

  private renderEndDialog(): TemplateResult | typeof nothing {
    if (!this.showEndDialog) {
      return nothing;
    }
    return html`
      <div
        class="dialog-backdrop"
        @keydown=${(e: KeyboardEvent) => {
          this.handleDialogKeydown(e);
        }}
      >
        <div
          class="dialog-panel"
          role="dialog"
          aria-modal="true"
          aria-labelledby="end-chat-dialog-title"
          aria-describedby="end-chat-dialog-desc"
          data-testid="end-chat-dialog"
        >
          <h3 id="end-chat-dialog-title" class="dialog-title">End this chat?</h3>
          <p id="end-chat-dialog-desc" class="dialog-body">
            Before ending your chat, please make sure you have saved or copied your confirmation code.
            Riverbend does not send email or text copies, and ending chat clears this conversation
            immediately.
          </p>
          <div class="dialog-actions">
            <button
              type="button"
              class="secondary-btn"
              data-testid="cancel-end-chat-btn"
              @click=${() => {
                this.closeEndDialog();
              }}
            >
              Keep chatting
            </button>
            <button
              type="button"
              class="danger-btn"
              data-testid="confirm-end-chat-btn"
              @click=${() => {
                void this.confirmEndChat();
              }}
            >
              End chat now
            </button>
          </div>
        </div>
      </div>
    `;
  }

  private renderAccessCodeScreen(): TemplateResult {
    const describedBy = this.accessCodeError
      ? "riverbend-access-code-hint riverbend-access-code-error"
      : "riverbend-access-code-hint";
    return html`
      <div class="state-card access-code-card" data-testid="access-code-screen">
        <h3>Enter Access Code</h3>
        <p id="riverbend-access-code-hint">
          Enter the access code provided by Riverbend General Hospital to start scheduling.
        </p>
        <form
          class="access-code-form"
          novalidate
          @submit=${(e: Event) => {
            void this.handleAccessCodeSubmit(e);
          }}
        >
          <label class="access-code-label" for="riverbend-access-code-input">Access code</label>
          <input
            id="riverbend-access-code-input"
            class="access-code-input"
            type="text"
            name="access_code"
            autocomplete="off"
            autocapitalize="characters"
            spellcheck="false"
            maxlength="64"
            aria-invalid=${this.accessCodeError ? "true" : "false"}
            aria-describedby=${describedBy}
            data-testid="access-code-input"
          />
          ${this.accessCodeError
            ? html`
                <p
                  id="riverbend-access-code-error"
                  class="access-code-error"
                  role="alert"
                  data-testid="access-code-error"
                >
                  ${this.accessCodeError}
                </p>
              `
            : nothing}
          <button
            type="submit"
            class="primary-btn"
            data-testid="access-code-submit"
            ?disabled=${this.isSubmittingAccessCode}
          >
            ${this.isSubmittingAccessCode ? "Checking…" : "Continue to chat"}
          </button>
        </form>
      </div>
    `;
  }

  private get canEndChat(): boolean {
    return (
      !this.sessionEnded && !this.sessionExpired && !this.isInitializing && !this.accessCodeRequired
    );
  }

  private get slotsDisabled(): boolean {
    return (
      this.isStreaming ||
      this.sessionEnded ||
      this.sessionExpired ||
      this.isVoiceCallActive
    );
  }

  private get composerDisabled(): boolean {
    return (
      this.isInitializing ||
      this.isStreaming ||
      this.sessionEnded ||
      this.sessionExpired ||
      this.accessCodeRequired ||
      this.isVoiceCallActive
    );
  }

  private renderVoiceCallButton(): TemplateResult | typeof nothing {
    if (!this.canEndChat || !this.canShowVoiceButton) {
      return nothing;
    }
    return html`
      <button
        type="button"
        class="voice-start-btn"
        data-testid="start-voice-btn"
        aria-label="Start voice call"
        title="Start voice call"
        ?disabled=${this.composerDisabled || this.pendingAction !== null}
        @click=${() => {
          this.startVoiceCall();
        }}
      >
        ${ICONS.phone()}
      </button>
    `;
  }

  private renderHeader(): TemplateResult {
    const canEndChat = this.canEndChat;
    return html`
      <header class="widget-header">
        <div class="header-brand">
          <span class="brand-tile" aria-hidden="true"
            >${(this.widgetTitle.trim().charAt(0) || "R").toUpperCase()}</span
          >
          <div class="header-title-group">
            <h2 class="widget-heading">${this.widgetTitle}</h2>
            <p class="widget-subtext">
              ${canEndChat ? html`<span class="status-dot" aria-hidden="true"></span>` : nothing}
              ${canEndChat ? "Private chat · Mountain Time" : "All times in Mountain Time"}
            </p>
          </div>
        </div>
        <div class="header-actions">
          ${this.renderVoiceCallButton()}
          ${canEndChat
            ? html`
                <button
                  type="button"
                  class="end-chat-btn"
                  data-testid="end-chat-btn"
                  @click=${() => {
                    this.openEndDialog();
                  }}
                >
                  End chat
                </button>
              `
            : nothing}
        </div>
      </header>
    `;
  }

  private renderBanners(): TemplateResult {
    return html`
      ${this.degradedBanner
        ? html`
            <div
              class="degraded-banner"
              role="status"
              aria-live="polite"
              data-testid="degraded-banner"
            >
              ${this.degradedBanner}
            </div>
          `
        : nothing}
      ${this.errorMessage
        ? html`
            <div class="error-banner" role="alert" data-testid="error-banner">
              <span>${this.errorMessage}</span>
              <button
                type="button"
                class="secondary-btn"
                aria-label="Dismiss error message"
                @click=${() => {
                  this.errorMessage = null;
                }}
              >
                Dismiss
              </button>
            </div>
          `
        : nothing}
    `;
  }

  private renderSessionClosed(): TemplateResult {
    return html`
      <div class="state-card" data-testid="session-closed-card">
        <h3>${this.sessionExpired ? "Session Timed Out" : "Chat Ended"}</h3>
        <p>
          ${this.sessionExpired
            ? "Your scheduling session timed out after 15 minutes of inactivity to protect your privacy."
            : "Your chat session has ended and your conversation has been cleared from this browser."}
        </p>
        <button
          type="button"
          class="primary-btn"
          data-testid="start-new-chat-btn"
          @click=${() => {
            void this.startNewChat();
          }}
        >
          Start new chat
        </button>
      </div>
    `;
  }

  private renderWelcome(): TemplateResult {
    return html`
      <div class="welcome-card" data-testid="welcome-card">
        <p class="welcome-greeting">
          Hi there.
          <span class="welcome-greeting-sub">How can we help today?</span>
        </p>
        <div
          class="quick-start"
          role="group"
          aria-label="Quick start options"
          data-testid="quick-start"
        >
          ${QUICK_START_TILES.map(
            (tile) => html`
              <button
                type="button"
                class="quick-tile"
                data-testid="quick-start-tile"
                ?disabled=${this.composerDisabled}
                @click=${() => {
                  this.handleQuickMessage(tile.message);
                }}
              >
                <span class="tile-icon">${tile.renderIcon()}</span>
                <span class="tile-label">${tile.label}</span>
                <span class="tile-chevron">${ICONS.chevronRight()}</span>
              </button>
            `
          )}
        </div>
        <p class="welcome-safety">
          ${ICONS.alertCircle()}
          <span
            >For a medical emergency, call <strong>911</strong> immediately. I can book, confirm,
            reschedule, or cancel appointments, and answer insurance and clinic questions.</span
          >
        </p>
      </div>
    `;
  }

  private renderTypingIndicator(): TemplateResult | typeof nothing {
    if (!this.isStreaming) {
      return nothing;
    }
    return html`
      <div class="typing-indicator" role="status" aria-live="polite" data-testid="typing-indicator">
        <span class="typing-dot" aria-hidden="true"></span>
        <span class="typing-dot" aria-hidden="true"></span>
        <span class="typing-dot" aria-hidden="true"></span>
        <span class="sr-only">Scheduling assistant is responding&hellip;</span>
      </div>
    `;
  }

  private renderComposer(): TemplateResult {
    const composerDisabled = this.composerDisabled;
    return html`
      <form
        class="composer"
        @submit=${(e: Event) => {
          this.handleSubmit(e);
        }}
      >
        <label class="composer-label" for="riverbend-chat-input">
          <span class="sr-only">Message Riverbend Scheduling Assistant</span>
          <textarea
            id="riverbend-chat-input"
            class="composer-input"
            data-testid="chat-input"
            rows="1"
            maxlength="2000"
            placeholder=${this.pendingAction
              ? "Reply, or press Confirm above"
              : "Ask about an appointment"}
            .value=${this.draftText}
            ?disabled=${composerDisabled}
            @input=${(e: Event) => {
              this.handleInput(e);
            }}
            @keydown=${(e: KeyboardEvent) => {
              this.handleInputKeydown(e);
            }}
          ></textarea>
        </label>
        <button
          type="submit"
          class="send-btn"
          data-testid="send-btn"
          aria-label="Send message"
          ?disabled=${composerDisabled || this.draftText.trim().length === 0}
        >
          ${ICONS.arrowUp()}
        </button>
      </form>
    `;
  }

  private renderChat(): TemplateResult {
    const inVoiceCall = this.isVoiceCallActive;
    return html`
      <div
        class="chat-log"
        role=${inVoiceCall ? "region" : "log"}
        aria-live=${inVoiceCall ? "off" : "polite"}
        aria-relevant=${inVoiceCall ? nothing : "additions text"}
        aria-busy=${inVoiceCall ? nothing : this.isStreaming ? "true" : "false"}
        aria-label="Chat conversation"
        data-testid="chat-log"
        tabindex="0"
      >
        ${this.messages.length === 0 && !this.isInitializing ? this.renderWelcome() : nothing}
        ${this.messages.map((msg) => this.renderMessage(msg))}
      </div>
      ${inVoiceCall
        ? html`
            <riverbend-voice-call-view
              .status=${this.voiceSnapshot.status}
              .callState=${this.voiceSnapshot.callState}
              .muted=${this.voiceSnapshot.muted}
              .proposal=${this.voiceSnapshot.proposal}
              @voice-toggle-mute=${() => {
                this.voiceController.toggleMute();
              }}
              @voice-end-call=${() => {
                this.voiceController.end();
              }}
            ></riverbend-voice-call-view>
          `
        : html`
            ${this.renderTypingIndicator()} ${this.renderPendingAction()} ${this.renderComposer()}
          `}
    `;
  }

  override render(): TemplateResult {
    let body: TemplateResult;
    if (this.sessionEnded || this.sessionExpired) {
      body = this.renderSessionClosed();
    } else if (this.accessCodeRequired) {
      body = this.renderAccessCodeScreen();
    } else {
      body = this.renderChat();
    }
    return html`
      <section class="widget-shell" aria-label=${this.widgetTitle}>
        <div
          class="sr-only"
          role="status"
          aria-live="polite"
          aria-atomic="true"
          data-testid="sr-announcements"
        >
          ${this.srAnnouncement}
        </div>
        ${this.renderHeader()} ${this.renderBanners()} ${body} ${this.renderEndDialog()}
      </section>
    `;
  }
}

declare global {
  interface HTMLElementTagNameMap {
    "riverbend-chat-widget": RiverbendChatWidget;
  }
}
