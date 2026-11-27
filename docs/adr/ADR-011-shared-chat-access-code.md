# ADR-011: Gate the Public Chat with a Shared Access Code

* **Status:** Accepted (approved by project owner, 2026-11-27)
* **Date:** 2026-11-27
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/PLAN.md` §3.6, §6, §7, §14 (revision 5), `docs/MILESTONES.md` M8.5, M10, M11

## Context and Problem Statement

`conversation-gateway` serves the chat on a public `*.run.app` URL. Patients do not log in; anyone with the link can start a chat, consume model quota and probe the agent. During the synthetic-data phase the owner wants only people who were given a code to be able to chat.

Cloud Run IAM cannot do this for a browser chat, because browsers cannot attach the Google identity tokens Cloud Run requires.

## Decision Drivers

* Limit who can reach the agent before real patients use it.
* No patient accounts or identity provider in v1.
* Never fail open: a missing secret must not silently leave the chat public.
* Keep the code out of URLs, logs, traces and browser storage.

## Considered Options

### Option 1: One shared access code checked at session creation *(Chosen)*
* **Pros:** Small change (one request field, one check, one widget screen). Easy to hand out and to rotate.
* **Cons:** Everyone shares the same code, so it cannot be revoked for one person, and it can be passed on.

### Option 2: Per-person invite codes (hashed, with expiry and use limits)
* **Pros:** Revocable per person; usage can be audited per code.
* **Cons:** About twice the work: a new table, admin tooling for issuing codes, and expiry handling. Not needed for a small pilot.

### Option 3: Identity-Aware Proxy (Google sign-in) in front of the gateway
* **Pros:** No application code changes.
* **Cons:** Every user needs a Google account, which is wrong for patients. IAP support for Cloud Run was not verified for this decision.

## Decision Outcome

**Chosen option: Option 1**, built as milestone **M8.5** before M10's first public deploy. Full behaviour is specified in `docs/PLAN.md` §6. In summary:

* `CHAT_ACCESS_MODE` is `required` by default in code; `disabled` must be set explicitly (local compose only).
* `POST /v1/chat/sessions` takes `{"access_code": ...}` in the body. The gateway normalises it and compares `HMAC(subkey("access_code"), input)` with the HMAC of the Secret Manager value using `hmac.compare_digest`.
* Outside `APP_ENV=local`, the gateway refuses to start and fails `/readyz` if the mode is `required` and the secret is missing or shorter than 12 characters.
* No code → `403 access_code_required`, which is not counted, so the widget can probe without configuration and page loads never cause a lockout. Wrong code → `403 access_code_invalid` (never a `verification_*` code). Five wrong codes per client-IP hash in 15 minutes → `429 rate_limited` with `Retry-After` until the lockout ends.
* The code is checked only at session creation, and never stored in the session, ADK state, logs, spans, metric labels or browser storage.

## Consequences

* **Positive:** The public chat is closed to people without the code, with little new code and no new infrastructure beyond one secret.
* **Negative:** A leaked code opens the chat to anyone until it is rotated, and rotation affects everyone. The lockout counter is per instance in v1, so the real protection against guessing is the code's length (at least 12 random characters, about 60 bits).
* **Not patient authentication:** the code limits who can reach the agent. Patient verification (name and date of birth, or a confirmation code) still gates every appointment read and change.
* **Later options:** per-person invite codes, IAP for staff testers, or real patient sign-in. Rotation and distribution steps go in `docs/RUNBOOK.md` (M11).

## Related decision: reCAPTCHA Enterprise dropped from v1

Revision 4 planned an optional `enable_recaptcha` Terraform flag (default `false`) with reCAPTCHA Enterprise scoring at session creation, and M7 built a stubbed gateway hook for it. With the access code in place, reCAPTCHA adds little: both run at session creation, and a bot without the code cannot create a session at all. Rate limits, `max-instances`, the Gemini quota cap and the billing budget alert already bound abuse by someone who has the code.

The owner chose (2026-11-27) to drop reCAPTCHA from v1 entirely rather than keep an untested, disabled flag:

* M10 no longer has the `enable_recaptcha` flag, its key, its live low-score test, or its `terraform plan` anti-rot case.
* M8.5 removes the M7 hook (setting, verifier module, wiring, CORS header and tests), so no dead code remains.
* `docs/ARCHITECTURE.md` (M11) lists reCAPTCHA as a dropped option. Add it back, with a live test, if the chat is ever made public without an access code.
