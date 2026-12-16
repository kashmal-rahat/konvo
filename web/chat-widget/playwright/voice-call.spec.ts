import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";

const WCAG_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];
const E2E_ACCESS_CODE = process.env.E2E_ACCESS_CODE ?? "";

interface VoiceTestBridge {
  rejectMicWith: string | null;
  setSpeaking: (on: boolean) => void;
  speak: (loudMs?: number) => Promise<void>;
  audioStats: () => { startedSources: number; stoppedSources: number; activeSources: number };
  resetAudioStats: () => void;
}

declare global {
  interface Window {
    __voiceTest?: VoiceTestBridge;
  }
}

/**
 * Replace navigator.mediaDevices.getUserMedia with a Web Audio oscillator -> GainNode ->
 * MediaStreamAudioDestinationNode (F28: avoids Chromium fake-device hang) and observe
 * AudioBufferSourceNode start/stop calls to prove barge-in stops playback.
 */
async function installVoiceTestHarness(page: Page): Promise<void> {
  await page.addInitScript(() => {
    let micCtx: AudioContext | null = null;
    let micGain: GainNode | null = null;
    let micDest: MediaStreamAudioDestinationNode | null = null;
    let rejectMicWith: string | null = null;

    let startedSources = 0;
    let stoppedSources = 0;
    let activeSources = 0;

    const origStart = Object.getOwnPropertyDescriptor(
      AudioBufferSourceNode.prototype,
      "start"
    )?.value as (...args: Parameters<AudioBufferSourceNode["start"]>) => void;
    const origStop = Object.getOwnPropertyDescriptor(
      AudioBufferSourceNode.prototype,
      "stop"
    )?.value as (...args: Parameters<AudioBufferSourceNode["stop"]>) => void;
    const activeNodes = new WeakSet<AudioBufferSourceNode>();

    AudioBufferSourceNode.prototype.start = function patchedStart(
      this: AudioBufferSourceNode,
      ...args: Parameters<AudioBufferSourceNode["start"]>
    ): void {
      startedSources += 1;
      activeSources += 1;
      activeNodes.add(this);
      this.addEventListener(
        "ended",
        () => {
          if (activeNodes.delete(this)) {
            activeSources = Math.max(0, activeSources - 1);
          }
        },
        { once: true }
      );
      Reflect.apply(origStart, this, args);
    };

    AudioBufferSourceNode.prototype.stop = function patchedStop(
      this: AudioBufferSourceNode,
      ...args: Parameters<AudioBufferSourceNode["stop"]>
    ): void {
      stoppedSources += 1;
      if (activeNodes.delete(this)) {
        activeSources = Math.max(0, activeSources - 1);
      }
      Reflect.apply(origStop, this, args);
    };

    const fakeGetUserMedia = async (): Promise<MediaStream> => {
      if (rejectMicWith) {
        const name = rejectMicWith;
        throw new DOMException(`Simulated ${name}`, name);
      }
      if (!micCtx || micCtx.state === "closed") {
        micCtx = new AudioContext();
        const osc = micCtx.createOscillator();
        osc.type = "sine";
        osc.frequency.value = 440;
        micGain = micCtx.createGain();
        micGain.gain.value = 0;
        micDest = micCtx.createMediaStreamDestination();
        osc.connect(micGain);
        micGain.connect(micDest);
        osc.start();
      }
      if (micCtx.state === "suspended") {
        await micCtx.resume();
      }
      // Return a fresh clone of the track each call so track.stop() on hangup never breaks later calls.
      const stream = new MediaStream();
      for (const track of micDest!.stream.getAudioTracks()) {
        stream.addTrack(track.clone());
      }
      return stream;
    };

    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: {
        getUserMedia: fakeGetUserMedia,
      },
    });

    const setSpeaking = (on: boolean): void => {
      if (!micCtx || !micGain) {
        return;
      }
      micGain.gain.setValueAtTime(on ? 0.35 : 0, micCtx.currentTime);
    };

    window.__voiceTest = {
      get rejectMicWith(): string | null {
        return rejectMicWith;
      },
      set rejectMicWith(value: string | null) {
        rejectMicWith = value;
      },
      setSpeaking,
      speak: async (loudMs = 450): Promise<void> => {
        setSpeaking(true);
        await new Promise<void>((resolve) => {
          setTimeout(resolve, loudMs);
        });
        setSpeaking(false);
      },
      audioStats: () => ({ startedSources, stoppedSources, activeSources }),
      resetAudioStats: () => {
        startedSources = 0;
        stoppedSources = 0;
        activeSources = 0;
      },
    };
  });
}

