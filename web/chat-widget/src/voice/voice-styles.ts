import { css } from "lit";

/** Styles for the standalone <riverbend-voice-call-view> Lit element (V5.2). */
export const voiceCallStyles = css`
  :host {
    display: block;
    font-family: inherit;
    color: var(--_text, #1f1f1d);
  }

  *,
  *::before,
  *::after {
    box-sizing: border-box;
  }

  .voice-proposal-card {
    margin: 0 1rem 0.75rem;
    padding: 1rem;
    background-color: var(--_surface-muted, #f6f5f1);
    border: 1px solid var(--_border, #e4e2da);
    border-radius: 18px;
  }

  .voice-proposal-eyebrow {
    margin: 0;
    font-size: 0.75rem;
    font-weight: 600;
    color: var(--_text-muted, #5f5e5a);
  }

  .voice-proposal-heading {
    margin: 0.125rem 0 0.625rem;
    font-size: 1.0625rem;
    font-weight: 650;
    color: var(--_text, #1f1f1d);
  }

  .voice-proposal-readback {
    margin: 0;
    padding: 0.75rem 0.875rem;
    background-color: var(--_surface, #ffffff);
    border-radius: var(--_radius, 12px);
    font-size: 0.9375rem;
    color: var(--_text, #1f1f1d);
  }

  .voice-proposal-advisory {
    margin: 0.625rem 0 0;
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
    padding: 0.5rem 0.75rem;
    background-color: var(--_warning-bg, #faeeda);
    color: var(--_warning-text, #633806);
    border-radius: var(--_radius-sm, 8px);
    font-size: 0.8125rem;
  }

  .voice-proposal-hint {
    margin: 0.75rem 0 0;
    font-size: 0.875rem;
    font-weight: 600;
    color: var(--_primary, #0c447c);
  }

  .voice-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.875rem 1rem 1rem;
    background-color: var(--_surface, #ffffff);
    border-top: 1px solid var(--_border, #e4e2da);
  }

  .voice-status-group {
    display: inline-flex;
    align-items: center;
    gap: 0.5rem;
    min-width: 0;
  }

  .voice-indicator {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    flex-shrink: 0;
    background-color: var(--_primary, #0c447c);
  }

  .voice-indicator.listening {
    background-color: var(--_success-strong, #0f6e56);
    animation: rb-voice-pulse 1.6s ease-in-out infinite;
  }

  .voice-indicator.speaking {
    background-color: var(--_primary, #0c447c);
    animation: rb-voice-pulse 0.9s ease-in-out infinite;
  }

  .voice-indicator.connecting,
  .voice-indicator.thinking,
  .voice-indicator.working {
    background-color: var(--_warning-text, #633806);
    animation: rb-voice-pulse 1.2s ease-in-out infinite;
  }

  .voice-indicator.ending {
    background-color: var(--_text-muted, #5f5e5a);
  }

  .voice-status-text {
    font-size: 0.9375rem;
    font-weight: 650;
    color: var(--_text, #1f1f1d);
  }

  .voice-muted-tag {
    display: inline-flex;
    align-items: center;
    padding: 0.125rem 0.5rem;
    border-radius: 999px;
    background-color: var(--_warning-bg, #faeeda);
    color: var(--_warning-text, #633806);
    font-size: 0.75rem;
    font-weight: 600;
  }

  .voice-controls {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  button {
    font-family: inherit;
    font-size: 0.9375rem;
    line-height: 1.3;
    cursor: pointer;
    min-height: 44px;
    padding: 0.5rem 1.125rem;
    border-radius: 999px;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    gap: 0.375rem;
    transition:
      background-color 0.15s ease,
      border-color 0.15s ease,
      color 0.15s ease;
  }

  button:focus-visible {
    outline: 3px solid var(--_focus, #1d4ed8);
    outline-offset: 2px;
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

  .voice-mute-btn {
    background-color: var(--_surface, #ffffff);
    color: var(--_text, #1f1f1d);
    border: 1px solid var(--_border-strong, #888780);
  }

  .voice-mute-btn:hover:not(:disabled) {
    background-color: var(--_surface-muted, #f6f5f1);
  }

  .voice-mute-btn[aria-pressed="true"] {
    background-color: var(--_warning-bg, #faeeda);
    color: var(--_warning-text, #633806);
    border-color: var(--_warning-text, #633806);
  }

  .voice-end-btn {
    background-color: var(--_danger, #a32d2d);
    color: #ffffff;
    border: 1px solid var(--_danger, #a32d2d);
  }

  .voice-end-btn:hover:not(:disabled) {
    background-color: var(--_danger-text, #791f1f);
    border-color: var(--_danger-text, #791f1f);
  }

  @keyframes rb-voice-pulse {
    0%,
    100% {
      transform: scale(1);
    }
    50% {
      transform: scale(1.25);
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .voice-indicator,
    button {
      animation: none;
      transition: none;
    }
  }
`;

/** Small voice additions merged into RiverbendChatWidget's stylesheet (header call button, badges, notices). */
export const voiceWidgetStyles = css`
  .voice-start-btn {
    width: 44px;
    height: 44px;
    min-height: 44px;
    padding: 0;
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border-radius: 50%;
    background-color: var(--_surface-muted);
    color: var(--_primary);
    border: 1px solid var(--_border-strong);
  }

  .voice-start-btn:hover:not(:disabled) {
    background-color: var(--_primary-tint);
    border-color: var(--_primary);
  }

  .voice-start-btn .icon {
    width: 1.125rem;
    height: 1.125rem;
    stroke-width: 2;
  }

  .voice-badge {
    display: inline-block;
    margin-bottom: 0.2rem;
    padding: 0.05rem 0.45rem;
    border-radius: 999px;
    background-color: var(--_surface-sunken);
    color: var(--_text);
    font-size: 0.75rem;
    font-weight: 600;
    line-height: 1.4;
  }

  .voice-notice {
    align-self: center;
    width: 100%;
    text-align: center;
    padding: 0.375rem 0.75rem;
    font-size: 0.8125rem;
    color: var(--_text-muted);
    border-top: 1px solid var(--_border);
    border-bottom: 1px solid var(--_border);
  }

  .outcome-card-unknown {
    background-color: var(--_warning-bg);
    color: var(--_warning-text);
  }

  .outcome-card-unknown .outcome-check {
    background-color: var(--_warning-text);
    color: #ffffff;
  }

  .outcome-card-unknown .outcome-hint {
    color: var(--_warning-text);
  }
`;
