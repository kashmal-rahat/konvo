import { css } from "lit";

/*
 * Theme tokens: a host page can rebrand the widget by setting any --rb-* custom property on the
 * <riverbend-chat-widget> element (custom properties are not reset by `all: initial`).
 * Contrast notes (WCAG 2.2 AA): --rb-text-muted is ~6.4:1 on white; --rb-border-strong is
 * ~3.6:1 on white and is used for every interactive control boundary.
 */
export const widgetStyles = css`
  :host {
    /* Reset inheritable host-page CSS at the Shadow DOM boundary */
    all: initial;
    display: block;
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 16px;
    line-height: 1.5;
    color: #1f1f1d;
    box-sizing: border-box;
    width: 100%;
    max-width: 720px;
  }

  *,
  *::before,
  *::after {
    box-sizing: border-box;
  }

  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }

  .widget-shell {
    /* Reset inheritable CSS inside the shadow tree as well so even !important host rules cannot bleed in */
    all: initial;
    --_primary: var(--rb-primary, #0c447c);
    --_primary-hover: var(--rb-primary-hover, #093660);
    --_primary-contrast: var(--rb-primary-contrast, #ffffff);
    --_primary-tint: var(--rb-primary-tint, #e6f1fb);
    --_surface: var(--rb-surface, #ffffff);
    --_surface-muted: var(--rb-surface-muted, #f6f5f1);
    --_surface-sunken: var(--rb-surface-sunken, #efede6);
    --_text: var(--rb-text, #1f1f1d);
    --_text-muted: var(--rb-text-muted, #5f5e5a);
    --_border: var(--rb-border, #e4e2da);
    --_border-strong: var(--rb-border-strong, #888780);
    --_focus: var(--rb-focus, #1d4ed8);
    --_success-bg: var(--rb-success-bg, #e1f5ee);
    --_success-text: var(--rb-success-text, #085041);
    --_success-strong: var(--rb-success-strong, #0f6e56);
    --_warning-bg: var(--rb-warning-bg, #faeeda);
    --_warning-text: var(--rb-warning-text, #633806);
    --_danger: var(--rb-danger, #a32d2d);
    --_danger-bg: var(--rb-danger-bg, #fcebeb);
    --_danger-text: var(--rb-danger-text, #791f1f);
    --_radius-sm: var(--rb-radius-sm, 8px);
    --_radius: var(--rb-radius, 12px);
    --_radius-lg: var(--rb-radius-lg, 18px);
    --_mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;

    position: relative;
    display: flex;
    flex-direction: column;
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 16px;
    line-height: 1.5;
    letter-spacing: normal;
    color: var(--_text);
    background-color: var(--_surface);
    border: 1px solid var(--_border);
    border-radius: var(--_radius-lg);
    box-shadow: 0 8px 28px rgba(31, 31, 29, 0.08);
    overflow: hidden;
    min-height: 560px;
    max-height: 780px;
    width: 100%;
    box-sizing: border-box;
  }

  /* ---------- Header ---------- */

  .widget-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.875rem 1rem;
    background-color: var(--_surface);
    color: var(--_text);
    border-bottom: 1px solid var(--_border);
  }

  .header-brand {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    min-width: 0;
  }

  .brand-tile {
    flex-shrink: 0;
    width: 38px;
    height: 38px;
    border-radius: 11px;
    background-color: var(--_primary);
    color: var(--_primary-contrast);
    display: flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    font-size: 1.0625rem;
  }

  .header-title-group {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }

  .widget-heading {
    margin: 0;
    font-size: 1rem;
    font-weight: 650;
    line-height: 1.3;
    color: var(--_text);
  }

  .widget-subtext {
    margin: 0.125rem 0 0;
    font-size: 0.8125rem;
    color: var(--_text-muted);
    display: flex;
    align-items: center;
    gap: 0.375rem;
  }

  .status-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background-color: var(--_success-strong);
    flex-shrink: 0;
  }

  .header-actions {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    flex-shrink: 0;
  }

  /* ---------- Shared controls ---------- */

  button {
    font-family: inherit;
    font-size: 0.9375rem;
    line-height: 1.3;
    cursor: pointer;
    border-radius: var(--_radius-sm);
    transition:
      background-color 0.15s ease,
      border-color 0.15s ease,
      color 0.15s ease,
      transform 0.1s ease;
  }

  button:active:not(:disabled) {
    transform: scale(0.98);
  }

  button:focus-visible,
  input:focus-visible,
  textarea:focus-visible,
  .chat-log:focus-visible,
  [tabindex="-1"]:focus-visible {
    outline: 3px solid var(--_focus);
    outline-offset: 2px;
  }

  .chat-log:focus-visible {
    outline-offset: -3px;
  }

  button:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  .icon {
    width: 1.125rem;
    height: 1.125rem;
    flex-shrink: 0;
    stroke: currentColor;
    fill: none;
    stroke-width: 2;
    stroke-linecap: round;
    stroke-linejoin: round;
  }

  .end-chat-btn {
    min-height: 44px;
    padding: 0.5rem 1rem;
    background-color: var(--_surface-sunken);
    color: var(--_text);
    border: 1px solid transparent;
    border-radius: 999px;
    font-size: 0.875rem;
    font-weight: 600;
  }

  .end-chat-btn:hover:not(:disabled) {
    background-color: var(--_border);
  }

  .primary-btn {
    min-height: 44px;
    padding: 0.5rem 1.25rem;
    background-color: var(--_primary);
    color: var(--_primary-contrast);
    border: 1px solid var(--_primary);
    border-radius: 999px;
    font-weight: 600;
  }

  .primary-btn:hover:not(:disabled) {
    background-color: var(--_primary-hover);
    border-color: var(--_primary-hover);
  }

  .secondary-btn {
    min-height: 44px;
    padding: 0.5rem 1.125rem;
    background-color: var(--_surface);
    color: var(--_text);
    border: 1px solid var(--_border-strong);
    border-radius: 999px;
    font-weight: 600;
  }

  .secondary-btn:hover:not(:disabled) {
    background-color: var(--_surface-muted);
  }

  .danger-btn {
    min-height: 44px;
    padding: 0.5rem 1.125rem;
    background-color: var(--_danger);
    color: #ffffff;
    border: 1px solid var(--_danger);
    border-radius: 999px;
    font-weight: 600;
  }

  .danger-btn:hover:not(:disabled) {
    background-color: var(--_danger-text);
  }

  /* ---------- Banners ---------- */

  .degraded-banner {
    padding: 0.75rem 1rem;
    background-color: var(--_warning-bg);
    color: var(--_warning-text);
    border-bottom: 1px solid var(--_border);
    font-size: 0.875rem;
    font-weight: 500;
  }

  .error-banner {
    padding: 0.625rem 1rem;
    background-color: var(--_danger-bg);
    color: var(--_danger-text);
    border-bottom: 1px solid var(--_border);
    font-size: 0.875rem;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
  }

  /* ---------- Conversation ---------- */

  .chat-log {
    flex: 1 1 auto;
    overflow-y: auto;
    padding: 1.25rem 1.125rem;
    display: flex;
    flex-direction: column;
    gap: 1rem;
    background-color: var(--_surface);
  }

  .message-row {
    display: flex;
    flex-direction: column;
    max-width: 88%;
    animation: rb-rise 0.18s ease-out both;
  }

  .message-row.user {
    align-self: flex-end;
    align-items: flex-end;
  }

  .message-row.assistant {
    align-self: flex-start;
    align-items: flex-start;
    max-width: 94%;
  }

  .message-bubble {
    word-break: break-word;
    font-size: 0.9375rem;
  }

  .message-row.user .message-bubble {
    white-space: pre-wrap;
    padding: 0.5rem 0.9rem;
    background-color: var(--_primary);
    color: var(--_primary-contrast);
    border-radius: 18px 18px 6px 18px;
  }

  /* Assistant text sits directly on the panel, without a bubble. */
  .message-row.assistant .message-bubble {
    white-space: normal;
    color: var(--_text);
    line-height: 1.6;
    padding: 0.125rem 0;
  }

  .message-row.assistant .message-bubble p {
    margin: 0;
  }

  .message-row.assistant .message-bubble p + p,
  .message-row.assistant .message-bubble p + ul,
  .message-row.assistant .message-bubble p + ol,
  .message-row.assistant .message-bubble ul + p,
  .message-row.assistant .message-bubble ol + p,
  .message-row.assistant .message-bubble ul + ol,
  .message-row.assistant .message-bubble ol + ul {
    margin-top: 0.625rem;
  }

  .message-row.assistant .message-bubble ul,
  .message-row.assistant .message-bubble ol {
    margin: 0;
    padding-left: 1.25rem;
  }

  .message-row.assistant .message-bubble li + li {
    margin-top: 0.25rem;
  }

  .message-row.assistant .message-bubble li::marker {
    color: var(--_text-muted);
  }

  .message-row.assistant .message-bubble strong {
    font-weight: 650;
  }

  .message-row.assistant .message-bubble code {
    font-family: var(--_mono);
    font-size: 0.875em;
    color: var(--_text);
    background-color: var(--_surface-sunken);
    border-radius: 6px;
    padding: 0.05rem 0.375rem;
  }

  .typing-indicator {
    display: flex;
    align-items: center;
    gap: 0.3rem;
    padding: 0 1.125rem 0.75rem;
    background-color: var(--_surface);
  }

  .typing-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background-color: var(--_text-muted);
    animation: rb-bounce 1.1s ease-in-out infinite;
  }

  .typing-dot:nth-child(2) {
    animation-delay: 0.15s;
  }

  .typing-dot:nth-child(3) {
    animation-delay: 0.3s;
  }

  /* ---------- Welcome screen ---------- */

  .welcome-card {
    display: flex;
    flex-direction: column;
    gap: 1.25rem;
    padding: 0.5rem 0.125rem 0;
    animation: rb-rise 0.2s ease-out both;
  }

  .welcome-greeting {
    margin: 0;
    font-size: 1.5rem;
    line-height: 1.25;
    font-weight: 650;
    color: var(--_text);
  }

  .welcome-greeting-sub {
    display: block;
    color: var(--_text-muted);
  }

  .quick-start {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }

  .quick-tile {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    width: 100%;
    min-height: 56px;
    padding: 0.625rem 0.75rem;
    text-align: left;
    background-color: var(--_surface);
    color: var(--_text);
    border: 1px solid var(--_border-strong);
    border-radius: 14px;
    font-weight: 500;
  }

  .quick-tile:hover:not(:disabled) {
    background-color: var(--_surface-muted);
  }

  .tile-icon {
    width: 34px;
    height: 34px;
    border-radius: 10px;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    background-color: var(--_primary-tint);
    color: var(--_primary);
  }

  .tile-label {
    flex: 1 1 auto;
  }

  .tile-chevron {
    color: var(--_text-muted);
  }

  .welcome-safety {
    margin: 0;
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
    font-size: 0.8125rem;
    color: var(--_text-muted);
  }

  .welcome-safety .icon {
    color: var(--_danger);
    margin-top: 0.1rem;
  }

  .welcome-safety strong {
    color: var(--_danger-text);
  }

  /* ---------- Slot pills ---------- */

  .slots-group {
    margin-top: 0.75rem;
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
    width: 100%;
  }

  .slot-days {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
  }

  .slot-days.compact {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(8rem, 1fr));
    gap: 0.625rem 0.5rem;
  }

  .slot-day {
    display: flex;
    flex-direction: column;
    gap: 0.375rem;
  }

  .slot-days.compact .slot-card {
    width: 100%;
  }

  .slot-day-heading {
    margin: 0;
    font-size: 0.8125rem;
    font-weight: 600;
    color: var(--_text-muted);
    display: flex;
    align-items: center;
    gap: 0.375rem;
  }

  .slot-day-heading .icon {
    width: 0.95rem;
    height: 0.95rem;
  }

  .slot-pills {
    display: flex;
    flex-wrap: wrap;
    gap: 0.375rem;
  }

  .slot-card {
    min-height: 44px;
    min-width: 5.5rem;
    padding: 0.375rem 0.875rem;
    background-color: var(--_surface);
    color: var(--_text);
    border: 1px solid var(--_border-strong);
    border-radius: 999px;
    font-size: 0.875rem;
    font-weight: 500;
    font-variant-numeric: tabular-nums;
  }

  .slot-card:hover:not(:disabled) {
    background-color: var(--_primary-tint);
    border-color: var(--_primary);
  }

  .slot-card[aria-pressed="true"] {
    background-color: var(--_primary);
    border-color: var(--_primary);
    color: var(--_primary-contrast);
  }

  .slot-card[aria-pressed="true"]:disabled {
    opacity: 1;
  }

  .more-times-btn {
    min-height: 44px;
    padding: 0.375rem 0.625rem;
    background: none;
    border: 1px solid transparent;
    color: var(--_primary);
    font-size: 0.875rem;
    font-weight: 600;
    text-decoration: underline;
    text-underline-offset: 3px;
  }

  .more-times-btn:hover:not(:disabled) {
    background-color: var(--_primary-tint);
  }

  /* ---------- Outcome and handoff cards ---------- */

  .outcome-card {
    margin-top: 0.75rem;
    width: 100%;
    background-color: var(--_success-bg);
    border-radius: 16px;
    padding: 0.875rem 1rem;
    color: var(--_success-text);
    animation: rb-rise 0.2s ease-out both;
  }

  .outcome-title {
    margin: 0;
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-weight: 650;
  }

  .outcome-check {
    width: 26px;
    height: 26px;
    border-radius: 50%;
    background-color: var(--_success-strong);
    color: #ffffff;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }

  .outcome-check .icon {
    width: 0.95rem;
    height: 0.95rem;
    stroke-width: 3;
  }

  .outcome-label {
    margin: 0.625rem 0 0;
    font-size: 0.8125rem;
  }

  .outcome-code-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    margin-top: 0.25rem;
  }

  .confirmation-code {
    font-family: var(--_mono);
    font-size: 1.375rem;
    font-weight: 700;
    letter-spacing: 0.1em;
    color: var(--_success-text);
  }

  .copy-code-btn {
    min-height: 44px;
    padding: 0.5rem 1rem;
    background-color: var(--_surface);
    color: var(--_success-text);
    border: 1px solid var(--_success-strong);
    border-radius: 999px;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    gap: 0.375rem;
  }

  .copy-code-btn:hover:not(:disabled) {
    background-color: #f3fbf8;
  }

  .outcome-hint {
    margin: 0.5rem 0 0;
    font-size: 0.8125rem;
    color: var(--_success-text);
  }

  .handoff-card {
    margin-top: 0.75rem;
    width: 100%;
    background-color: var(--_surface-muted);
    border-radius: 16px;
    padding: 0.875rem 1rem;
    color: var(--_text);
    font-size: 0.875rem;
  }

  .handoff-card p {
    margin: 0.25rem 0 0;
  }

  .handoff-card p:first-child {
    margin-top: 0;
    font-weight: 650;
  }

  /* ---------- Confirm (pending action) card ---------- */

  .pending-card {
    margin: 0 1rem 0.75rem;
    padding: 1rem;
    background-color: var(--_surface-muted);
    border: 1px solid var(--_border);
    border-radius: 18px;
    animation: rb-rise 0.2s ease-out both;
  }

  .pending-eyebrow {
    margin: 0;
    font-size: 0.75rem;
    font-weight: 600;
    color: var(--_text-muted);
  }

  .pending-heading {
    margin: 0.125rem 0 0.625rem;
    font-size: 1.0625rem;
    font-weight: 650;
    color: var(--_text);
  }

  .pending-readback {
    margin: 0;
    padding: 0.75rem 0.875rem;
    background-color: var(--_surface);
    border-radius: var(--_radius);
    font-size: 0.9375rem;
    color: var(--_text);
  }

  .pending-advisory {
    margin: 0.625rem 0 0;
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
    padding: 0.5rem 0.75rem;
    background-color: var(--_warning-bg);
    color: var(--_warning-text);
    border-radius: var(--_radius-sm);
    font-size: 0.8125rem;
  }

  .pending-advisory .icon {
    width: 1rem;
    height: 1rem;
    margin-top: 0.1rem;
  }

  .pending-actions {
    margin-top: 0.875rem;
    display: flex;
    gap: 0.5rem;
  }

  .pending-actions > button {
    flex: 1 1 0;
  }

  /* ---------- Composer ---------- */

  .composer {
    display: flex;
    align-items: flex-end;
    gap: 0.5rem;
    padding: 0.75rem 1rem 1rem;
    background-color: var(--_surface);
    border-top: 1px solid var(--_border);
  }

  .composer-label {
    flex: 1 1 auto;
    display: flex;
    flex-direction: column;
  }

  .composer-input {
    width: 100%;
    min-height: 46px;
    max-height: 140px;
    field-sizing: content;
    padding: 0.7rem 1rem;
    border: 1px solid var(--_border-strong);
    border-radius: 23px;
    font-family: inherit;
    font-size: 0.9375rem;
    line-height: 1.4;
    color: var(--_text);
    background-color: var(--_surface-muted);
    resize: none;
  }

  .composer-input:focus-visible {
    background-color: var(--_surface);
    outline-offset: 1px;
  }

  .composer-input::placeholder {
    color: var(--_text-muted);
  }

  .send-btn {
    width: 46px;
    height: 46px;
    min-height: 46px;
    padding: 0;
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border-radius: 50%;
    background-color: var(--_primary);
    color: var(--_primary-contrast);
    border: 1px solid var(--_primary);
  }

  .send-btn:hover:not(:disabled) {
    background-color: var(--_primary-hover);
  }

  .send-btn .icon {
    width: 1.25rem;
    height: 1.25rem;
    stroke-width: 2.25;
  }

  /* ---------- Session state and access code ---------- */

  .state-card {
    margin: 1.25rem 1rem;
    padding: 1.25rem;
    background-color: var(--_surface-muted);
    border-radius: 18px;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.75rem;
  }

  .state-card h3 {
    margin: 0;
    font-size: 1.125rem;
    font-weight: 650;
    color: var(--_text);
  }

  .state-card p {
    margin: 0;
    font-size: 0.9375rem;
    color: var(--_text-muted);
  }

  .access-code-card {
    max-width: 460px;
  }

  .access-code-form {
    width: 100%;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.625rem;
  }

  .access-code-label {
    font-size: 0.875rem;
    font-weight: 600;
    color: var(--_text);
  }

  .access-code-input {
    width: 100%;
    min-height: 46px;
    padding: 0.625rem 0.875rem;
    border: 1px solid var(--_border-strong);
    border-radius: var(--_radius);
    font-family: var(--_mono);
    font-size: 1rem;
    letter-spacing: 0.04em;
    color: var(--_text);
    background-color: var(--_surface);
  }

  .access-code-input[aria-invalid="true"] {
    border-color: var(--_danger);
    border-width: 2px;
  }

  .access-code-error {
    margin: 0;
    font-size: 0.875rem;
    font-weight: 600;
    color: var(--_danger-text);
  }

  /* ---------- End chat dialog ---------- */

  .dialog-backdrop {
    position: absolute;
    inset: 0;
    background-color: rgba(31, 31, 29, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 1rem;
    z-index: 10;
  }

  .dialog-panel {
    width: 100%;
    max-width: 420px;
    background-color: var(--_surface);
    border-radius: 18px;
    padding: 1.25rem;
    box-shadow: 0 16px 40px rgba(31, 31, 29, 0.25);
  }

  .dialog-title {
    margin: 0 0 0.5rem;
    font-size: 1.0625rem;
    font-weight: 650;
    color: var(--_text);
  }

  .dialog-body {
    margin: 0 0 1rem;
    font-size: 0.9375rem;
    color: var(--_text-muted);
  }

  .dialog-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 0.5rem;
  }

  /* ---------- Motion ---------- */

  /* Transform-only on purpose: fading opacity would briefly drop text below AA contrast. */
  @keyframes rb-rise {
    from {
      transform: translateY(4px);
    }
    to {
      transform: translateY(0);
    }
  }

  @keyframes rb-bounce {
    0%,
    60%,
    100% {
      transform: translateY(0);
      opacity: 0.5;
    }
    30% {
      transform: translateY(-4px);
      opacity: 1;
    }
  }

  @media (prefers-reduced-motion: reduce) {
    button {
      transition: none;
    }

    button:active:not(:disabled) {
      transform: none;
    }

    .message-row,
    .welcome-card,
    .outcome-card,
    .pending-card,
    .typing-dot {
      animation: none;
    }
  }
`;