async function tabUntilFocused(
  page: Page,
  target: Locator,
  options: { reverse?: boolean; maxTabs?: number } = {}
): Promise<void> {
  const maxTabs = options.maxTabs ?? 40;
  const key = options.reverse ? "Shift+Tab" : "Tab";

  for (let i = 0; i < maxTabs; i += 1) {
    const isFocused = await target.evaluate((el) => el.matches(":focus"));
    if (isFocused) {
      return;
    }
    await page.keyboard.press(key);
  }
  throw new Error(
    `Could not reach target element via keyboard ${key} within ${String(maxTabs)} presses.`
  );
}

async function unlockAccessCodeIfRequired(page: Page, widget: Locator): Promise<void> {
  const accessInput = widget.locator('[data-testid="access-code-input"]');
  const enabledChatInput = widget.locator('[data-testid="chat-input"]:not([disabled])');
  await expect(accessInput.or(enabledChatInput)).toBeVisible();
  if (await accessInput.isVisible()) {
    expect(E2E_ACCESS_CODE.length).toBeGreaterThan(0);
    await tabUntilFocused(page, accessInput);
    await page.keyboard.type(E2E_ACCESS_CODE);
    await page.keyboard.press("Enter");
    await expect(enabledChatInput).toBeVisible();
  }
}

async function assertNoAxeViolations(page: Page, contextLabel: string): Promise<void> {
  const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
  expect(
    results.violations,
    `Expected 0 axe-core WCAG 2.2 AA violations during ${contextLabel}, found: ${JSON.stringify(results.violations, null, 2)}`
  ).toEqual([]);
}

async function speakUtterance(page: Page, loudMs = 450): Promise<void> {
  await page.evaluate(async (ms) => {
    await window.__voiceTest?.speak(ms);
  }, loudMs);
}

