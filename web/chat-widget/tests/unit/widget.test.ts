import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RiverbendChatWidget } from "../../src/riverbend-chat-widget.js";
import "../../src/index.js";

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

function jsonResponse(
  data: unknown,
  status = 200,
  extraHeaders: Record<string, string> = {}
): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...extraHeaders },
  });
}

function requestBodyJson(call: Parameters<typeof fetch>): Record<string, unknown> {
  const body = call[1]?.body;
  if (typeof body !== "string") {
    throw new Error("Expected JSON string request body");
  }
  return JSON.parse(body) as Record<string, unknown>;
}

async function flush(widget: RiverbendChatWidget): Promise<void> {
  await new Promise((r) => setTimeout(r, 0));
  await widget.updateComplete;
  await new Promise((r) => setTimeout(r, 0));
  await widget.updateComplete;
}

async function typeAndSend(
  widget: RiverbendChatWidget,
  text: string,
  viaEnter = false
): Promise<void> {
  const input = widget.shadowRoot!.querySelector<HTMLTextAreaElement>(
    '[data-testid="chat-input"]'
  )!;
  input.value = text;
  input.dispatchEvent(new Event("input"));
  await widget.updateComplete;
  if (viaEnter) {
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  } else {
    widget.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="send-btn"]')!.click();
  }
  await flush(widget);
}

