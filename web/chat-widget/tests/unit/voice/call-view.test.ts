import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { RiverbendChatWidget } from "../../../src/riverbend-chat-widget.js";
import "../../../src/index.js";
import {
  voiceErrorText,
  voiceStatusLabel,
  type VoiceCallClientLike,
} from "../../../src/voice/voice-call-view.js";
import type { VoiceCallStatus, VoiceStatusDetail } from "../../../src/voice/call-client.js";
import type {
  VoiceCallState,
  VoiceErrorPayload,
  VoiceOutcomePayload,
} from "../../../src/voice/protocol.js";
import type { PendingActionSummary } from "../../../src/types.js";

class FakeVoiceCallClient extends EventTarget implements VoiceCallClientLike {
  private _status: VoiceCallStatus = "idle";
  private _muted = false;

  startCount = 0;
  endCount = 0;
  muteCalls: boolean[] = [];

  get status(): VoiceCallStatus {
    return this._status;
  }

  get muted(): boolean {
    return this._muted;
  }

  start(): Promise<void> {
    this.startCount += 1;
    this.emitStatus({ status: "connecting" });
    return Promise.resolve();
  }

  end(): void {
    this.endCount += 1;
    if (this._status === "connecting" || this._status === "live") {
      this.emitStatus({ status: "ending", reason: "caller_ended" });
    }
  }

  setMuted(muted: boolean): void {
    this._muted = muted;
    this.muteCalls.push(muted);
  }

  emitStatus(detail: VoiceStatusDetail): void {
    this._status = detail.status;
    this.dispatchEvent(new CustomEvent("status", { detail }));
  }

  emitState(state: VoiceCallState): void {
    this.dispatchEvent(new CustomEvent("state", { detail: { state } }));
  }

  emitCallerCaption(text: string, final: boolean): void {
    this.dispatchEvent(new CustomEvent("caller-caption", { detail: { text, final } }));
  }

  emitAgentCaption(replyId: number, text: string, final: boolean): void {
    this.dispatchEvent(
      new CustomEvent("agent-caption", { detail: { reply_id: replyId, text, final } })
    );
  }

  emitProposal(summary: PendingActionSummary): void {
    this.dispatchEvent(new CustomEvent("proposal", { detail: { summary } }));
  }

  emitOutcome(outcome: VoiceOutcomePayload): void {
    this.dispatchEvent(new CustomEvent("outcome", { detail: { outcome } }));
  }

  emitError(error: VoiceErrorPayload): void {
    this.dispatchEvent(new CustomEvent("error", { detail: error }));
  }
}

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function sseResponse(frames: { event: string; data: unknown }[]): Response {
  const body = frames
    .map((f) => `event: ${f.event}\ndata: ${JSON.stringify(f.data)}\n\n`)
    .join("");
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(body));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

async function flush(el: RiverbendChatWidget): Promise<void> {
  await new Promise((r) => setTimeout(r, 0));
  await el.updateComplete;
  const callView = el.shadowRoot?.querySelector("riverbend-voice-call-view") as
    | { updateComplete?: Promise<boolean> }
    | null
    | undefined;
  if (callView?.updateComplete) {
    await callView.updateComplete;
  }
  await new Promise((r) => setTimeout(r, 0));
  await el.updateComplete;
}

