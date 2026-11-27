# Riverbend Chat Widget (`<riverbend-chat-widget>`)

Embeddable, WCAG 2.2 AA accessible TypeScript + Lit (Shadow DOM) web component for Riverbend General Hospital Outpatient Scheduling.

## Embedding in a Plain Host HTML Page

Load the single self-contained ES module bundle served by `conversation-gateway` and place `<riverbend-chat-widget>` anywhere on the page:

```html
<riverbend-chat-widget></riverbend-chat-widget>
<script type="module" src="/widget/riverbend-chat-widget.js"></script>
```

Optional attributes:
* `api-base` (default `""`): Same-origin by default (recommended so `__Host-` session cookies work without cross-site headers). Set to e.g. `http://localhost:8000` only for local cross-origin dev.
* `widget-title` (default `"Riverbend Scheduling Assistant"`): Accessible region and header title.
* `fallback-contact` (default `""`): Optional contact label appended to pure network/outage fallback messages when server-supplied contact data is unreachable.

## Commands

```bash
npm ci
npm run lint         # ESLint (strict type-checked + no-eval)
npm run typecheck    # tsc --noEmit
npm audit            # Zero vulnerabilities gate
npm run build        # Builds dist/riverbend-chat-widget.js + index.html + embed-test.html
npm run test         # Vitest unit + jsdom axe-core tests
E2E_BASE_URL=http://localhost:8000 npm run test:e2e  # Playwright E2E + Chromium axe-core WCAG 2.2 AA
```