describe("RiverbendChatWidget", () => {
  let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>;
  let widget: RiverbendChatWidget | null = null;

  beforeEach(() => {
    fetchMock = vi.fn<typeof fetch>();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    widget?.remove();
    widget = null;
    document.body.innerHTML = "";
    vi.unstubAllGlobals();
  });

  async function mountFreshWidget(): Promise<RiverbendChatWidget> {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ code: "session_expired", detail: "No session" }, 401)
      )
      .mockResolvedValueOnce(
        jsonResponse({ session_active: true, idle_timeout_seconds: 900 }, 201)
      );

    widget = document.createElement("riverbend-chat-widget");
    document.body.appendChild(widget);
    await flush(widget);
    return widget;
  }

  it("renders inside Shadow DOM with :host all:initial CSS isolation", async () => {
    const w = await mountFreshWidget();
    expect(w.shadowRoot).not.toBeNull();
    const cssText = RiverbendChatWidget.styles.toString();
    expect(cssText).toContain("all: initial");
    expect(w.shadowRoot!.querySelector('[role="log"]')).not.toBeNull();
  });

  it("restores active masked history and pending action on reload without creating a new session", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        messages: [
          {
            role: "user",
            text: "My DOB is [DOB redacted]",
            timestamp: "2026-12-01T16:00:00Z",
          },
          {
            role: "assistant",
            text: "Booked code ****M2XD",
            timestamp: "2026-12-01T16:00:05Z",
          },
        ],
        pending_action: {
          pending_action_id: "pa-restore",
          action_type: "cancel",
          readback: "Cancel Follow-up Visit on Tue Dec 1, 10:00 AM MST",
          expires_at: "2026-12-01T16:15:00Z",
          advisory_note:
            "Please cancel or reschedule at least 24 hours before your appointment.",
        },
      })
    );

    widget = document.createElement("riverbend-chat-widget");
    document.body.appendChild(widget);
    await flush(widget);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const text = widget.shadowRoot!.textContent;
    expect(text).toContain("****M2XD");
    expect(text).toContain("Cancel Follow-up Visit");
    expect(text).toContain("24 hours before your appointment");
    expect(
      widget.shadowRoot!.querySelector('[data-testid="confirm-action-btn"]')
    ).not.toBeNull();
  });

  it("renders slot cards ONLY from slots SSE events, never scraped from prose, and hides raw slot_id", async () => {
    const w = await mountFreshWidget();

    // Turn 1: prose mentioning times but NO slots SSE event -> zero slot cards
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Office hours are 8:00 AM to 5:00 PM." } },
        { event: "done", data: { degraded: false } },
      ])
    );

    await typeAndSend(w, "What are your hours?");

    expect(w.shadowRoot!.querySelectorAll('[data-testid="slot-card"]').length).toBe(0);

    // Turn 2: real slots SSE event -> renders selectable slot cards
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        {
          event: "slots",
          data: {
            type_id: "follow-up",
            time_zone: "America/Denver",
            days: [],
            slots: [
              {
                slot_id: "slot:v1:signed-opaque-token-1",
                type_id: "follow-up",
                starts_at: "2026-12-01T10:00:00-07:00",
                ends_at: "2026-12-01T10:30:00-07:00",
                duration_minutes: 30,
                display_label: "Tue Dec 1, 2026, 10:00 AM MST",
              },
            ],
          },
        },
        { event: "token", data: { text: "Pick a slot below." } },
        { event: "done", data: { degraded: false } },
      ])
    );

    await typeAndSend(w, "Book a follow-up", true);

    const cards = w.shadowRoot!.querySelectorAll<HTMLButtonElement>(
      '[data-testid="slot-card"]'
    );
    expect(cards.length).toBe(1);
    expect(cards[0]!.textContent).toContain("Tue Dec 1, 2026, 10:00 AM MST");
    expect(cards[0]!.textContent).not.toContain("slot:v1:");

    // Selecting the slot sends clean human-readable text (no raw slot_id in UI)
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Please provide your name and DOB." } },
        { event: "done", data: { degraded: false } },
      ])
    );
    cards[0]!.click();
    await flush(w);

    const sentBody = requestBodyJson(fetchMock.mock.calls.at(-1)!);
    expect(String(sentBody.text)).toContain("Tue Dec 1, 2026, 10:00 AM MST");
    expect(String(sentBody.text)).not.toContain("slot:v1:");
  });

  it("handles pending_action Change/Confirm buttons and Copy confirmation code button", async () => {
    const writeText = vi.fn<(text: string) => Promise<void>>().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const w = await mountFreshWidget();

    // First proposal -> click Change (decline)
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Please confirm your booking." } },
        {
          event: "pending_action",
          data: {
            pending_action_id: "pa-book-1",
            action_type: "book",
            readback: "Book Follow-up Visit on Tue Dec 1, 2026, 10:00 AM MST",
            expires_at: "2026-12-01T16:15:00Z",
          },
        },
        { event: "done", data: { degraded: false } },
      ])
    );

    await typeAndSend(w, "Jane Doe, 1990-05-15");

    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "No problem—nothing was changed." } },
        { event: "done", data: { degraded: false, outcome: { status: "declined" } } },
      ])
    );
    w.shadowRoot!
      .querySelector<HTMLButtonElement>('[data-testid="decline-action-btn"]')!
      .click();
    await flush(w);

    expect(requestBodyJson(fetchMock.mock.calls.at(-1)!)).toEqual({
      event: "decline",
      pending_action_id: "pa-book-1",
    });
    expect(w.shadowRoot!.querySelector('[data-testid="pending-action-card"]')).toBeNull();

    // Second proposal -> click Confirm -> outcome card with Copy button
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Please confirm your booking." } },
        {
          event: "pending_action",
          data: {
            pending_action_id: "pa-book-2",
            action_type: "book",
            readback: "Book Follow-up Visit on Tue Dec 1, 2026, 10:30 AM MST",
            expires_at: "2026-12-01T16:15:00Z",
          },
        },
        { event: "done", data: { degraded: false } },
      ])
    );
    await typeAndSend(w, "Jane Doe, 1990-05-15");

    fetchMock.mockResolvedValueOnce(
      sseResponse([
        {
          event: "token",
          data: { text: "Booked: Follow-up Visit. Confirmation code 7KQ4M2XD." },
        },
        {
          event: "done",
          data: {
            degraded: false,
            outcome: {
              status: "succeeded",
              action_type: "book",
              confirmation_code: "7KQ4M2XD",
            },
          },
        },
      ])
    );

    w.shadowRoot!
      .querySelector<HTMLButtonElement>('[data-testid="confirm-action-btn"]')!
      .click();
    await flush(w);

    expect(requestBodyJson(fetchMock.mock.calls.at(-1)!)).toEqual({
      event: "confirm",
      pending_action_id: "pa-book-2",
    });

    const copyBtn = w.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="copy-code-btn"]'
    )!;
    expect(copyBtn).not.toBeNull();
    copyBtn.click();
    await flush(w);

    expect(writeText).toHaveBeenCalledWith("7KQ4M2XD");
    expect(
      w.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent
    ).toContain("copied");
  });

  it("shows save-your-code reminder dialog before End chat and clears conversation on confirm", async () => {
    const w = await mountFreshWidget();

    const endBtn = w.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="end-chat-btn"]'
    )!;
    endBtn.click();
    await flush(w);

    const dialog = w.shadowRoot!.querySelector('[role="dialog"]')!;
    expect(dialog).not.toBeNull();
    expect(dialog.textContent.toLowerCase()).toContain("confirmation code");
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // Pressing Escape dismisses dialog without ending session
    dialog.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await flush(w);
    expect(w.shadowRoot!.querySelector('[role="dialog"]')).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // Re-open and confirm End chat
    endBtn.click();
    await flush(w);
    fetchMock.mockResolvedValueOnce(jsonResponse({ session_active: false }, 200));
    w.shadowRoot!
      .querySelector<HTMLButtonElement>('[data-testid="confirm-end-chat-btn"]')!
      .click();
    await flush(w);

    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/chat/sessions/current:end",
      expect.objectContaining({ method: "POST", credentials: "include" })
    );
    const startBtn = w.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="start-new-chat-btn"]'
    )!;
    expect(startBtn).not.toBeNull();

    // Start new chat creates a fresh session
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ session_active: true, idle_timeout_seconds: 900 }, 201)
    );
    startBtn.click();
    await flush(w);
    expect(w.shadowRoot!.querySelector('[data-testid="chat-input"]')).not.toBeNull();
  });

  it("displays degraded-mode banner, handoff card, absorbs 409 turn_in_progress, and recovers on 401/429", async () => {
    const w = await mountFreshWidget();

    // 1. Degraded mode + handoff event
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        {
          event: "handoff",
          data: {
            clinic_phone: "(303) 555-0142",
            office_hours_summary: "Mon-Wed & Fri 08:00-17:00",
            callback_available: false,
          },
        },
        { event: "token", data: { text: "Please call (303) 555-0142." } },
        {
          event: "done",
          data: {
            degraded: true,
            banner: "Online scheduling is temporarily unavailable. Call (303) 555-0142.",
          },
        },
      ])
    );

    await typeAndSend(w, "Help");

    const banner = w.shadowRoot!.querySelector('[data-testid="degraded-banner"]')!;
    expect(banner.textContent).toContain("(303) 555-0142");
    expect(w.shadowRoot!.querySelector('[data-testid="handoff-card"]')).not.toBeNull();

    // 2. 409 turn_in_progress is absorbed without rendering an error alert, removes unprocessed bubble, restores draft
    fetchMock.mockResolvedValueOnce(
      jsonResponse(
        { code: "turn_in_progress", detail: "Turn already in progress." },
        409
      )
    );
    await typeAndSend(w, "Double tap");
    expect(w.shadowRoot!.querySelector('[role="alert"]')).toBeNull();
    expect(w.shadowRoot!.querySelector('[data-testid="chat-log"]')?.textContent).not.toContain(
      "Double tap"
    );
    expect(
      w.shadowRoot!.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')?.value
    ).toBe("Double tap");

    // 3. 429 rate_limited renders retry notice
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ code: "rate_limited", detail: "Slow down" }, 429, {
        "Retry-After": "15",
      })
    );
    await typeAndSend(w, "Another message");
    expect(w.shadowRoot!.querySelector('[role="alert"]')?.textContent).toContain("15 seconds");

    // 4. 401 session_expired shows timeout recovery card
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ code: "session_expired", detail: "Timed out" }, 401)
    );
    await typeAndSend(w, "After timeout");
    expect(w.shadowRoot!.querySelector('[data-testid="session-closed-card"]')?.textContent).toContain(
      "Session Timed Out"
    );
  });

  it("renders Copy confirmation code button on replacement outcome cards", async () => {
    const writeText = vi.fn<(text: string) => Promise<void>>().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const w = await mountFreshWidget();
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        {
          event: "token",
          data: {
            text: "Replaced: cancelled previous visit and booked Annual Physical. New confirmation code 9P2R7WXZ.",
          },
        },
        {
          event: "done",
          data: {
            degraded: false,
            outcome: {
              status: "succeeded",
              action_type: "replace",
              confirmation_code: "9P2R7WXZ",
            },
          },
        },
      ])
    );

    await typeAndSend(w, "Yes, replace it");
    expect(w.shadowRoot!.querySelector('[data-testid="confirmation-code"]')?.textContent).toBe(
      "9P2R7WXZ"
    );
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="copy-code-btn"]')!.click();
    await flush(w);
    expect(writeText).toHaveBeenCalledWith("9P2R7WXZ");
  });

  it("avoids hard-coded phone numbers on network/degraded fallbacks and sets aria-busy while streaming", async () => {
    const w = await mountFreshWidget();
    const chatLog = w.shadowRoot!.querySelector('[data-testid="chat-log"]')!;
    expect(chatLog.getAttribute("aria-busy")).toBe("false");

    // Hold stream open to inspect aria-busy="true" during streaming
    let finishStream!: () => void;
    const heldStream = new ReadableStream<Uint8Array>({
      start(controller) {
        const enc = new TextEncoder();
        controller.enqueue(enc.encode('event: token\ndata: {"text":"Working..."}\n\n'));
        finishStream = () => {
          controller.enqueue(enc.encode('event: done\ndata: {"degraded":true}\n\n'));
          controller.close();
        };
      },
    });
    fetchMock.mockResolvedValueOnce(
      new Response(heldStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      })
    );

    const input = w.shadowRoot!.querySelector<HTMLTextAreaElement>(
      '[data-testid="chat-input"]'
    )!;
    input.value = "Check status";
    input.dispatchEvent(new Event("input"));
    await w.updateComplete;
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="send-btn"]')!.click();
    await new Promise((r) => setTimeout(r, 0));
    await w.updateComplete;

    expect(chatLog.getAttribute("aria-busy")).toBe("true");
    finishStream();
    await flush(w);
    expect(chatLog.getAttribute("aria-busy")).toBe("false");

    // Degraded fallback without server banner must NOT hard-code seed phone number
    const banner = w.shadowRoot!.querySelector('[data-testid="degraded-banner"]')!;
    expect(banner.textContent).not.toContain("(303) 555-0142");

    // Network failure without fallback-contact must NOT hard-code seed phone number
    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await typeAndSend(w, "Ping");
    const errText = w.shadowRoot!.querySelector('[role="alert"]')?.textContent ?? "";
    expect(errText).not.toContain("(303) 555-0142");

    // Host-supplied fallback-contact attribute IS surfaced on network failure
    w.setAttribute("fallback-contact", "the outpatient desk");
    await w.updateComplete;
    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await typeAndSend(w, "Ping again");
    expect(w.shadowRoot!.querySelector('[role="alert"]')?.textContent).toContain(
      "the outpatient desk"
    );
  });

  it("has zero axe-core accessibility violations in shadow DOM", async () => {
    const w = await mountFreshWidget();
    // Probe succeeded -> no access-code screen rendered
    expect(w.shadowRoot!.querySelector('[data-testid="access-code-screen"]')).toBeNull();

    // Disable color-contrast rule in jsdom (no layout engine); real contrast is audited by @axe-core/playwright in Chromium.
    const results = await axe.run(w.shadowRoot as unknown as Element, {
      rules: {
        "color-contrast": { enabled: false },
      },
    });
    expect(results.violations).toEqual([]);
  });

  it("gates chat with accessible access-code screen across empty, error, locked, and unlock states with zero axe violations", async () => {
    localStorage.clear();
    sessionStorage.clear();

    // Initial /history 401 -> probe POST /sessions with no code -> 403 access_code_required
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ code: "session_expired", detail: "No session" }, 401)
      )
      .mockResolvedValueOnce(
        jsonResponse({ code: "access_code_required", detail: "Access code required." }, 403)
      );

    widget = document.createElement("riverbend-chat-widget");
    document.body.appendChild(widget);
    await flush(widget);

    // Probe must NOT show an error banner; access-code screen shown instead of chat composer
    expect(widget.shadowRoot!.querySelector('[data-testid="error-banner"]')).toBeNull();
    expect(widget.shadowRoot!.querySelector('[data-testid="chat-input"]')).toBeNull();
    expect(widget.shadowRoot!.querySelector('[data-testid="end-chat-btn"]')).toBeNull();
    expect(widget.shadowRoot!.querySelector('[data-testid="access-code-screen"]')).not.toBeNull();

    // Verify first POST /sessions probe sent no body
    expect(fetchMock.mock.calls[1]?.[0]).toBe("/v1/chat/sessions");
    expect(fetchMock.mock.calls[1]?.[1]?.body).toBeUndefined();

    const codeInput = widget.shadowRoot!.querySelector<HTMLInputElement>(
      '[data-testid="access-code-input"]'
    )!;
    const submitBtn = widget.shadowRoot!.querySelector<HTMLButtonElement>(
      '[data-testid="access-code-submit"]'
    )!;
    expect(codeInput.getAttribute("autocomplete")).toBe("off");
    expect(codeInput.getAttribute("autocapitalize")).toBe("characters");
    expect(codeInput.getAttribute("spellcheck")).toBe("false");
    // Item 2: initial page load must NOT steal focus into the embedded widget
    expect(widget.shadowRoot!.activeElement).toBeNull();

    // Axe audit 1: empty access-code screen
    const axeEmpty = await axe.run(widget.shadowRoot as unknown as Element, {
      rules: { "color-contrast": { enabled: false } },
    });
    expect(axeEmpty.violations).toEqual([]);

    // Submitting empty input shows inline error linked with aria-describedby, moves focus, no duplicate announcement
    submitBtn.click();
    await flush(widget);
    const emptyErr = widget.shadowRoot!.querySelector('[data-testid="access-code-error"]')!;
    expect(emptyErr).not.toBeNull();
    expect(emptyErr.getAttribute("role")).toBe("alert");
    expect(codeInput.getAttribute("aria-describedby")).toContain(emptyErr.id);
    expect(codeInput.getAttribute("aria-invalid")).toBe("true");
    expect(widget.shadowRoot!.activeElement).toBe(codeInput);
    expect(
      widget.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent ?? ""
    ).not.toContain(emptyErr.textContent.trim());

    // Wrong code -> 403 access_code_invalid -> inline error, keeps typed value for typo correction, focus back to input, no duplicate announcement
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ code: "access_code_invalid", detail: "Invalid access code." }, 403)
    );
    codeInput.value = "WRONG-CODE-1234";
    submitBtn.click();
    await flush(widget);

    const invalidErr = widget.shadowRoot!.querySelector('[data-testid="access-code-error"]')!;
    expect(invalidErr.textContent).toMatch(/not recognized|invalid/i);
    expect(codeInput.value).toBe("WRONG-CODE-1234");
    expect(widget.shadowRoot!.activeElement).toBe(codeInput);
    expect(
      widget.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent ?? ""
    ).not.toContain("not recognized");

    // Axe audit 2: error state
    const axeError = await axe.run(widget.shadowRoot as unknown as Element, {
      rules: { "color-contrast": { enabled: false } },
    });
    expect(axeError.violations).toEqual([]);

    // Locked out -> 429 rate_limited + Retry-After -> wait message, no duplicate announcement, 0 axe violations
    fetchMock.mockResolvedValueOnce(
      jsonResponse(
        { code: "rate_limited", detail: "Too many incorrect access code attempts." },
        429,
        { "Retry-After": "45" }
      )
    );
    codeInput.value = "ANOTHER-TRY-9999";
    submitBtn.click();
    await flush(widget);

    const lockedErr = widget.shadowRoot!.querySelector('[data-testid="access-code-error"]')!;
    expect(lockedErr.textContent).toContain("45");
    expect(widget.shadowRoot!.activeElement).toBe(codeInput);
    expect(
      widget.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent ?? ""
    ).not.toContain("45");

    // Axe audit 3: locked state
    const axeLocked = await axe.run(widget.shadowRoot as unknown as Element, {
      rules: { "color-contrast": { enabled: false } },
    });
    expect(axeLocked.violations).toEqual([]);

    // Correct code -> 201 -> opens chat, announces success, clears input, leaves ZERO trace in storage/URL/fields
    const validCode = "TEST-CODE-0000-0000";
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ session_active: true, idle_timeout_seconds: 900 }, 201)
    );
    codeInput.value = validCode;
    submitBtn.click();
    await flush(widget);

    expect(requestBodyJson(fetchMock.mock.calls.at(-1)!)).toEqual({ access_code: validCode });
    expect(widget.shadowRoot!.querySelector('[data-testid="access-code-screen"]')).toBeNull();
    expect(
      widget.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent
    ).toContain("Access code accepted");
    const chatInput = widget.shadowRoot!.querySelector<HTMLTextAreaElement>(
      '[data-testid="chat-input"]'
    )!;
    expect(chatInput).not.toBeNull();
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
    expect(window.location.href).not.toContain(validCode);
    for (const val of Object.values(widget as unknown as Record<string, unknown>)) {
      if (typeof val === "string") {
        expect(val).not.toContain(validCode);
      }
    }

    // End chat -> Start new chat -> probes again, re-displays access-code screen AND moves focus (user action)
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ session_active: false }, 200))
      .mockResolvedValueOnce(
        jsonResponse({ code: "access_code_required", detail: "Access code required." }, 403)
      );
    widget.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="end-chat-btn"]')!.click();
    await flush(widget);
    widget.shadowRoot!
      .querySelector<HTMLButtonElement>('[data-testid="confirm-end-chat-btn"]')!
      .click();
    await flush(widget);
    widget.shadowRoot!
      .querySelector<HTMLButtonElement>('[data-testid="start-new-chat-btn"]')!
      .click();
    await flush(widget);

    expect(widget.shadowRoot!.querySelector('[data-testid="access-code-screen"]')).not.toBeNull();
    expect(widget.shadowRoot!.querySelector('[data-testid="error-banner"]')).toBeNull();
    const reopenedInput = widget.shadowRoot!.querySelector<HTMLInputElement>(
      '[data-testid="access-code-input"]'
    )!;
    expect(widget.shadowRoot!.activeElement).toBe(reopenedInput);
  });

  it("does not show access-code screen when initial session probe returns 429", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ code: "session_expired", detail: "No session" }, 401)
      )
      .mockResolvedValueOnce(
        jsonResponse({ code: "rate_limited", detail: "Too many sessions." }, 429, {
          "Retry-After": "30",
        })
      );

    widget = document.createElement("riverbend-chat-widget");
    document.body.appendChild(widget);
    await flush(widget);

    expect(widget.shadowRoot!.querySelector('[data-testid="access-code-screen"]')).toBeNull();
    const banner = widget.shadowRoot!.querySelector('[data-testid="error-banner"]');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain("30");
  });

  it("shows generic message for non-access-code 403 errors on access-code submit", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ code: "session_expired", detail: "No session" }, 401)
      )
      .mockResolvedValueOnce(
        jsonResponse({ code: "access_code_required", detail: "Access code required." }, 403)
      )
      .mockResolvedValueOnce(
        jsonResponse({ code: "validation_error", detail: "Origin header failed CSRF verification." }, 403)
      );

    widget = document.createElement("riverbend-chat-widget");
    document.body.appendChild(widget);
    await flush(widget);

    const codeInput = widget.shadowRoot!.querySelector<HTMLInputElement>(
      '[data-testid="access-code-input"]'
    )!;
    codeInput.value = "TEST-CODE-0000-0000";
    widget.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="access-code-submit"]')!.click();
    await flush(widget);

    const errEl = widget.shadowRoot!.querySelector('[data-testid="access-code-error"]')!;
    expect(errEl).not.toBeNull();
    expect(errEl.textContent).not.toMatch(/not recognized/i);
    expect(errEl.textContent).toMatch(/could not start|try again/i);
    expect(
      widget.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent ?? ""
    ).not.toContain(errEl.textContent.trim());
  });

  it("renders safe Markdown only in assistant bubbles (live and history), keeping user and readback cards plain text", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        messages: [
          {
            role: "user",
            text: "Keep **user** and `code` plain",
            timestamp: "2026-12-01T16:00:00Z",
          },
          {
            role: "assistant",
            text: "History:\n\n- **Type:** Follow-up Visit\n- **Code:** `****M2XD`",
            timestamp: "2026-12-01T16:00:05Z",
          },
        ],
        pending_action: {
          pending_action_id: "pa-md",
          action_type: "reschedule",
          readback: "Reschedule **stay plain** with `raw`",
          expires_at: "2026-12-01T16:15:00Z",
        },
      })
    );

    widget = document.createElement("riverbend-chat-widget");
    document.body.appendChild(widget);
    await flush(widget);

    // History user message stays plain text
    const histUserBubble = widget.shadowRoot!.querySelector(
      '[data-testid="message-user"] .message-bubble'
    )!;
    expect(histUserBubble.querySelector("strong, code")).toBeNull();
    expect(histUserBubble.textContent).toBe("Keep **user** and `code` plain");

    // History assistant message renders Markdown
    const histAstBubble = widget.shadowRoot!.querySelector(
      '[data-testid="message-assistant"] .message-bubble'
    )!;
    expect(histAstBubble.querySelectorAll("ul > li").length).toBe(2);
    expect(histAstBubble.querySelector("strong")?.textContent).toBe("Type:");
    expect(histAstBubble.querySelector("code")?.textContent).toBe("****M2XD");

    // Pending readback card stays plain text
    const pendingRb = widget.shadowRoot!.querySelector('[data-testid="pending-readback"]')!;
    expect(pendingRb.querySelector("strong, code")).toBeNull();
    expect(pendingRb.textContent.trim()).toBe("Reschedule **stay plain** with `raw`");

    // Live turn: user bubble stays plain text; assistant streamed bubble renders Markdown
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "I found your **Follow-up" } },
        { event: "token", data: { text: " Visit**:\n\n- **Code:** `P5BZN0H5`\n" } },
        { event: "token", data: { text: "1. Click **Confirm**" } },
        { event: "done", data: { degraded: false } },
      ])
    );

    await typeAndSend(widget, "Please **reschedule** `now`");

    const userBubbles = widget.shadowRoot!.querySelectorAll(
      '[data-testid="message-user"] .message-bubble'
    );
    const liveUserBubble = userBubbles[userBubbles.length - 1]!;
    expect(liveUserBubble.querySelector("strong, code")).toBeNull();
    expect(liveUserBubble.textContent).toBe("Please **reschedule** `now`");

    const astBubbles = widget.shadowRoot!.querySelectorAll(
      '[data-testid="message-assistant"] .message-bubble'
    );
    const liveAstBubble = astBubbles[astBubbles.length - 1]!;
    expect(liveAstBubble.querySelector("strong")?.textContent).toBe("Follow-up Visit");
    expect(liveAstBubble.querySelector("ul > li code")?.textContent).toBe("P5BZN0H5");
    expect(liveAstBubble.querySelector("ol > li strong")?.textContent).toBe("Confirm");
    expect(liveAstBubble.textContent).not.toContain("**");
    expect(liveAstBubble.textContent).not.toContain("`");

    // Zero axe violations on Markdown-rendered widget state
    const results = await axe.run(widget.shadowRoot as unknown as Element);
    expect(results.violations).toEqual([]);
  });

  it("syncs the Confirm card with done.pending_active and announces removal only when a card was open", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        messages: [],
        pending_action: {
          pending_action_id: "pa-sync-1",
          action_type: "book",
          readback: "Book Follow-up Visit on Tue Dec 1, 2026, 10:00 AM MST.",
          expires_at: "2026-12-01T16:15:00Z",
        },
      })
    );

    widget = document.createElement("riverbend-chat-widget");
    document.body.appendChild(widget);
    await flush(widget);

    expect(widget.shadowRoot!.querySelector('[data-testid="pending-action-card"]')).not.toBeNull();

    // 1. done with missing pending_active -> backward-compatible: keeps card open
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Still here." } },
        { event: "done", data: { degraded: false } },
      ])
    );
    await typeAndSend(widget, "Hello");
    expect(widget.shadowRoot!.querySelector('[data-testid="pending-action-card"]')).not.toBeNull();

    // 2. done with pending_active: true -> keeps card open
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Proposal still active." } },
        { event: "done", data: { degraded: false, pending_active: true } },
      ])
    );
    await typeAndSend(widget, "Still active?");
    expect(widget.shadowRoot!.querySelector('[data-testid="pending-action-card"]')).not.toBeNull();

    // 3. done with pending_active: false while card is open -> clears card AND announces removal
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Parking is free in the visitor garage." } },
        { event: "done", data: { degraded: false, pending_active: false } },
      ])
    );
    await typeAndSend(widget, "Is parking free?");
    expect(widget.shadowRoot!.querySelector('[data-testid="pending-action-card"]')).toBeNull();
    const srAfterClear =
      widget.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent ?? "";
    expect(srAfterClear.toLowerCase()).toContain("no longer active");

    // 4. done with pending_active: false when NO card is open -> does NOT announce removal
    widget.remove();
    fetchMock.mockResolvedValueOnce(jsonResponse({ messages: [], pending_action: null }));
    widget = document.createElement("riverbend-chat-widget");
    document.body.appendChild(widget);
    await flush(widget);

    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "We open at 8:00 AM." } },
        { event: "done", data: { degraded: false, pending_active: false } },
      ])
    );
    await typeAndSend(widget, "What are your hours?");
    expect(widget.shadowRoot!.querySelector('[data-testid="pending-action-card"]')).toBeNull();
    expect(
      (widget.shadowRoot!.querySelector('[data-testid="sr-announcements"]')?.textContent ?? "").trim()
    ).toBe("");
  });

  // ---------- UI refresh: quick-start tiles, slot pills, stale pills ----------

  const normalizeSpaces = (s: string | null | undefined): string =>
    (s ?? "").replace(/\s+/g, " ").trim();

  function slotsFrame(nextCursor: string | null): { event: string; data: unknown } {
    return {
      event: "slots",
      data: {
        type_id: "follow-up",
        time_zone: "America/Denver",
        days: [],
        next_cursor: nextCursor,
        slots: [
          {
            slot_id: "slot:v1:opaque-a",
            type_id: "follow-up",
            starts_at: "2026-12-01T10:00:00-07:00",
            ends_at: "2026-12-01T10:30:00-07:00",
            duration_minutes: 30,
            display_label: "Tue Dec 1, 2026, 10:00 AM MST",
          },
          {
            slot_id: "slot:v1:opaque-b",
            type_id: "follow-up",
            starts_at: "2026-12-01T14:15:00-07:00",
            ends_at: "2026-12-01T14:45:00-07:00",
            duration_minutes: 30,
            display_label: "Tue Dec 1, 2026, 2:15 PM MST",
          },
          {
            slot_id: "slot:v1:opaque-c",
            type_id: "follow-up",
            starts_at: "2026-12-02T09:00:00-07:00",
            ends_at: "2026-12-02T09:30:00-07:00",
            duration_minutes: 30,
            display_label: "Wed Dec 2, 2026, 9:00 AM MST",
          },
        ],
      },
    };
  }

  it("quick-start tiles only send ordinary chat text and pass axe on the welcome screen", async () => {
    const w = await mountFreshWidget();
    const tiles = w.shadowRoot!.querySelectorAll<HTMLButtonElement>(
      '[data-testid="quick-start-tile"]'
    );
    expect(tiles.length).toBe(4);
    expect(w.shadowRoot!.querySelector('[data-testid="welcome-card"]')?.textContent).toContain(
      "911"
    );

    const results = await axe.run(w.shadowRoot as unknown as Element);
    expect(results.violations).toEqual([]);

    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Which visit type?" } },
        { event: "done", data: { degraded: false } },
      ])
    );
    tiles[0]!.click();
    await flush(w);

    const lastCall = fetchMock.mock.calls.at(-1)!;
    expect(lastCall[0]).toBe("/v1/chat/sessions/current/messages");
    expect(requestBodyJson(lastCall)).toEqual({ text: "I'd like to book an appointment." });
    expect(w.shadowRoot!.querySelector('[data-testid="welcome-card"]')).toBeNull();
  });

  it("groups slot pills by day, shows time-only text with the full label for screen readers, and offers More times only with a cursor", async () => {
    const w = await mountFreshWidget();

    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Here are open times." } },
        slotsFrame("cursor:v1:next-page"),
        { event: "done", data: { degraded: false } },
      ])
    );
    await typeAndSend(w, "Book a follow-up");

    const headings = [...w.shadowRoot!.querySelectorAll(".slot-day-heading")].map((h) =>
      normalizeSpaces(h.textContent)
    );
    expect(headings).toEqual(["Tue, Dec 1", "Wed, Dec 2"]);

    const pills = w.shadowRoot!.querySelectorAll<HTMLButtonElement>('[data-testid="slot-card"]');
    expect(pills.length).toBe(3);
    const visible = normalizeSpaces(pills[0]!.querySelector('[aria-hidden="true"]')?.textContent);
    expect(visible).toBe("10:00 AM");
    expect(pills[0]!.textContent).toContain("Tue Dec 1, 2026, 10:00 AM MST");
    expect(pills[0]!.textContent).not.toContain("slot:v1:");

    const results = await axe.run(w.shadowRoot as unknown as Element);
    expect(results.violations).toEqual([]);

    const more = w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="more-times-btn"]');
    expect(more).not.toBeNull();
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Nothing else open this week." } },
        { event: "done", data: { degraded: false } },
      ])
    );
    more!.click();
    await flush(w);
    expect(requestBodyJson(fetchMock.mock.calls.at(-1)!)).toEqual({ text: "Show me more times" });

    // A slots event without next_cursor never offers More times.
    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Here are the last open times." } },
        slotsFrame(null),
        { event: "done", data: { degraded: false } },
      ])
    );
    await typeAndSend(w, "Any others?");
    expect(w.shadowRoot!.querySelector('[data-testid="more-times-btn"]')).toBeNull();
  });

  it("disables stale slot pills while a Confirm card is open and after the change completes", async () => {
    const w = await mountFreshWidget();

    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Pick a time." } },
        slotsFrame("cursor:v1:next-page"),
        { event: "done", data: { degraded: false } },
      ])
    );
    await typeAndSend(w, "Book a follow-up");
    const enabledPills = (): number =>
      [...w.shadowRoot!.querySelectorAll<HTMLButtonElement>('[data-testid="slot-card"]')].filter(
        (b) => !b.disabled
      ).length;
    expect(enabledPills()).toBe(3);

    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Please review the card." } },
        {
          event: "pending_action",
          data: {
            pending_action_id: "pa-pill-1",
            action_type: "book",
            readback: "Book Follow-up Visit on Tue Dec 1, 2026, 10:00 AM MST.",
            expires_at: "2026-12-01T16:15:00Z",
          },
        },
        { event: "done", data: { degraded: false, pending_active: true } },
      ])
    );
    await typeAndSend(w, "Jane Doe, 1990-05-15");

    expect(enabledPills()).toBe(0);
    expect(w.shadowRoot!.querySelector('[data-testid="more-times-btn"]')).toBeNull();
    expect(w.shadowRoot!.querySelector('[data-testid="pending-heading"]')?.textContent).toContain(
      "Confirm your booking"
    );
    expect(
      w.shadowRoot!.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')?.placeholder
    ).toBe("Reply, or press Confirm above");

    const pendingAxe = await axe.run(w.shadowRoot as unknown as Element);
    expect(pendingAxe.violations).toEqual([]);

    fetchMock.mockResolvedValueOnce(
      sseResponse([
        { event: "token", data: { text: "Booked. Confirmation code 7KQ4M2XD." } },
        {
          event: "done",
          data: {
            degraded: false,
            pending_active: false,
            outcome: { status: "succeeded", action_type: "book", confirmation_code: "7KQ4M2XD" },
          },
        },
      ])
    );
    w.shadowRoot!.querySelector<HTMLButtonElement>('[data-testid="confirm-action-btn"]')!.click();
    await flush(w);

    expect(w.shadowRoot!.querySelector('[data-testid="pending-action-card"]')).toBeNull();
    expect(w.shadowRoot!.querySelector('[data-testid="outcome-card"]')).not.toBeNull();
    // The completed booking makes the earlier pills stale even though no card is open now.
    expect(enabledPills()).toBe(0);
    expect(w.shadowRoot!.querySelector('[data-testid="more-times-btn"]')).toBeNull();
    expect(
      w.shadowRoot!.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')?.placeholder
    ).toBe("Ask about an appointment");
  });
});
