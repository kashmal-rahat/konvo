import { css } from "lit";

export const widgetStyles = css`
  :host {
    /* Reset inheritable host-page CSS at the Shadow DOM boundary */
    all: initial;
    display: block;
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 16px;
    line-height: 1.5;
    color: #0f172a;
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
    position: relative;
    display: flex;
    flex-direction: column;
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    font-size: 16px;
    line-height: 1.5;
    letter-spacing: normal;
    color: #0f172a;
    background-color: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 12px;
    box-shadow: 0 4px 16px rgba(15, 23, 42, 0.08);
    overflow: hidden;
    min-height: 540px;
    max-height: 760px;
    width: 100%;
    box-sizing: border-box;
  }

  .widget-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.875rem 1rem;
    background-color: #0f4c81;
    color: #ffffff;
  }

  .header-title-group {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }

  .widget-heading {
    margin: 0;
    font-size: 1.0625rem;
    font-weight: 700;
    line-height: 1.3;
    color: #ffffff;
  }

  .widget-subtext {
    margin: 0.125rem 0 0;
    font-size: 0.8125rem;
    color: #e2e8f0;
  }

  .header-actions {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    flex-shrink: 0;
  }

  button {
    font-family: inherit;
    font-size: 0.9375rem;
    line-height: 1.3;
    cursor: pointer;
    border-radius: 8px;
    transition: background-color 0.15s ease, border-color 0.15s ease;
  }

  button:focus-visible,
  input:focus-visible,
  textarea:focus-visible,
  [tabindex="-1"]:focus-visible {
    outline: 3px solid #1d4ed8;
    outline-offset: 2px;
  }

  button:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  .end-chat-btn {
    min-height: 44px;
    padding: 0.5rem 0.875rem;
    background-color: #ffffff;
    color: #0f4c81;
    border: 1px solid #ffffff;
    font-weight: 600;
  }

  .end-chat-btn:hover:not(:disabled) {
    background-color: #e2e8f0;
  }

  .degraded-banner {
    padding: 0.75rem 1rem;
    background-color: #fef3c7;
    color: #78350f;
    border-bottom: 1px solid #d97706;
    font-size: 0.875rem;
    font-weight: 500;
  }

  .error-banner {
    padding: 0.75rem 1rem;
    background-color: #fef2f2;
    color: #7f1d1d;
    border-bottom: 1px solid #dc2626;
    font-size: 0.875rem;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
  }

  .chat-log {
    flex: 1 1 auto;
    overflow-y: auto;
    padding: 1rem;
    display: flex;
    flex-direction: column;
    gap: 0.875rem;
    background-color: #f8fafc;
  }

  .welcome-card {
    background-color: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 10px;
    padding: 0.875rem 1rem;
    color: #0f172a;
    font-size: 0.9375rem;
  }

  .welcome-card p {
    margin: 0;
  }

  .welcome-card p + p {
    margin-top: 0.5rem;
    color: #334155;
    font-size: 0.875rem;
  }

  .message-row {
    display: flex;
    flex-direction: column;
    max-width: 90%;
  }

  .message-row.user {
    align-self: flex-end;
    align-items: flex-end;
  }

  .message-row.assistant {
    align-self: flex-start;
    align-items: flex-start;
  }

  .message-sender {
    font-size: 0.75rem;
    font-weight: 600;
    color: #475569;
    margin-bottom: 0.25rem;
  }

  .message-bubble {
    padding: 0.75rem 0.95rem;
    border-radius: 12px;
    word-break: break-word;
    font-size: 0.9375rem;
  }

  .message-row.user .message-bubble {
    white-space: pre-wrap;
    background-color: #0f4c81;
    color: #ffffff;
    border-bottom-right-radius: 4px;
  }

  .message-row.assistant .message-bubble {
    white-space: normal;
    background-color: #ffffff;
    color: #0f172a;
    border: 1px solid #cbd5e1;
    border-bottom-left-radius: 4px;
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
    margin-top: 0.5rem;
  }

  .message-row.assistant .message-bubble ul,
  .message-row.assistant .message-bubble ol {
    margin: 0;
    padding-left: 1.25rem;
  }

  .message-row.assistant .message-bubble li + li {
    margin-top: 0.25rem;
  }

  .message-row.assistant .message-bubble strong {
    font-weight: 700;
  }

  .message-row.assistant .message-bubble code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 0.875em;
    color: #0f172a;
    background-color: #f1f5f9;
    border: 1px solid #cbd5e1;
    border-radius: 4px;
    padding: 0.05rem 0.35rem;
  }

  .slots-group {
    margin-top: 0.625rem;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
    gap: 0.5rem;
    width: 100%;
  }

  .slot-card {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    text-align: left;
    min-height: 48px;
    padding: 0.625rem 0.75rem;
    background-color: #ffffff;
    color: #0f172a;
    border: 2px solid #0f4c81;
    border-radius: 8px;
  }

  .slot-card:hover:not(:disabled) {
    background-color: #eff6ff;
  }

  .slot-card[aria-pressed="true"] {
    background-color: #0f4c81;
    color: #ffffff;
  }

  .slot-label {
    font-weight: 600;
    font-size: 0.875rem;
  }

  .slot-meta {
    font-size: 0.8125rem;
    color: #334155;
    margin-top: 0.125rem;
  }

  .slot-card[aria-pressed="true"] .slot-meta {
    color: #e2e8f0;
  }

  .outcome-card {
    margin-top: 0.625rem;
    width: 100%;
    background-color: #ecfdf5;
    border: 1px solid #047857;
    border-radius: 10px;
    padding: 0.75rem 0.875rem;
    color: #064e3b;
  }

  .outcome-code-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    margin-top: 0.375rem;
  }

  .confirmation-code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 1.0625rem;
    font-weight: 700;
    letter-spacing: 0.08em;
    color: #064e3b;
    background-color: #d1fae5;
    padding: 0.25rem 0.5rem;
    border-radius: 6px;
  }

  .copy-code-btn {
    min-height: 44px;
    padding: 0.5rem 0.875rem;
    background-color: #065f46;
    color: #ffffff;
    border: 1px solid #065f46;
    font-weight: 600;
  }

  .copy-code-btn:hover:not(:disabled) {
    background-color: #047857;
  }

  .outcome-hint {
    margin: 0.5rem 0 0;
    font-size: 0.8125rem;
    color: #065f46;
  }

  .handoff-card {
    margin-top: 0.625rem;
    width: 100%;
    background-color: #eff6ff;
    border: 1px solid #1d4ed8;
    border-radius: 10px;
    padding: 0.75rem 0.875rem;
    color: #1e3a8a;
    font-size: 0.875rem;
  }

  .handoff-card p {
    margin: 0.25rem 0 0;
  }

  .handoff-card p:first-child {
    margin-top: 0;
    font-weight: 700;
  }

  .pending-card {
    margin: 0 1rem 0.75rem;
    padding: 0.875rem 1rem;
    background-color: #ffffff;
    border: 2px solid #0f4c81;
    border-radius: 10px;
    box-shadow: 0 2px 8px rgba(15, 76, 129, 0.1);
  }

  .pending-heading {
    margin: 0 0 0.375rem;
    font-size: 0.9375rem;
    font-weight: 700;
    color: #0f4c81;
  }

  .pending-readback {
    margin: 0;
    font-size: 0.9375rem;
    color: #0f172a;
  }

  .pending-advisory {
    margin: 0.5rem 0 0;
    padding: 0.5rem 0.625rem;
    background-color: #fef3c7;
    color: #78350f;
    border-radius: 6px;
    font-size: 0.8125rem;
  }

  .pending-actions {
    margin-top: 0.75rem;
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }

  .primary-btn {
    min-height: 44px;
    padding: 0.5rem 1.125rem;
    background-color: #0f4c81;
    color: #ffffff;
    border: 1px solid #0f4c81;
    font-weight: 600;
  }

  .primary-btn:hover:not(:disabled) {
    background-color: #0c3d68;
  }

  .secondary-btn {
    min-height: 44px;
    padding: 0.5rem 1rem;
    background-color: #ffffff;
    color: #0f172a;
    border: 1px solid #475569;
    font-weight: 600;
  }

  .secondary-btn:hover:not(:disabled) {
    background-color: #f1f5f9;
  }

  .danger-btn {
    min-height: 44px;
    padding: 0.5rem 1rem;
    background-color: #b91c1c;
    color: #ffffff;
    border: 1px solid #b91c1c;
    font-weight: 600;
  }

  .danger-btn:hover:not(:disabled) {
    background-color: #991b1b;
  }

  .composer {
    display: flex;
    align-items: flex-end;
    gap: 0.5rem;
    padding: 0.75rem 1rem;
    background-color: #ffffff;
    border-top: 1px solid #cbd5e1;
  }

  .composer-label {
    flex: 1 1 auto;
    display: flex;
    flex-direction: column;
  }

  .composer-input {
    width: 100%;
    min-height: 44px;
    max-height: 120px;
    padding: 0.625rem 0.75rem;
    border: 1px solid #64748b;
    border-radius: 8px;
    font-family: inherit;
    font-size: 0.9375rem;
    line-height: 1.4;
    color: #0f172a;
    background-color: #ffffff;
    resize: vertical;
  }

  .composer-input::placeholder {
    color: #475569;
  }

  .typing-indicator {
    font-size: 0.8125rem;
    color: #475569;
    padding: 0 1rem 0.5rem;
    background-color: #f8fafc;
  }

  .state-card {
    margin: 1rem;
    padding: 1rem;
    background-color: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 10px;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 0.75rem;
  }

  .state-card h3 {
    margin: 0;
    font-size: 1rem;
    color: #0f172a;
  }

  .state-card p {
    margin: 0;
    font-size: 0.9375rem;
    color: #334155;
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
    color: #0f172a;
  }

  .access-code-input {
    width: 100%;
    min-height: 44px;
    padding: 0.625rem 0.75rem;
    border: 1px solid #64748b;
    border-radius: 8px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 1rem;
    letter-spacing: 0.04em;
    color: #0f172a;
    background-color: #ffffff;
  }

  .access-code-input[aria-invalid="true"] {
    border-color: #b91c1c;
    border-width: 2px;
  }

  .access-code-error {
    margin: 0;
    font-size: 0.875rem;
    font-weight: 600;
    color: #991b1b;
  }

  .dialog-backdrop {
    position: absolute;
    inset: 0;
    background-color: rgba(15, 23, 42, 0.55);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 1rem;
    z-index: 10;
  }

  .dialog-panel {
    width: 100%;
    max-width: 420px;
    background-color: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 12px;
    padding: 1.25rem;
    box-shadow: 0 12px 32px rgba(15, 23, 42, 0.25);
  }

  .dialog-title {
    margin: 0 0 0.5rem;
    font-size: 1.0625rem;
    font-weight: 700;
    color: #0f172a;
  }

  .dialog-body {
    margin: 0 0 1rem;
    font-size: 0.9375rem;
    color: #334155;
  }

  .dialog-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 0.5rem;
  }

  @media (prefers-reduced-motion: reduce) {
    button {
      transition: none;
    }
  }
`;