describe("voice call view helpers & widget integration (V5.2)", () => {
  let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>;
  let widget: RiverbendChatWidget | null = null;
  let fakeClient: FakeVoiceCallClient;

  beforeEach(() => {
    fetchMock = vi.fn<typeof fetch>();
    vi.stubGlobal("fetch", fetchMock);
    fakeClient = new FakeVoiceCallClient();
  });

  afterEach(() => {
    widget?.remove();
    widget = null;
    document.body.innerHTML = "";
    vi.unstubAllGlobals();
  });

  async function mountWidgetWithVoice(options?: {
    voiceEnabled?: boolean;
    configFails?: boolean;
    supported?: boolean;
  }): Promise<RiverbendChatWidget> {
    const voiceEnabled = options?.voiceEnabled ?? true;
    const configFails = options?.configFails ?? false;
    const supported = options?.supported ?? true;

    fetchMock.mockImplementation((input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.endsWith("/v1/voice/config")) {
        if (configFails) {
          return Promise.reject(new TypeError("Network error"));
        }
        return Promise.resolve(jsonResponse({ enabled: voiceEnabled }));
      }
      if (url.endsWith("/v1/chat/sessions/current/history")) {
        return Promise.resolve(jsonResponse({ code: "session_expired" }, 401));
      }
      if (url.endsWith("/v1/chat/sessions")) {
        return Promise.resolve(
          jsonResponse({ session_active: true, idle_timeout_seconds: 900 }, 201)
        );
      }
      if (url.endsWith("/v1/chat/sessions/current:end")) {
        return Promise.resolve(jsonResponse({ session_active: false }, 200));
      }
      return Promise.resolve(jsonResponse({ detail: "Not mocked" }, 500));
    });

    const el = document.createElement("riverbend-chat-widget");
    el.checkVoiceSupported = () => supported;
    el.createVoiceClient = () => fakeClient;
    widget = el;
    document.body.appendChild(el);
    await flush(el);
    return el;
  }

  it("maps every call status/state to the exact §2 status words", () => {
    expect(voiceStatusLabel("connecting", "listening")).toBe("Connecting");
    expect(voiceStatusLabel("live", "listening")).toBe("Listening");
    expect(voiceStatusLabel("live", "thinking")).toBe("Thinking");
    expect(voiceStatusLabel("live", "working")).toBe("Checking");
    expect(voiceStatusLabel("live", "speaking")).toBe("Speaking");
    expect(voiceStatusLabel("ending", "speaking")).toBe("Ending");
  });

  it("maps every §4 error code to exact wording, ignores server message, and appends spoken-yes warning on drop", () => {
    const expected: Record<string, string> = {
      mic_blocked:
        "Your browser is blocking the microphone. Allow it in the browser's site settings, or type instead.",
      mic_missing: "No microphone was found. You can type instead.",
      mic_in_use:
        "The microphone isn't working. Close other apps that use it, or type instead.",
      mic_failed:
        "The microphone isn't working. Close other apps that use it, or type instead.",
      unsupported: "Voice isn't supported in this browser. Please type instead.",
      voice_limit_reached: "Today's voice limit has been reached. Please type instead.",
      voice_busy: "All voice lines are busy. Please type instead, or try again in a few minutes.",
      rate_limited: "Too many attempts. Please wait a minute.",
      turn_in_progress: "Please wait for the current reply to finish, then try again.",
      voice_unavailable: "The call was interrupted. You can call again or type.",
      invalid_message: "The call was interrupted. You can call again or type.",
      connection_lost: "The call was interrupted. You can call again or type.",
      some_unknown_code: "The call was interrupted. You can call again or type.",
    };

    for (const [code, text] of Object.entries(expected)) {
      expect(voiceErrorText(code)).toBe(text);
    }
    expect(voiceErrorText("session_expired")).toBeNull();

    const dropAfterYes = voiceErrorText("connection_lost", { afterSpokenYes: true });
    expect(dropAfterYes).toBe(
      "The call was interrupted. You can call again or type. If you had just confirmed a change, ask in the chat before booking again."
    );
    expect(voiceErrorText("voice_busy", { afterSpokenYes: true })).toBe(expected.voice_busy);
  });

  it("hides the microphone button when voice is disabled, unsupported, or config request fails (AC 7)", async () => {
    const disabled = await mountWidgetWithVoice({ voiceEnabled: false });
    expect(disabled.shadowRoot!.querySelector('[data-testid="start-voice-btn"]')).toBeNull();
    const composer = disabled.shadowRoot!.querySelector("form.composer")!;
    expect(composer.children.length).toBe(2);
    expect(disabled.shadowRoot!.querySelector('[data-testid="chat-log"]')?.getAttribute("role")).toBe(
      "log"
    );
    disabled.remove();

    const failed = await mountWidgetWithVoice({ configFails: true });
    expect(failed.shadowRoot!.querySelector('[data-testid="start-voice-btn"]')).toBeNull();
    expect(failed.shadowRoot!.querySelector('[data-testid="error-banner"]')).toBeNull();
    failed.remove();

    const unsupported = await mountWidgetWithVoice({ voiceEnabled: true, supported: false });
    expect(unsupported.shadowRoot!.querySelector('[data-testid="start-voice-btn"]')).toBeNull();
  });

  it("disables Start voice call while a typed proposal is open, and disables composer, quick tiles, and slot pills during a call (AC 4)", async () => {
    const w = await mountWidgetWithVoice({ voiceEnabled: true });
    const startBtn = w.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="start-voice-btn"]'
    )!;
    expect(startBtn).not.toBeNull();
    expect(startBtn.getAttribute("aria-label")).toBe("Start voice call");
    expect(startBtn.disabled).toBe(false);

    // Send a text turn returning slots + pending_action
    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(
        sseResponse([
          {
            event: "slots",
            data: {
              type_id: "follow-up",
              time_zone: "America/Denver",
              days: [],
              next_cursor: "cursor:v1:more",
              slots: [
                {
                  slot_id: "slot:v1:a",
                  type_id: "follow-up",
                  starts_at: "2026-12-01T10:00:00-07:00",
                  ends_at: "2026-12-01T10:30:00-07:00",
                  duration_minutes: 30,
                  display_label: "Tue Dec 1, 2026, 10:00 AM MST",
                },
              ],
            },
          },
          { event: "token", data: { text: "Here is a slot." } },
          {
            event: "pending_action",
            data: {
              pending_action_id: "pa-typed",
              action_type: "book",
              readback: "Book Follow-up Visit on Tue Dec 1, 10:00 AM MST.",
              expires_at: "2026-12-01T16:15:00Z",
            },
          },
          { event: "done", data: { degraded: false, pending_active: true } },
        ])
      )
    );

    const input = w.shadowRoot!.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')!;
    input.value = "Book";
    input.dispatchEvent(new Event("input"));
    await w.updateComplete;
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="send-btn"]')!.click();
    await flush(w);

    // Mic button MUST be disabled while typed proposal is waiting for Confirm
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.disabled
    ).toBe(true);

    // Clear typed proposal via side question
    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(
        sseResponse([
          { event: "token", data: { text: "Parking is free." } },
          { event: "done", data: { degraded: false, pending_active: false } },
        ])
      )
    );
    input.value = "Parking?";
    input.dispatchEvent(new Event("input"));
    await w.updateComplete;
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="send-btn"]')!.click();
    await flush(w);

    const slotBtnBefore = w.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="slot-card"]'
    )!;
    const moreBtnBefore = w.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="more-times-btn"]'
    )!;
    expect(slotBtnBefore.disabled).toBe(false);
    expect(moreBtnBefore.disabled).toBe(false);
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.disabled
    ).toBe(false);

    // Start a voice call
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.click();
    await flush(w);
    fakeClient.emitStatus({ status: "live", max_seconds: 600 });
    await flush(w);

    // Composer is replaced by call view; slot pills & more-times are disabled
    expect(w.shadowRoot!.querySelector('[data-testid="chat-input"]')).toBeNull();
    expect(w.shadowRoot!.querySelector('[data-testid="send-btn"]')).toBeNull();
    expect(w.shadowRoot!.querySelector("riverbend-voice-call-view")).not.toBeNull();
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="slot-card"]')!.disabled
    ).toBe(true);
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="more-times-btn"]')!.disabled
    ).toBe(true);

    // End the call -> composer, mic button, and slot pills are enabled again
    fakeClient.emitStatus({ status: "ended" });
    await flush(w);

    expect(w.shadowRoot!.querySelector("riverbend-voice-call-view")).toBeNull();
    expect(
      w.shadowRoot!.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')!.disabled
    ).toBe(false);
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.disabled
    ).toBe(false);
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="slot-card"]')!.disabled
    ).toBe(false);
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="more-times-btn"]')!.disabled
    ).toBe(false);
  });

  it("renders all 6 call states, Voice-marked captions, buttonless proposal card, outcome cards (including unknown), mute/end controls, focus moves, and non-live-region captions (AC 1, 4, 6)", async () => {
    const w = await mountWidgetWithVoice({ voiceEnabled: true });

    // Welcome quick-start tiles are enabled before call
    const tilesBefore = [
      ...w.shadowRoot!.querySelectorAll<HTMLButtonElement>('[data-testid="quick-start-tile"]'),
    ];
    expect(tilesBefore.every((b) => !b.disabled)).toBe(true);

    // Start call -> focus moves to End call
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.click();
    await flush(w);
    expect(fakeClient.startCount).toBe(1);

    const callView = w.shadowRoot!.querySelector("riverbend-voice-call-view")!;
    expect(callView).not.toBeNull();
    expect(callView.shadowRoot!.querySelector('[data-testid="voice-status"]')!.textContent.trim()).toBe(
      "Connecting"
    );
    const endBtn = callView.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="voice-end-btn"]'
    )!;
    expect(callView.shadowRoot!.activeElement).toBe(endBtn);

    // Quick-start tiles are disabled during call, and chat-log is NOT a live region
    const tilesDuring = [
      ...w.shadowRoot!.querySelectorAll<HTMLButtonElement>('[data-testid="quick-start-tile"]'),
    ];
    expect(tilesDuring.every((b) => b.disabled)).toBe(true);
    const chatLog = w.shadowRoot!.querySelector('[data-testid="chat-log"]')!;
    expect(chatLog.getAttribute("aria-live")).toBe("off");
    expect(chatLog.getAttribute("role")).not.toBe("log");

    // Live states
    fakeClient.emitStatus({ status: "live", max_seconds: 600 });
    await flush(w);
    expect(callView.shadowRoot!.querySelector('[data-testid="voice-status"]')!.textContent.trim()).toBe(
      "Listening"
    );

    fakeClient.emitState("speaking");
    await flush(w);
    expect(callView.shadowRoot!.querySelector('[data-testid="voice-status"]')!.textContent.trim()).toBe(
      "Speaking"
    );

    // Agent caption streaming + final replacement
    fakeClient.emitAgentCaption(1, "Hi, this is ", false);
    await flush(w);
    fakeClient.emitAgentCaption(1, "Riverbend.", false);
    await flush(w);
    expect(w.shadowRoot!.textContent).toContain("Hi, this is Riverbend.");
    fakeClient.emitAgentCaption(1, "Hi, this is Riverbend's scheduling assistant.", true);
    await flush(w);
    expect(w.shadowRoot!.textContent).toContain("Hi, this is Riverbend's scheduling assistant.");

    // Caller caption partial replacement -> final
    fakeClient.emitCallerCaption("I'd like", false);
    await flush(w);
    fakeClient.emitCallerCaption("I'd like to book a follow-up", true);
    await flush(w);
    const voiceBadges = w.shadowRoot!.querySelectorAll('[data-testid="voice-badge"]');
    expect(voiceBadges.length).toBeGreaterThanOrEqual(2);
    expect(voiceBadges[0]!.textContent.trim()).toBe("Voice");

    // Captions do NOT trigger sr-announcements
    expect(
      (w.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent ?? "").trim()
    ).toBe("");

    // Thinking & Checking states
    fakeClient.emitState("thinking");
    await flush(w);
    expect(callView.shadowRoot!.querySelector('[data-testid="voice-status"]')!.textContent.trim()).toBe(
      "Thinking"
    );
    fakeClient.emitState("working");
    await flush(w);
    expect(callView.shadowRoot!.querySelector('[data-testid="voice-status"]')!.textContent.trim()).toBe(
      "Checking"
    );

    // Voice proposal card: NO buttons, exact hint
    fakeClient.emitProposal({
      pending_action_id: "pa-voice-1",
      action_type: "book",
      readback: "Book Follow-up Visit on Tue Dec 1, 2026 at 10:00 AM.",
      expires_at: "2026-12-01T16:15:00Z",
    });
    await flush(w);
    const proposalCard = callView.shadowRoot!.querySelector('[data-testid="voice-proposal-card"]')!;
    expect(proposalCard).not.toBeNull();
    expect(proposalCard.querySelectorAll("button").length).toBe(0);
    expect(proposalCard.textContent).toContain("Say yes to confirm, or say what to change.");
    expect(proposalCard.textContent).toContain("Book Follow-up Visit");

    // Mute toggle
    const muteBtn = callView.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="voice-mute-btn"]'
    )!;
    expect(muteBtn.getAttribute("aria-pressed")).toBe("false");
    muteBtn.click();
    await flush(w);
    expect(fakeClient.muteCalls).toEqual([true]);
    expect(muteBtn.getAttribute("aria-pressed")).toBe("true");
    muteBtn.click();
    await flush(w);
    expect(fakeClient.muteCalls).toEqual([true, false]);

    // Axe audit during live call with captions and proposal card
    const axeDuring = await axe.run(w.shadowRoot as unknown as Element, {
      rules: { "color-contrast": { enabled: false } },
    });
    expect(axeDuring.violations).toEqual([]);
    const axeCallView = await axe.run(callView.shadowRoot as unknown as Element, {
      rules: { "color-contrast": { enabled: false } },
    });
    expect(axeCallView.violations).toEqual([]);

    // Unknown outcome: shown as "not yet confirmed", NEVER "failed"
    fakeClient.emitOutcome({
      status: "unknown",
      action_type: "book",
      message: "Your request was submitted, please check your status.",
    });
    await flush(w);
    const unknownCard = w.shadowRoot!.querySelector('[data-testid="outcome-card"]')!;
    expect(unknownCard).not.toBeNull();
    expect(unknownCard.textContent.toLowerCase()).toContain("not yet confirmed");
    expect(unknownCard.textContent.toLowerCase()).not.toContain("failed");

    // Succeeded outcome with confirmation code: uses existing renderOutcomeCard & announces
    fakeClient.emitOutcome({
      status: "succeeded",
      action_type: "book",
      confirmation_code: "7KQ4M2XD",
      message: "Booked: Follow-up Visit. Confirmation code 7KQ4M2XD.",
    });
    await flush(w);
    expect(w.shadowRoot!.querySelector('[data-testid="confirmation-code"]')?.textContent).toBe(
      "7KQ4M2XD"
    );
    expect(
      w.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent
    ).toContain("7KQ4M2XD");

    // End call -> Ending -> Ended
    endBtn.click();
    await flush(w);
    expect(fakeClient.endCount).toBe(1);
    expect(callView.shadowRoot!.querySelector('[data-testid="voice-status"]')!.textContent.trim()).toBe(
      "Ending"
    );

    fakeClient.emitStatus({ status: "ended" });
    await flush(w);

    // Captions and result card stay; call-ended notice shown; chat-log returns to role=log; focus returns to mic button
    expect(w.shadowRoot!.querySelector('[data-testid="confirmation-code"]')?.textContent).toBe(
      "7KQ4M2XD"
    );
    expect(
      w.shadowRoot!.querySelector('[data-testid="voice-call-ended-notice"]')?.textContent
    ).toContain("Call ended. The chat doesn't see what was said in the call.");
    expect(chatLog.getAttribute("role")).toBe("log");
    expect(chatLog.getAttribute("aria-live")).toBe("polite");
    expect(
      w.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent
    ).toContain("Call ended");
    const micAfter = w.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="start-voice-btn"]'
    )!;
    expect(w.shadowRoot!.activeElement).toBe(micAfter);

    const axeAfter = await axe.run(w.shadowRoot as unknown as Element, {
      rules: { "color-contrast": { enabled: false } },
    });
    expect(axeAfter.violations).toEqual([]);
  });

  it("handles mid-call mic error before status:ended, ignores server error.message, handles session_expired, and warns on drop after spoken yes (AC 5)", async () => {
    const w = await mountWidgetWithVoice({ voiceEnabled: true });

    // 1. Live mic error arrives while call is still live -> shows mapped message, call stays open until status: ended
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.click();
    await flush(w);
    fakeClient.emitStatus({ status: "live", max_seconds: 600 });
    await flush(w);

    fakeClient.emitError({ code: "mic_failed", message: "IGNORE THIS RAW MESSAGE" });
    await flush(w);
    expect(w.shadowRoot!.querySelector("riverbend-voice-call-view")).not.toBeNull();
    const errText = w.shadowRoot!.querySelector('[data-testid="error-banner"]')?.textContent ?? "";
    expect(errText).toContain(
      "The microphone isn't working. Close other apps that use it, or type instead."
    );
    expect(errText).not.toContain("IGNORE THIS RAW MESSAGE");

    fakeClient.emitStatus({ status: "ended" });
    await flush(w);
    expect(w.shadowRoot!.querySelector("riverbend-voice-call-view")).toBeNull();

    // 2. Dropped connection AFTER a spoken yes while proposal pending and no outcome -> appends confirmation warning
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.click();
    await flush(w);
    fakeClient.emitStatus({ status: "live", max_seconds: 600 });
    fakeClient.emitProposal({
      pending_action_id: "pa-drop",
      action_type: "book",
      readback: "Book Follow-up Visit",
      expires_at: "2026-12-01T16:15:00Z",
    });
    fakeClient.emitCallerCaption("Yes", true);
    await flush(w);

    fakeClient.emitError({ code: "connection_lost", message: "Raw 1006" });
    fakeClient.emitStatus({ status: "ended" });
    await flush(w);

    const dropText = w.shadowRoot!.querySelector('[data-testid="error-banner"]')?.textContent ?? "";
    expect(dropText).toContain("The call was interrupted. You can call again or type.");
    expect(dropText).toContain(
      "If you had just confirmed a change, ask in the chat before booking again."
    );

    // 3. session_expired opens the existing expired-session screen
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.click();
    await flush(w);
    fakeClient.emitError({ code: "session_expired", message: "Expired" });
    fakeClient.emitStatus({ status: "ended" });
    await flush(w);

    expect(w.shadowRoot!.querySelector('[data-testid="session-closed-card"]')?.textContent).toContain(
      "Session Timed Out"
    );
  });

  it("End chat during an active call ends the call first, waits for it to close, then ends the chat session (§2)", async () => {
    const w = await mountWidgetWithVoice({ voiceEnabled: true });

    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.click();
    await flush(w);
    fakeClient.emitStatus({ status: "live", max_seconds: 600 });
    await flush(w);

    // Click End chat -> confirm in dialog
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="end-chat-btn"]')!.click();
    await flush(w);
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="confirm-end-chat-btn"]')!.click();
    await flush(w);

    // Call end() was invoked, but POST /v1/chat/sessions/current:end MUST wait for status: ended!
    expect(fakeClient.endCount).toBe(1);
    const endSessionCallsBefore = fetchMock.mock.calls.filter(([input]) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      return url.endsWith("/v1/chat/sessions/current:end");
    });
    expect(endSessionCallsBefore.length).toBe(0);

    // Now the call finishes closing
    fakeClient.emitStatus({ status: "ended" });
    await flush(w);

    const endSessionCallsAfter = fetchMock.mock.calls.filter(([input]) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      return url.endsWith("/v1/chat/sessions/current:end");
    });
    expect(endSessionCallsAfter.length).toBe(1);
    expect(w.shadowRoot!.querySelector('[data-testid="session-closed-card"]')?.textContent).toContain(
      "Chat Ended"
    );
  });

  it('renders no outcome card for typed or Confirm-button unknown outcomes, but renders "Not yet confirmed" for a voice unknown outcome (AC 7)', async () => {
    const w = await mountWidgetWithVoice({ voiceEnabled: true });

    // 1. Typed turn returning status: "unknown" -> NO outcome card (matches the text chat)
    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(
        sseResponse([
          { event: "token", data: { text: "Please check your appointment status before booking again." } },
          {
            event: "done",
            data: {
              degraded: false,
              pending_active: false,
              outcome: {
                status: "unknown",
                action_type: "book",
                message: "Please check your appointment status before booking again.",
              },
            },
          },
        ])
      )
    );

    const input = w.shadowRoot!.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')!;
    input.value = "Yes";
    input.dispatchEvent(new Event("input"));
    await w.updateComplete;
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="send-btn"]')!.click();
    await flush(w);

    expect(w.shadowRoot!.querySelectorAll('[data-testid="outcome-card"]').length).toBe(0);

    // 2. Confirm button returning status: "unknown" -> NO outcome card (matches the text chat)
    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(
        sseResponse([
          { event: "token", data: { text: "Ready to confirm." } },
          {
            event: "pending_action",
            data: {
              pending_action_id: "pa-confirm-unknown",
              action_type: "book",
              readback: "Book Follow-up Visit.",
              expires_at: "2026-12-01T16:15:00Z",
            },
          },
          { event: "done", data: { degraded: false, pending_active: true } },
        ])
      )
    );

    input.value = "Book";
    input.dispatchEvent(new Event("input"));
    await w.updateComplete;
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="send-btn"]')!.click();
    await flush(w);

    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(
        sseResponse([
          { event: "token", data: { text: "Your booking status could not be confirmed yet." } },
          {
            event: "done",
            data: {
              degraded: false,
              pending_active: false,
              outcome: {
                status: "unknown",
                action_type: "book",
                message: "Your booking status could not be confirmed yet.",
              },
            },
          },
        ])
      )
    );

    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="confirm-action-btn"]')!.click();
    await flush(w);

    expect(w.shadowRoot!.querySelectorAll('[data-testid="outcome-card"]').length).toBe(0);

    // 3. Voice unknown outcome -> renders "Not yet confirmed" card
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.click();
    await flush(w);
    fakeClient.emitStatus({ status: "live", max_seconds: 600 });
    await flush(w);

    fakeClient.emitOutcome({
      status: "unknown",
      action_type: "book",
      message: "Your request was submitted, please check your status.",
    });
    await flush(w);

    const cards = w.shadowRoot!.querySelectorAll('[data-testid="outcome-card"]');
    expect(cards.length).toBe(1);
    expect(cards[0]!.textContent).toContain("Not yet confirmed");
    expect(cards[0]!.textContent.toLowerCase()).not.toContain("failed");
  });

  it("disables slot pills during a voice call and re-enables them after the call ends", async () => {
    const w = await mountWidgetWithVoice({ voiceEnabled: true });

    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(
        sseResponse([
          {
            event: "slots",
            data: {
              type_id: "follow-up",
              time_zone: "America/Denver",
              days: [],
              next_cursor: "cursor:v1:more",
              slots: [
                {
                  slot_id: "slot:v1:pill-1",
                  type_id: "follow-up",
                  starts_at: "2026-12-01T10:00:00-07:00",
                  ends_at: "2026-12-01T10:30:00-07:00",
                  duration_minutes: 30,
                  display_label: "Tue Dec 1, 2026, 10:00 AM MST",
                },
              ],
            },
          },
          { event: "token", data: { text: "Here are open times." } },
          { event: "done", data: { degraded: false, pending_active: false } },
        ])
      )
    );

    const input = w.shadowRoot!.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')!;
    input.value = "Show times";
    input.dispatchEvent(new Event("input"));
    await w.updateComplete;
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="send-btn"]')!.click();
    await flush(w);

    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="slot-card"]')!.disabled
    ).toBe(false);
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="more-times-btn"]')!.disabled
    ).toBe(false);

    // During voice call -> disabled
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!.click();
    await flush(w);
    fakeClient.emitStatus({ status: "live", max_seconds: 600 });
    await flush(w);

    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="slot-card"]')!.disabled
    ).toBe(true);
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="more-times-btn"]')!.disabled
    ).toBe(true);

    // After voice call ends -> enabled again
    fakeClient.emitStatus({ status: "ended" });
    await flush(w);

    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="slot-card"]')!.disabled
    ).toBe(false);
    expect(
      w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="more-times-btn"]')!.disabled
    ).toBe(false);
  });

  it("places Start voice call in the widget header with a phone icon and keeps the composer unchanged (2026-12-14)", async () => {
    const w = await mountWidgetWithVoice({ voiceEnabled: true });

    const headerActions = w.shadowRoot!.querySelector("header.widget-header .header-actions")!;
    expect(headerActions).not.toBeNull();
    const headerChildren = Array.from(headerActions.children).map(
      (el) => `${el.tagName.toLowerCase()}.${el.className}`
    );
    expect(headerChildren).toEqual(["button.voice-start-btn", "button.end-chat-btn"]);

    const startBtn = headerActions.querySelector<HTMLButtonElement>(
      '[data-testid="start-voice-btn"]'
    )!;
    expect(startBtn).not.toBeNull();
    expect(startBtn.getAttribute("aria-label")).toBe("Start voice call");
    expect(startBtn.getAttribute("title")).toBe("Start voice call");

    const svgEl = startBtn.querySelector("svg")!;
    expect(svgEl).not.toBeNull();
    expect(svgEl.getAttribute("data-icon")).toBe("phone");
    expect(svgEl.getAttribute("aria-hidden")).toBe("true");
    expect(svgEl.getAttribute("focusable")).toBe("false");
    expect(svgEl.querySelectorAll("path").length).toBeGreaterThanOrEqual(1);
    expect(svgEl.querySelector("rect")).toBeNull();

    // Composer stays identical to the text chat even when voice is enabled
    const composer = w.shadowRoot!.querySelector("form.composer")!;
    const composerChildren = Array.from(composer.children).map(
      (el) => `${el.tagName.toLowerCase()}.${el.className}`
    );
    expect(composerChildren).toEqual(["label.composer-label", "button.send-btn"]);
    expect(composer.querySelector('[data-testid="start-voice-btn"]')).toBeNull();

    const axeResults = await axe.run(w.shadowRoot as unknown as Element, {
      rules: { "color-contrast": { enabled: false } },
    });
    expect(axeResults.violations).toEqual([]);
  });

  it("keeps header actions identical to the text chat when voice is off and hides Start voice call on access-code, ended, and expired screens", async () => {
    // 1. Voice disabled -> header-actions has only End chat
    const disabled = await mountWidgetWithVoice({ voiceEnabled: false });
    const disabledActions = disabled.shadowRoot!.querySelector(".header-actions")!;
    expect(
      Array.from(disabledActions.children).map((el) => el.getAttribute("data-testid"))
    ).toEqual(["end-chat-btn"]);
    disabled.remove();

    // 2. Access-code screen -> no header call button until unlocked, even with voice enabled
    fetchMock.mockImplementation((input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (url.endsWith("/v1/voice/config")) {
        return Promise.resolve(jsonResponse({ enabled: true }));
      }
      if (url.endsWith("/v1/chat/sessions/current/history")) {
        return Promise.resolve(jsonResponse({ code: "session_expired" }, 401));
      }
      if (url.endsWith("/v1/chat/sessions")) {
        if (!init?.body) {
          return Promise.resolve(
            jsonResponse({ code: "access_code_required", detail: "Access code required." }, 403)
          );
        }
        return Promise.resolve(
          jsonResponse({ session_active: true, idle_timeout_seconds: 900 }, 201)
        );
      }
      if (url.endsWith("/v1/chat/sessions/current:end")) {
        return Promise.resolve(jsonResponse({ session_active: false }, 200));
      }
      return Promise.resolve(jsonResponse({ detail: "Not mocked" }, 500));
    });

    const gated = document.createElement("riverbend-chat-widget");
    gated.checkVoiceSupported = () => true;
    gated.createVoiceClient = () => fakeClient;
    widget = gated;
    document.body.appendChild(gated);
    await flush(gated);

    expect(gated.shadowRoot!.querySelector('[data-testid="access-code-screen"]')).not.toBeNull();
    expect(gated.shadowRoot!.querySelector('[data-testid="start-voice-btn"]')).toBeNull();

    // Unlock access code -> header phone call button appears and is enabled
    const codeInput = gated.shadowRoot!.querySelector<HTMLInputElement>(
      '[data-testid="access-code-input"]'
    )!;
    codeInput.value = "TEST-CODE-0000";
    gated.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="access-code-submit"]')!.click();
    await flush(gated);

    const headerBtn = gated.shadowRoot!.querySelector<HTMLButtonElement>(
      'header.widget-header .header-actions [data-testid="start-voice-btn"]'
    )!;
    expect(headerBtn).not.toBeNull();
    expect(headerBtn.disabled).toBe(false);

    // 3. Session ended -> header call button hidden
    gated.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="end-chat-btn"]')!.click();
    await flush(gated);
    gated.shadowRoot!
      .querySelector<HTMLButtonElement>('[data-testid="confirm-end-chat-btn"]')!
      .click();
    await flush(gated);
    expect(gated.shadowRoot!.querySelector('[data-testid="start-voice-btn"]')).toBeNull();
    gated.remove();

    // 4. Session expired -> header call button hidden
    const expiring = await mountWidgetWithVoice({ voiceEnabled: true });
    expect(
      expiring.shadowRoot!.querySelector(
        'header.widget-header .header-actions [data-testid="start-voice-btn"]'
      )
    ).not.toBeNull();
    expiring.shadowRoot!
      .querySelector<HTMLButtonElement>('[data-testid="start-voice-btn"]')!
      .click();
    await flush(expiring);
    fakeClient.emitError({ code: "session_expired", message: "Expired" });
    fakeClient.emitStatus({ status: "ended" });
    await flush(expiring);
    expect(expiring.shadowRoot!.querySelector('[data-testid="session-closed-card"]')).not.toBeNull();
    expect(expiring.shadowRoot!.querySelector('[data-testid="start-voice-btn"]')).toBeNull();
  });

  it("disables the header Start voice call button while streaming and during an active call, then re-enables and restores focus after", async () => {
    const w = await mountWidgetWithVoice({ voiceEnabled: true });
    const headerStartBtn = (): HTMLButtonElement =>
      w.shadowRoot!.querySelector<HTMLButtonElement>(
        'header.widget-header .header-actions [data-testid="start-voice-btn"]'
      )!;

    // 1. Hold text SSE stream open -> header call button is disabled and ignores clicks
    let finishStream!: () => void;
    const heldStream = new ReadableStream<Uint8Array>({
      start(controller) {
        const enc = new TextEncoder();
        controller.enqueue(enc.encode('event: token\ndata: {"text":"Working..."}\n\n'));
        finishStream = () => {
          controller.enqueue(enc.encode('event: done\ndata: {"degraded":false}\n\n'));
          controller.close();
        };
      },
    });
    fetchMock.mockImplementationOnce(() =>
      Promise.resolve(
        new Response(heldStream, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        })
      )
    );

    const input = w.shadowRoot!.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')!;
    input.value = "Check availability";
    input.dispatchEvent(new Event("input"));
    await w.updateComplete;
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="send-btn"]')!.click();
    await flush(w);

    expect(headerStartBtn().disabled).toBe(true);
    headerStartBtn().click();
    await flush(w);
    expect(fakeClient.startCount).toBe(0);

    finishStream();
    await flush(w);
    expect(headerStartBtn().disabled).toBe(false);

    // 2. Active voice call -> header call button stays in header, disabled across connecting/live/ending
    headerStartBtn().click();
    await flush(w);
    expect(fakeClient.startCount).toBe(1);
    expect(headerStartBtn()).not.toBeNull();
    expect(headerStartBtn().disabled).toBe(true);

    fakeClient.emitStatus({ status: "live", max_seconds: 600 });
    await flush(w);
    expect(headerStartBtn().disabled).toBe(true);
    headerStartBtn().click();
    await flush(w);
    expect(fakeClient.startCount).toBe(1);

    fakeClient.emitStatus({ status: "ending", reason: "caller_ended" });
    await flush(w);
    expect(headerStartBtn().disabled).toBe(true);

    // 3. Call ended -> header call button re-enabled and receives focus
    fakeClient.emitStatus({ status: "ended" });
    await flush(w);
    expect(headerStartBtn().disabled).toBe(false);
    expect(w.shadowRoot!.activeElement).toBe(headerStartBtn());
  });
});
