import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";

const WCAG_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];
const E2E_ACCESS_CODE = process.env.E2E_ACCESS_CODE ?? "";

function normalizeCodeForCheck(raw: string): string {
  return raw.split(/[\s-]/).join("").toUpperCase();
}

async function assertAccessCodeAbsentFromBrowserStorage(page: Page, rawCode: string): Promise<void> {
  if (!rawCode) {
    return;
  }
  const normalized = normalizeCodeForCheck(rawCode);
  expect(page.url()).not.toContain(rawCode);
  expect(page.url().toUpperCase()).not.toContain(normalized);

  const storageDump = await page.evaluate(() => ({
    local: JSON.stringify(Object.entries(window.localStorage)),
    session: JSON.stringify(Object.entries(window.sessionStorage)),
  }));
  expect(storageDump.local).not.toContain(rawCode);
  expect(storageDump.local.toUpperCase()).not.toContain(normalized);
  expect(storageDump.session).not.toContain(rawCode);
  expect(storageDump.session.toUpperCase()).not.toContain(normalized);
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

async function tabUntilFocused(
  page: Page,
  target: Locator,
  options: { reverse?: boolean; maxTabs?: number } = {}
): Promise<void> {
  const maxTabs = options.maxTabs ?? 40;
  const key = options.reverse ? "Shift+Tab" : "Tab";

  for (let i = 0; i < maxTabs; i += 1) {
    const isFocused = await target.evaluate((el) => {
      const root = el.getRootNode();
      if (root instanceof ShadowRoot) {
        return root.activeElement === el;
      }
      return document.activeElement === el;
    });
    if (isFocused) {
      return;
    }
    await page.keyboard.press(key);
  }
  throw new Error(`Could not reach target element via keyboard ${key} within ${String(maxTabs)} presses.`);
}

test.describe("Riverbend Chat Widget — Full-Stack E2E & WCAG 2.2 AA", () => {
  test("embeds cleanly in a plain host HTML page with hostile CSS and zero Shadow DOM leakage", async ({
    page,
  }) => {
    const consoleErrors: string[] = [];
    const unexpectedErrors: string[] = [];
    page.on("response", (res) => {
      if (res.status() === 401 && !res.url().endsWith("/v1/chat/sessions/current/history")) {
        unexpectedErrors.push(`${String(res.status())} ${res.url()}`);
      }
      if (res.status() === 403 && !res.url().endsWith("/v1/chat/sessions")) {
        unexpectedErrors.push(`${String(res.status())} ${res.url()}`);
      }
    });
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        // Initial unauthenticated GET /history probe returns 401; access-code probe returns 403.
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

    const response = await page.goto("/widget/embed-test.html");
    expect(response?.status()).toBe(200);
    const cspHeader = response?.headers()["content-security-policy"] ?? "";
    expect(cspHeader).toContain("style-src 'self'");
    expect(cspHeader).not.toContain("'unsafe-inline'");

    // Source maps must not be served from the production runtime image
    const mapResp = await page.request.get("/widget/riverbend-chat-widget.js.map");
    expect(mapResp.status()).toBe(404);

    const widget = page.locator("riverbend-chat-widget");
    await expect(widget).toBeVisible();
    await unlockAccessCodeIfRequired(page, widget);

    const chatInput = widget.locator('[data-testid="chat-input"]');
    const sendBtn = widget.locator('[data-testid="send-btn"]');
    const widgetHeading = widget.locator(".widget-heading");
    await expect(chatInput).toBeVisible();

    // Verify hostile CSS DOES apply to host page elements
    const hostBtnStyles = await page
      .locator('[data-testid="host-button"]')
      .evaluate((el) => {
        const cs = getComputedStyle(el);
        return {
          backgroundColor: cs.backgroundColor,
          fontSize: cs.fontSize,
          color: cs.color,
        };
      });
    expect(hostBtnStyles.backgroundColor).toBe("rgb(255, 255, 0)");
    expect(hostBtnStyles.fontSize).toBe("48px");
    expect(hostBtnStyles.color).toBe("rgb(255, 0, 0)");

    // Verify hostile host CSS does NOT leak into Shadow DOM
    const shadowStyles = await Promise.all([
      chatInput.evaluate((el) => getComputedStyle(el).display),
      sendBtn.evaluate((el) => {
        const cs = getComputedStyle(el);
        return { backgroundColor: cs.backgroundColor, fontSize: cs.fontSize };
      }),
      widgetHeading.evaluate((el) => {
        const cs = getComputedStyle(el);
        return { color: cs.color, letterSpacing: cs.letterSpacing };
      }),
    ]);

    expect(shadowStyles[0]).not.toBe("none");
    expect(shadowStyles[1].backgroundColor).not.toBe("rgb(255, 255, 0)");
    expect(shadowStyles[1].fontSize).not.toBe("48px");
    expect(shadowStyles[2].color).not.toBe("rgb(255, 0, 0)");
    expect(shadowStyles[2].letterSpacing).not.toBe("6px");

    // Zero console, CSP, or unexpected 401/403 errors
    expect(consoleErrors).toEqual([]);
    expect(unexpectedErrors).toEqual([]);
  });

  test("enforces shared access code gate (wrong code, valid code, End chat re-prompt, zero storage, zero axe violations)", async ({
    page,
  }) => {
    if (process.env.CI && !E2E_ACCESS_CODE) {
      throw new Error("E2E_ACCESS_CODE must be set in CI to run shared access code gate tests.");
    }
    test.skip(!E2E_ACCESS_CODE, "E2E_ACCESS_CODE not set: access-code gate flows skipped");

    const consoleErrors: string[] = [];
    const unexpectedErrors: string[] = [];
    page.on("response", (res) => {
      if (res.status() === 401 && !res.url().endsWith("/v1/chat/sessions/current/history")) {
        unexpectedErrors.push(`${String(res.status())} ${res.url()}`);
      }
      if (res.status() === 403 && !res.url().endsWith("/v1/chat/sessions")) {
        unexpectedErrors.push(`${String(res.status())} ${res.url()}`);
      }
    });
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

    await page.goto("/");
    const widget = page.locator("riverbend-chat-widget");
    const accessScreen = widget.locator('[data-testid="access-code-screen"]');
    const accessInput = widget.locator('[data-testid="access-code-input"]');
    const chatInput = widget.locator('[data-testid="chat-input"]');

    await expect(accessScreen).toBeVisible();
    await expect(widget.locator('[data-testid="error-banner"]')).toBeHidden();
    // Initial page load must NOT steal focus into the embedded widget
    const focusedInsideWidget = await widget.evaluate(
      (el) => el.shadowRoot?.activeElement !== null
    );
    expect(focusedInsideWidget).toBe(false);
    await assertNoAxeViolations(page, "access-code screen initial state");

    // Keyboard Tab into input, submit wrong code -> inline role="alert" error linked via aria-describedby
    await tabUntilFocused(page, accessInput);
    await page.keyboard.type("WRONG-CODE-9999-0000");
    await page.keyboard.press("Enter");

    const accessError = widget.locator('[data-testid="access-code-error"]');
    await expect(accessError).toBeVisible();
    await expect(accessError).toHaveAttribute("role", "alert");
    const describedBy = (await accessInput.getAttribute("aria-describedby")) ?? "";
    expect(describedBy).toContain("riverbend-access-code-error");
    // Typed code stays in input for easy correction; focus returns to input
    await expect(accessInput).toHaveValue("WRONG-CODE-9999-0000");
    await assertNoAxeViolations(page, "access-code screen error state");

    // Select all and replace via keyboard with valid normalised code -> opens chat
    await page.keyboard.press("ControlOrMeta+a");
    await page.keyboard.type(E2E_ACCESS_CODE.toLowerCase());
    await page.keyboard.press("Enter");
    await expect(accessScreen).toBeHidden();
    await expect(chatInput).toBeEnabled();
    await assertAccessCodeAbsentFromBrowserStorage(page, E2E_ACCESS_CODE);

    // End chat -> Start new chat -> access code asked again with focus moved to input (user action)
    const endChatBtn = widget.locator('[data-testid="end-chat-btn"]');
    await tabUntilFocused(page, endChatBtn, { reverse: true });
    await page.keyboard.press("Enter");
    const confirmEndBtn = widget.locator('[data-testid="confirm-end-chat-btn"]');
    await tabUntilFocused(page, confirmEndBtn);
    await page.keyboard.press("Enter");
    await expect(widget.locator('[data-testid="start-new-chat-btn"]')).toBeVisible();
    await page.keyboard.press("Enter");

    await expect(accessScreen).toBeVisible();
    await expect(widget.locator('[data-testid="error-banner"]')).toBeHidden();
    const inputFocusedAfterUserAction = await accessInput.evaluate(
      (el) => (el.getRootNode() as ShadowRoot).activeElement === el
    );
    expect(inputFocusedAfterUserAction).toBe(true);

    // Re-enter valid code -> fresh chat opens, zero storage leakage
    await page.keyboard.type(E2E_ACCESS_CODE);
    await page.keyboard.press("Enter");
    await expect(chatInput).toBeEnabled();
    await expect(widget.locator('[data-testid="welcome-card"]')).toBeVisible();
    await assertAccessCodeAbsentFromBrowserStorage(page, E2E_ACCESS_CODE);

    expect(consoleErrors).toEqual([]);
    expect(unexpectedErrors).toEqual([]);
  });

  test("completes booking, confirm, reschedule, cancel, and End Chat flows via keyboard only with zero axe-core violations", async ({
    page,
  }) => {
    const consoleErrors: string[] = [];
    const unexpectedErrors: string[] = [];
    page.on("response", (res) => {
      if (res.status() === 401 && !res.url().endsWith("/v1/chat/sessions/current/history")) {
        unexpectedErrors.push(`${String(res.status())} ${res.url()}`);
      }
      if (res.status() === 403 && !res.url().endsWith("/v1/chat/sessions")) {
        unexpectedErrors.push(`${String(res.status())} ${res.url()}`);
      }
    });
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

    await page.goto("/");
    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);
    const chatInput = widget.locator('[data-testid="chat-input"]');
    await expect(chatInput).toBeEnabled();

    // Audit 1: initial loaded page + widget
    await assertNoAxeViolations(page, "initial welcome state");

    // --- FLOW 1: BOOKING (keyboard-only) ---
    await tabUntilFocused(page, chatInput);
    await page.keyboard.type("I want to book a Follow-up Visit");
    await page.keyboard.press("Enter");

    const firstSlotsGroup = widget.locator('[data-testid="slots-group"]').last();
    const firstSlotCard = firstSlotsGroup.locator('[data-testid="slot-card"]').first();
    await expect(firstSlotCard).toBeVisible();
    await expect(firstSlotCard).not.toContainText("slot:v1:");

    // Audit 2: slot cards rendered from `slots` SSE event
    await assertNoAxeViolations(page, "slots card state");

    // Keyboard select first slot card
    await tabUntilFocused(page, firstSlotCard, { reverse: true });
    await page.keyboard.press("Enter");
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /name and date of birth/i
    );

    // Type patient name + DOB via keyboard
    await tabUntilFocused(page, chatInput);
    await page.keyboard.type("Jane Doe, 1990-05-15");
    await page.keyboard.press("Enter");

    const pendingCard = widget.locator('[data-testid="pending-action-card"]');
    await expect(pendingCard).toBeVisible();
    await expect(widget.locator('[data-testid="pending-readback"]')).toContainText(
      /Follow-up Visit/i
    );

    // Audit 3: pending action readback card with Confirm / Change buttons
    await assertNoAxeViolations(page, "pending booking readback state");

    // Focus moved to readback heading; Tab reaches Confirm button
    const confirmBtn = widget.locator('[data-testid="confirm-action-btn"]');
    await tabUntilFocused(page, confirmBtn);
    await page.keyboard.press("Enter");

    const outcomeCard = widget.locator('[data-testid="outcome-card"]').last();
    await expect(outcomeCard).toBeVisible();
    const codeLocator = outcomeCard.locator('[data-testid="confirmation-code"]');
    const confirmationCode = (await codeLocator.textContent())?.trim() ?? "";
    expect(confirmationCode).toMatch(/^[0-9A-HJKMNP-TV-Z]{8}$/);

    // Audit 4: booking confirmation card + Copy confirmation code button
    await assertNoAxeViolations(page, "booking outcome card state");

    // Keyboard activate Copy confirmation code button
    const copyBtn = outcomeCard.locator('[data-testid="copy-code-btn"]');
    await tabUntilFocused(page, copyBtn, { reverse: true });
    await page.keyboard.press("Enter");
    await expect(copyBtn).toHaveText("Copied!");
    const clipboardText = await page.evaluate(() => navigator.clipboard.readText());
    expect(clipboardText).toBe(confirmationCode);

    // Reload page -> verify active session restores masked history (DOB & code masked)
    await page.reload();
    await expect(chatInput).toBeEnabled();
    const logTextAfterReload = await widget.locator('[data-testid="chat-log"]').textContent();
    expect(logTextAfterReload).toContain("[DOB redacted]");
    expect(logTextAfterReload).not.toContain("1990-05-15");
    expect(logTextAfterReload).toContain(`****-${confirmationCode.slice(-4)}`);
    expect(logTextAfterReload).not.toContain(confirmationCode);

    // --- FLOW 2: CONFIRM ATTENDANCE (keyboard-only) ---
    await tabUntilFocused(page, chatInput);
    await page.keyboard.type(`Please confirm my appointment ${confirmationCode}`);
    await page.keyboard.press("Enter");

    await expect(pendingCard).toBeVisible();
    await tabUntilFocused(page, confirmBtn);
    await page.keyboard.press("Enter");
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /Confirmed attendance/i
    );

    // --- FLOW 3: RESCHEDULE SAME-TYPE (keyboard-only) ---
    await tabUntilFocused(page, chatInput);
    await page.keyboard.type(`I need to reschedule my appointment ${confirmationCode}`);
    await page.keyboard.press("Enter");

    const rescheduleSlotsGroup = widget.locator('[data-testid="slots-group"]').last();
    const secondRescheduleSlot = rescheduleSlotsGroup.locator('[data-testid="slot-card"]').nth(1);
    await expect(secondRescheduleSlot).toBeVisible();

    await tabUntilFocused(page, secondRescheduleSlot, { reverse: true });
    await page.keyboard.press("Enter");

    await expect(pendingCard).toBeVisible();
    // Original Tue Dec 1 10:00 AM slot is < 24h from frozen clock (Dec 1 09:00), so 24h advisory appears.
    await expect(widget.locator('[data-testid="pending-advisory"]')).toContainText(/24 hours/i);
    await tabUntilFocused(page, confirmBtn);
    await page.keyboard.press("Enter");
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      `Your confirmation code remains ${confirmationCode}`
    );

    // --- FLOW 4: DECLINE ("Change") THEN CANCEL (keyboard-only) ---
    await tabUntilFocused(page, chatInput);
    await page.keyboard.type(`Please cancel my appointment ${confirmationCode}`);
    await page.keyboard.press("Enter");

    await expect(pendingCard).toBeVisible();
    // Rescheduled Wed Dec 2 12:15 PM slot is > 24h away, so no 24-hour advisory banner is shown.
    await expect(widget.locator('[data-testid="pending-advisory"]')).toBeHidden();
    const changeBtn = widget.locator('[data-testid="decline-action-btn"]');
    await tabUntilFocused(page, changeBtn);
    await page.keyboard.press("Enter");

    await expect(pendingCard).toBeHidden();
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /not made that change/i
    );

    // Focus returned to chat input after Decline; cancel without re-entering code (already verified)
    await tabUntilFocused(page, chatInput);
    await page.keyboard.type("Cancel my appointment");
    await page.keyboard.press("Enter");

    await expect(pendingCard).toBeVisible();
    await tabUntilFocused(page, confirmBtn);
    await page.keyboard.press("Enter");
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /Cancelled:/i
    );

    // --- FLOW 5: END CHAT WITH SAVE-YOUR-CODE REMINDER (keyboard-only) ---
    const endChatBtn = widget.locator('[data-testid="end-chat-btn"]');
    await tabUntilFocused(page, endChatBtn, { reverse: true });
    await page.keyboard.press("Enter");

    const endDialog = widget.locator('[data-testid="end-chat-dialog"]');
    await expect(endDialog).toBeVisible();
    await expect(endDialog).toContainText(/confirmation code/i);

    // Audit 5: End Chat confirmation dialog open
    await assertNoAxeViolations(page, "End Chat confirmation dialog");

    // Escape closes dialog and returns focus to End chat button
    await page.keyboard.press("Escape");
    await expect(endDialog).toBeHidden();

    // Re-open with Enter, Tab to "End chat now", press Enter
    await page.keyboard.press("Enter");
    await expect(endDialog).toBeVisible();
    const confirmEndBtn = widget.locator('[data-testid="confirm-end-chat-btn"]');
    await tabUntilFocused(page, confirmEndBtn);
    await page.keyboard.press("Enter");

    await expect(widget.locator('[data-testid="session-closed-card"]')).toContainText(/Chat Ended/i);
    const startNewBtn = widget.locator('[data-testid="start-new-chat-btn"]');
    await expect(startNewBtn).toBeVisible();

    // Press Enter on focused Start new chat button -> unlock if gate is on, then fresh chat
    await page.keyboard.press("Enter");
    await unlockAccessCodeIfRequired(page, widget);
    await expect(chatInput).toBeEnabled();
    await expect(widget.locator('[data-testid="welcome-card"]')).toBeVisible();

    expect(consoleErrors).toEqual([]);
    expect(unexpectedErrors).toEqual([]);
  });

  test("renders degraded-mode banner and absorbs 409 turn_in_progress cleanly in browser", async ({
    page,
  }) => {
    await page.goto("/");
    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);
    const chatInput = widget.locator('[data-testid="chat-input"]');
    await expect(chatInput).toBeEnabled();

    let callCount = 0;
    await page.route("**/v1/chat/sessions/current/messages", async (route) => {
      callCount += 1;
      if (callCount === 1) {
        await route.fulfill({
          status: 200,
          contentType: "text/event-stream",
          body:
            'event: token\ndata: {"text":"Office hours are Mon-Fri 8:00 AM - 5:00 PM."}\n\n' +
            'event: done\ndata: {"degraded":true,"banner":"Online scheduling is temporarily unavailable. Please call (303) 555-0142."}\n\n',
        });
        return;
      }
      await route.fulfill({
        status: 409,
        contentType: "application/problem+json",
        body: JSON.stringify({
          code: "turn_in_progress",
          detail: "Another message is currently being processed for this session.",
        }),
      });
    });

    await tabUntilFocused(page, chatInput);
    await page.keyboard.type("What are your hours?");
    await page.keyboard.press("Enter");

    const degradedBanner = widget.locator('[data-testid="degraded-banner"]');
    await expect(degradedBanner).toBeVisible();
    await expect(degradedBanner).toContainText("(303) 555-0142");
    await assertNoAxeViolations(page, "degraded-mode banner state");

    await tabUntilFocused(page, chatInput);
    await page.keyboard.type("Concurrent message");
    await page.keyboard.press("Enter");

    await expect(widget.locator('[data-testid="error-banner"]')).toBeHidden();
    await expect(chatInput).toHaveValue("Concurrent message");
    await expect(widget.locator('[data-testid="chat-log"]')).not.toContainText(
      "Concurrent message"
    );
  });

  test("renders supported Markdown (bold, list, code) in assistant bubbles and keeps user bubbles plain", async ({
    page,
  }) => {
    await page.goto("/");
    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);
    const chatInput = widget.locator('[data-testid="chat-input"]');
    await expect(chatInput).toBeEnabled();

    await page.route("**/v1/chat/sessions/current/messages", async (route) => {
      const chunks = [
        "I found your appointment:\n\n",
        "- **Type:** Follow-up Visit\n",
        "- **Confirmation Code:** `P5BZN0H5`\n\n",
        "1. Review the details\n",
        "2. Click **Confirm**",
      ];
      const body =
        chunks.map((text) => `event: token\ndata: ${JSON.stringify({ text })}\n\n`).join("") +
        'event: done\ndata: {"degraded":false}\n\n';
      await route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        body,
      });
    });

    await tabUntilFocused(page, chatInput);
    await page.keyboard.type("Check **my** `P5BZN0H5` visit");
    await page.keyboard.press("Enter");

    const userBubble = widget.locator('[data-testid="message-user"] .message-bubble').last();
    await expect(userBubble).toContainText("Check **my** `P5BZN0H5` visit");
    await expect(userBubble.locator("strong")).toHaveCount(0);
    await expect(userBubble.locator("code")).toHaveCount(0);

    const astBubble = widget.locator('[data-testid="message-assistant"] .message-bubble').last();
    await expect(astBubble.locator("strong").first()).toHaveText("Type:");
    await expect(astBubble.locator("ul > li")).toHaveCount(2);
    await expect(astBubble.locator("ol > li")).toHaveCount(2);
    await expect(astBubble.locator("code")).toHaveText("P5BZN0H5");
    await expect(astBubble).not.toContainText("**");
    await expect(astBubble).not.toContainText("`");

    await assertNoAxeViolations(page, "assistant Markdown formatting state");
  });

  test("removes the Confirm card after a typed side question and still commits when Confirm is clicked immediately", async ({
    page,
  }) => {
    await page.goto("/");
    const widget = page.locator("riverbend-chat-widget");
    await unlockAccessCodeIfRequired(page, widget);
    const chatInput = widget.locator('[data-testid="chat-input"]');
    await expect(chatInput).toBeEnabled();

    // 1. Trigger a proposal card
    await chatInput.fill("I want to book a Follow-up Visit");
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

    await chatInput.fill("Alex Rivera, 1991-04-20");
    await page.keyboard.press("Enter");
    const pendingCard = widget.locator('[data-testid="pending-action-card"]');
    await expect(pendingCard).toBeVisible();

    // 2. Ask an unrelated side question -> server clears pending action and widget removes card
    await chatInput.fill("Is parking free?");
    await page.keyboard.press("Enter");
    await expect(pendingCard).toBeHidden();
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /parking/i
    );

    // Reloading confirms /history does not bring the cleared Confirm card back
    await page.reload();
    await expect(chatInput).toBeEnabled();
    await expect(widget.locator('[data-testid="pending-action-card"]')).toBeHidden();

    // 3. Propose again and click Confirm immediately -> still books cleanly
    await chatInput.fill("I want to book a Follow-up Visit");
    await page.keyboard.press("Enter");
    const secondSlot = widget
      .locator('[data-testid="slots-group"]')
      .last()
      .locator('[data-testid="slot-card"]')
      .first();
    await expect(secondSlot).toBeVisible();
    await secondSlot.click();
    await expect(widget.locator('[data-testid="message-assistant"]').last()).toContainText(
      /name and date of birth/i
    );

    await chatInput.fill("Morgan Taylor, 1991-04-20");
    await page.keyboard.press("Enter");
    await expect(pendingCard).toBeVisible();

    await widget.locator('[data-testid="confirm-action-btn"]').click();
    await expect(pendingCard).toBeHidden();
    const outcomeCard = widget.locator('[data-testid="outcome-card"]').last();
    await expect(outcomeCard).toBeVisible();
    await assertNoAxeViolations(page, "stale pending card removal and immediate confirm state");
  });
});