test.describe("Riverbend Voice Call Screen — Browser E2E (V5.2)", () => {
  test("completes a voice booking with proposal card, code, verified appointment, disabled controls, axe-core AA, keyboard use, and subsequent typed booking (AC 1, 3, 4, 6)", async ({
    page,
  }) => {
    const consoleErrors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        if (
          msg.text().includes("401 (Unauthorized)") ||
          msg.text().includes("403 (Forbidden)")
        ) {
          return;
        }
        consoleErrors.push(msg.text());
      }
    });
    page.on("pageerror", (err) => {
      consoleErrors.push(err.message);
    });

    await installVoiceTestHarness(page);
    await page.goto("/");

    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);

    const startVoiceBtn = widget.locator('[data-testid="start-voice-btn"]');
    await expect(startVoiceBtn).toBeVisible();
    await expect(startVoiceBtn).toBeEnabled();
    await expect(startVoiceBtn).toHaveAttribute("aria-label", "Start voice call");

    // AC 6: axe before call
    await assertNoAxeViolations(page, "before voice call");

    // AC 4: quick-start suggestion tiles are enabled before call
    const firstQuickTile = widget.locator('[data-testid="quick-start-tile"]').first();
    await expect(firstQuickTile).toBeEnabled();

    // AC 6: keyboard-only start -> focus moves to End call
    await tabUntilFocused(page, startVoiceBtn);
    await page.keyboard.press("Enter");

    const callView = widget.locator("riverbend-voice-call-view");
    const voiceStatus = callView.locator('[data-testid="voice-status"]');
    const muteBtn = callView.locator('[data-testid="voice-mute-btn"]');
    const endCallBtn = callView.locator('[data-testid="voice-end-btn"]');
    await expect(callView).toBeVisible();
    await expect(endCallBtn).toBeFocused();

    // AC 4: composer is gone; quick-start tiles are disabled while welcome is still mounted
    // (and unmounted once the greeting caption arrives); chat-log is NOT a live region.
    await expect(widget.locator('[data-testid="chat-input"]')).toBeHidden();
    await expect
      .poll(async () =>
        widget
          .locator('[data-testid="quick-start-tile"]')
          .evaluateAll((els) => els.every((el) => (el as HTMLButtonElement).disabled))
      )
      .toBe(true);
    const chatLog = widget.locator('[data-testid="chat-log"]');
    await expect(chatLog).toHaveAttribute("aria-live", "off");
    await expect(chatLog).not.toHaveAttribute("role", "log");

    // Keyboard-only mute toggle
    await tabUntilFocused(page, muteBtn, { reverse: true });
    await page.keyboard.press("Enter");
    await expect(muteBtn).toHaveAttribute("aria-pressed", "true");
    await page.keyboard.press("Enter");
    await expect(muteBtn).toHaveAttribute("aria-pressed", "false");

    // Wait for greeting to finish playing and return to Listening
    await expect(widget.locator('[data-testid="message-assistant"]').first()).toContainText(
      /automated scheduling assistant/i
    );
    await expect(voiceStatus).toHaveText("Listening");

    // Turn 1: "I'd like to book a follow-up"
    await speakUtterance(page);
    await expect(widget.locator('[data-testid="message-user"]').last()).toContainText(
      "I'd like to book a follow-up"
    );
    await expect(widget.locator('[data-testid="voice-badge"]').first()).toHaveText("Voice");
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /available times/i
    );
    await expect(voiceStatus).toHaveText("Listening");

    // Turn 2: "The first one, for Alex Chen, 1988-04-12" -> proposal card without buttons
    await speakUtterance(page);
    await expect(widget.locator('[data-testid="message-user"]').last()).toContainText(
      "The first one, for Alex Chen, 1988-04-12"
    );
    const proposalCard = callView.locator('[data-testid="voice-proposal-card"]');
    await expect(proposalCard).toBeVisible();
    await expect(proposalCard).toContainText(/Follow-up Visit/i);
    await expect(proposalCard).toContainText("Say yes to confirm, or say what to change.");
    await expect(proposalCard.locator("button")).toHaveCount(0);

    // AC 6: axe during active call with captions and proposal card
    await assertNoAxeViolations(page, "during voice call with proposal card");

    // Wait for readback audio to finish playing (so playback_done unlocks spoken yes)
    await expect(voiceStatus).toHaveText("Listening");

    // Turn 3: "Yes" -> outcome card with confirmation code
    await speakUtterance(page);
    await expect(widget.locator('[data-testid="message-user"]').last()).toContainText("Yes");
    await expect(proposalCard).toBeHidden();

    const voiceOutcomeCard = widget.locator('[data-testid="outcome-card"]').last();
    await expect(voiceOutcomeCard).toBeVisible();
    const voiceCode =
      (await voiceOutcomeCard.locator('[data-testid="confirmation-code"]').textContent())?.trim() ??
      "";
    expect(voiceCode).toMatch(/^[0-9A-HJKMNP-TV-Z]{8}$/);

    // End call via keyboard -> focus returns to Start voice call
    await tabUntilFocused(page, endCallBtn);
    await page.keyboard.press("Enter");
    await expect(callView).toBeHidden();
    await expect(startVoiceBtn).toBeVisible();
    await expect(startVoiceBtn).toBeFocused();

    // Captions, result card, and call-ended notice stay visible; chat-log returns to role=log
    await expect(voiceOutcomeCard).toBeVisible();
    await expect(widget.locator('[data-testid="voice-call-ended-notice"]')).toContainText(
      "Call ended. The chat doesn't see what was said in the call."
    );
    await expect(chatLog).toHaveAttribute("role", "log");
    await expect(chatLog).toHaveAttribute("aria-live", "polite");

    // AC 6: axe after call
    await assertNoAxeViolations(page, "after voice call");

    // AC 1: prove the voice-booked appointment actually exists in scheduling-api
    const chatInput = widget.locator('[data-testid="chat-input"]');
    await expect(chatInput).toBeEnabled();
    await chatInput.fill(`Please verify my appointment ${voiceCode}`);
    await page.keyboard.press("Enter");
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /Verified your Follow-up Visit/i
    );

    // AC 3: after the call, a typed booking works end-to-end
    await chatInput.fill("I want to book a Lab Work");
    await page.keyboard.press("Enter");
    const firstSlot = widget
      .locator('[data-testid="slots-group"]')
      .last()
      .locator('[data-testid="slot-card"]')
      .first();
    await expect(firstSlot).toBeVisible();
    await firstSlot.click();
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /name and date of birth/i
    );

    await chatInput.fill("Sam Patel, 1992-08-14");
    await page.keyboard.press("Enter");
    const typedPending = widget.locator('[data-testid="pending-action-card"]');
    await expect(typedPending).toBeVisible();
    // Mic button is off while a typed proposal is waiting for Confirm
    await expect(startVoiceBtn).toBeDisabled();

    await widget.locator('[data-testid="confirm-action-btn"]').click();
    await expect(typedPending).toBeHidden();
    const typedOutcome = widget.locator('[data-testid="outcome-card"]').last();
    await expect(typedOutcome).toBeVisible();
    const typedCode =
      (await typedOutcome.locator('[data-testid="confirmation-code"]').textContent())?.trim() ?? "";
    expect(typedCode).toMatch(/^[0-9A-HJKMNP-TV-Z]{8}$/);
    expect(typedCode).not.toBe(voiceCode);
    await expect(startVoiceBtn).toBeEnabled();

    expect(consoleErrors).toEqual([]);
  });

  test("interrupting an active reply stops browser audio playback immediately (AC 2)", async ({
    page,
  }) => {
    await installVoiceTestHarness(page);
    await page.goto("/");

    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);

    const startVoiceBtn = widget.locator('[data-testid="start-voice-btn"]');
    await expect(startVoiceBtn).toBeEnabled();
    await startVoiceBtn.click();

    const callView = widget.locator("riverbend-voice-call-view");
    const voiceStatus = callView.locator('[data-testid="voice-status"]');
    await expect(voiceStatus).toHaveText("Speaking");

    // Wait until at least one greeting AudioBufferSourceNode is actively playing
    await expect
      .poll(async () => page.evaluate(() => window.__voiceTest?.audioStats().activeSources ?? 0))
      .toBeGreaterThan(0);

    const stoppedBefore = await page.evaluate(
      () => window.__voiceTest?.audioStats().stoppedSources ?? 0
    );

    // Interrupt while greeting is still playing: sustain loud oscillator audio past 300 ms onset
    await page.evaluate(() => {
      window.__voiceTest?.setSpeaking(true);
    });

    // Barge-in triggers server `clear`, calling AudioBufferSourceNode.stop() and dropping activeSources to 0
    await expect
      .poll(async () => page.evaluate(() => window.__voiceTest?.audioStats()))
      .toEqual(
        expect.objectContaining({
          activeSources: 0,
        })
      );
    const stoppedAfter = await page.evaluate(
      () => window.__voiceTest?.audioStats().stoppedSources ?? 0
    );
    expect(stoppedAfter).toBeGreaterThan(stoppedBefore);

    await page.evaluate(() => {
      window.__voiceTest?.setSpeaking(false);
    });
    await callView.locator('[data-testid="voice-end-btn"]').click();
    await expect(callView).toBeHidden();
  });

  test("surfaces exact §4 messages for mic refused, limit reached, busy, and dropped connection after spoken yes (AC 5)", async ({
    page,
  }) => {
    await installVoiceTestHarness(page);
    await page.goto("/");

    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);

    const startVoiceBtn = widget.locator('[data-testid="start-voice-btn"]');
    const errorBanner = widget.locator('[data-testid="error-banner"]');
    await expect(startVoiceBtn).toBeEnabled();

    // 1. Microphone refused
    await page.evaluate(() => {
      if (window.__voiceTest) {
        window.__voiceTest.rejectMicWith = "NotAllowedError";
      }
    });
    await startVoiceBtn.click();
    await expect(errorBanner).toContainText(
      "Your browser is blocking the microphone. Allow it in the browser's site settings, or type instead."
    );
    await expect(widget.locator("riverbend-voice-call-view")).toBeHidden();

    // Restore mic for WebSocket refusal / drop cases
    await page.evaluate(() => {
      if (window.__voiceTest) {
        window.__voiceTest.rejectMicWith = null;
      }
    });

    // 2. Limit reached (4429 voice_limit_reached)
    let wsCase = "limit";
    await page.routeWebSocket("**/v1/chat/sessions/current/voice", (ws) => {
      if (wsCase === "limit") {
        ws.send(JSON.stringify({ type: "error", code: "voice_limit_reached", message: "raw" }));
        void ws.close({ code: 4429, reason: "limit" });
        return;
      }
      if (wsCase === "busy") {
        ws.send(JSON.stringify({ type: "error", code: "voice_busy", message: "raw" }));
        void ws.close({ code: 4503, reason: "busy" });
        return;
      }
      // Dropped connection after spoken yes
      ws.send(JSON.stringify({ type: "ready", max_seconds: 600 }));
      ws.send(
        JSON.stringify({
          type: "proposal",
          summary: {
            pending_action_id: "pa-drop-e2e",
            action_type: "book",
            readback: "Book Follow-up Visit on Tue Dec 1, 10:00 AM.",
            expires_at: "2026-12-01T16:15:00Z",
          },
        })
      );
      ws.send(JSON.stringify({ type: "caller_caption", text: "Yes", final: true }));
      setTimeout(() => {
        void ws.close({ code: 1012, reason: "restart" });
      }, 100);
    });

    await startVoiceBtn.click();
    await expect(errorBanner).toContainText(
      "Today's voice limit has been reached. Please type instead."
    );

    // 3. Busy (4503 voice_busy)
    wsCase = "busy";
    await startVoiceBtn.click();
    await expect(errorBanner).toContainText(
      "All voice lines are busy. Please type instead, or try again in a few minutes."
    );

    // 4. Dropped connection after spoken yes (1012 -> connection_lost + spoken-yes warning)
    wsCase = "drop";
    await startVoiceBtn.click();
    await expect(errorBanner).toContainText("The call was interrupted. You can call again or type.");
    await expect(errorBanner).toContainText(
      "If you had just confirmed a change, ask in the chat before booking again."
    );
  });

  test("with voice disabled via /v1/voice/config, widget DOM matches the text chat with no microphone button (AC 7)", async ({
    page,
  }) => {
    await page.route("**/v1/voice/config", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ enabled: false }),
      });
    });

    await page.goto("/");
    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);

    await expect(widget.locator('[data-testid="chat-input"]')).toBeEnabled();
    await expect(widget.locator('[data-testid="start-voice-btn"]')).toHaveCount(0);
    await expect(widget.locator("riverbend-voice-call-view")).toHaveCount(0);
    const composerChildTags = await widget.locator("form.composer").evaluate((form) =>
      Array.from(form.children).map((el) => `${el.tagName.toLowerCase()}.${el.className}`)
    );
    expect(composerChildTags).toEqual(["label.composer-label", "button.send-btn"]);
    await expect(widget.locator('[data-testid="chat-log"]')).toHaveAttribute("role", "log");
    await expect(widget.locator('[data-testid="chat-log"]')).toHaveAttribute("aria-live", "polite");

    await assertNoAxeViolations(page, "voice disabled DOM check");
  });

  test("renders Start voice call as a phone icon in the widget header, disabled during a call, with unchanged composer and text-chat header when disabled", async ({
    page,
  }) => {
    await installVoiceTestHarness(page);
    await page.goto("/");

    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);

    const headerActions = widget.locator("header.widget-header .header-actions");
    const headerChildTags = await headerActions.evaluate((el) =>
      Array.from(el.children).map((c) => `${c.tagName.toLowerCase()}.${c.className}`)
    );
    expect(headerChildTags).toEqual(["button.voice-start-btn", "button.end-chat-btn"]);

    const composerChildTags = await widget.locator("form.composer").evaluate((form) =>
      Array.from(form.children).map((el) => `${el.tagName.toLowerCase()}.${el.className}`)
    );
    expect(composerChildTags).toEqual(["label.composer-label", "button.send-btn"]);

    const startVoiceBtn = headerActions.locator('[data-testid="start-voice-btn"]');
    await expect(startVoiceBtn).toHaveAttribute("aria-label", "Start voice call");
    await expect(startVoiceBtn).toHaveAttribute("title", "Start voice call");
    await expect(startVoiceBtn.locator('svg[data-icon="phone"]')).toHaveCount(1);
    await expect(startVoiceBtn.locator("svg rect")).toHaveCount(0);

    const box = await startVoiceBtn.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.width).toBeGreaterThanOrEqual(44);
    expect(box!.height).toBeGreaterThanOrEqual(44);

    await assertNoAxeViolations(page, "header phone button before call");

    // During a call, the header button stays visible but disabled, then re-enables and regains focus after
    await startVoiceBtn.click();
    const callView = widget.locator("riverbend-voice-call-view");
    await expect(callView).toBeVisible();
    await expect(startVoiceBtn).toBeVisible();
    await expect(startVoiceBtn).toBeDisabled();
    await assertNoAxeViolations(page, "header phone button during call");

    await callView.locator('[data-testid="voice-end-btn"]').click();
    await expect(callView).toBeHidden();
    await expect(startVoiceBtn).toBeEnabled();
    await expect(startVoiceBtn).toBeFocused();

    // With voice disabled, header-actions matches the text chat (End chat only)
    await page.route("**/v1/voice/config", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ enabled: false }),
      });
    });
    await page.reload();
    await unlockAccessCodeIfRequired(page, widget);
    const disabledHeaderTags = await headerActions.evaluate((el) =>
      Array.from(el.children).map((c) => `${c.tagName.toLowerCase()}.${c.className}`)
    );
    expect(disabledHeaderTags).toEqual(["button.end-chat-btn"]);
  });
});
