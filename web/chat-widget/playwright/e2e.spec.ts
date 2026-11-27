import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";

const WCAG_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];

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
    const unexpected401s: string[] = [];
    page.on("response", (res) => {
      if (res.status() === 401 && !res.url().endsWith("/v1/chat/sessions/current/history")) {
        unexpected401s.push(`${String(res.status())} ${res.url()}`);
      }
    });
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        // Initial unauthenticated GET /history probe returns 401 before POST /sessions creates cookie.
        if (msg.text().includes("401 (Unauthorized)")) {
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

    // Zero console, CSP, or unexpected 401 errors
    expect(consoleErrors).toEqual([]);
    expect(unexpected401s).toEqual([]);
  });

  test("completes booking, confirm, reschedule, cancel, and End Chat flows via keyboard only with zero axe-core violations", async ({
    page,
  }) => {
    const consoleErrors: string[] = [];
    const unexpected401s: string[] = [];
    page.on("response", (res) => {
      if (res.status() === 401 && !res.url().endsWith("/v1/chat/sessions/current/history")) {
        unexpected401s.push(`${String(res.status())} ${res.url()}`);
      }
    });
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        // Initial unauthenticated GET /history probe returns 401 before POST /sessions creates cookie.
        if (msg.text().includes("401 (Unauthorized)")) {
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

    // Press Enter on focused Start new chat button -> fresh active session
    await page.keyboard.press("Enter");
    await expect(chatInput).toBeEnabled();
    await expect(widget.locator('[data-testid="welcome-card"]')).toBeVisible();

    expect(consoleErrors).toEqual([]);
    expect(unexpected401s).toEqual([]);
  });

  test("renders degraded-mode banner and absorbs 409 turn_in_progress cleanly in browser", async ({
    page,
  }) => {
    await page.goto("/");
    const widget = page.locator("riverbend-chat-widget");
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
});

