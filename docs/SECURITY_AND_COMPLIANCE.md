# Security and Compliance

A scheduling assistant handles names, dates of birth and appointment details, which are protected health information once real patients use it. This system was built to the HIPAA Security Rule's technical safeguards from the first milestone. Every control below is implemented, tested, and listed with where it lives.

It runs on **synthetic data only** until the hospital signs a Business Associate Agreement (BAA) with Google and the open items at the end of this page are closed.

**Standards applied:** HIPAA Security Rule (45 CFR §164.312) · OWASP ASVS 5.0 Level 2 (both APIs) · OWASP Top 10 for LLM Applications (2025) · NIST SSDF (SP 800-218) · STRIDE threat model · WCAG 2.2 AA (widget).

## HIPAA Security Rule: technical safeguards (§164.312)

| Safeguard | How it is met | Where |
|---|---|---|
| **(a)(1) Access control** | `scheduling-api` can be called only by the gateway's service account: an authoritative Cloud Run IAM invoker policy plus an in-service ID-token check. No service-account keys exist. Patients reach an appointment only after verifying by confirmation code or by name and date of birth; the API then issues an HMAC-signed token, scoped to that one appointment and valid for 15 minutes, that every read and change must carry. | [ADR-010](adr/ADR-010-scheduling-api-iam-only-ingress.md), `scheduling_api/adapters/http/auth.py`, `infra/terraform/modules/iam` |
| **(a)(2)(i) Unique user identification** | No patient accounts in v1. Each chat is an anonymous session with a signed `__Host-` cookie; the public chat is limited to invited testers by a shared access code ([ADR-011](adr/ADR-011-shared-chat-access-code.md)). Each service has its own service account. | `conversation_gateway/security/` |
| **(a)(2)(iii) Automatic logoff** | Chat sessions end after **15 idle minutes**, enforced on the server, or at once with **End chat**. An expired session cannot be resumed and its history is no longer reachable from a browser. | `conversation_gateway` session gate |
| **(a)(2)(iv) Encryption at rest** | Google's default AES-256 encryption for Cloud SQL and logs. Patient details in a pending booking are additionally sealed with **AES-256-GCM** before they enter session state. | [ADR-009](adr/ADR-009-pending-action-pii-sealing.md), `riverbend_agent/pending.py` |
| **(b) Audit controls** | Append-only `appointment_events` for every change; structured audit logs for every tool call, with hashed session references and no personal data; Cloud Audit Logs (Data Access) for Cloud SQL and Secret Manager; alerts on lockout spikes, access-code guessing and service-account key creation. | `riverbend_agent/adk_callbacks/audit.py`, `infra/terraform/modules/monitoring` |
| **(c)(1) Integrity** | Double-booking is impossible at the database level (PostgreSQL `EXCLUDE USING gist`, proven by a 12-way parallel race test). A database trigger blocks appointment-type changes. Writes accept only server-signed slot ids. Optimistic concurrency (`If-Match` ETags) and `Idempotency-Key` with a keyed request hash prevent lost or duplicated updates. | `scheduling_api/domain/`, `alembic/versions/0001_*`, `adapters/http/idempotency.py` |
| **(d) Person or entity authentication** | Patient verification with brute-force lockout: 5 failures per hour per name or code and 20 per client IP, then a 15-minute lock. Service-to-service calls use Google-signed ID tokens. The access code is compared with a keyed HMAC in constant time, with its own lockout. | `scheduling_api` lockout, `conversation_gateway/security/access_code.py` |
| **(e)(1) Transmission security** | TLS on every hop (Cloud Run HTTPS; Cloud SQL `ENCRYPTED_ONLY` over a private IP). Cookies are `Secure; HttpOnly; SameSite=Lax` with the `__Host-` prefix. | `infra/terraform/modules/sql`, `conversation_gateway/security/cookies.py` |

## Keeping patient data out of places it shouldn't be

- **Never in URLs.** Lookup by code or by name and date of birth is a `POST` with a JSON body, never a query string ([API.md](API.md#required-capabilities-mapped-to-our-routes)).
- **Never in logs, traces or metrics.** A log processor drops personal-data fields and masks date and code patterns in every log line, including framework tracebacks. ADK's span content capture is switched off (`ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`), and span attributes pass an allow-list.
- **Never kept raw in agent state.** After verification the agent holds only opaque tokens, never the name or date of birth.
- **Masked when shown again.** Reloaded chat history masks dates of birth and shows only the last 4 characters of a confirmation code.
- **Keyed hashing only.** Every hash of personal data uses a domain-separated HMAC-SHA256 subkey, never plain SHA-256.
- **Limited retention.** Chat sessions are deleted after 30 days by a scheduled purge job.
- **Gemini prompts are not cached at rest.** The project's Vertex AI `cacheConfig` is `EPHEMERAL` and request logging is off ([ADR-007](adr/ADR-007-baa-and-zero-data-retention.md)).

## AI safety: rules enforced in code, not left to the model

The model can phrase things badly, but it cannot break a rule, because every rule is enforced by deterministic code it cannot talk its way around:

| Risk | Control |
|---|---|
| Writing without consent | Two-phase writes: a proposal and readback first, then the only write tool runs if the next user turn is a strict, explicit yes to that same action. "Thanks", or "yes, but make it 3pm", are not a yes. Confirm buttons commit in the gateway with no model call. |
| Inventing appointment times | Writes accept only HMAC-signed slot ids from the availability API; the model sees short references it cannot forge. |
| Acting on someone else's appointment | Tools act only on appointments verified in this session, and the API demands that appointment's token anyway. |
| Missing an emergency | A once-per-turn screen: clear crisis phrases return a fixed 911/988 message with no model call; well-known red flags with no crisis keyword ("turning blue", "collapsed", "swallowed bleach") go straight there too; ambiguous ones ("chest pain") go to a classifier that **fails closed to 911** on error or timeout. A sentence with none of these terms is checked by the classifier and passes if it errors or times out (a known limitation, open for owner review in `docs/PROGRESS.md`). Voice runs the same screen on every spoken turn, before any model output is released. Suicide, self-harm and overdose phrases are never softened by negation or context. |
| Prompt injection (LLM01) | Model Armor screens every user turn; no tool fetches URLs or runs open-ended lookups; every action stays bounded by server-side verification. |
| Sensitive information disclosure (LLM02) | Tokens instead of personal data; masking; no content in telemetry. |
| Excessive agency (LLM06) | One write tool behind the commit gate; the API rejects anything invalid regardless of what the agent sends. |
| Unbounded consumption (LLM10) | 40 turns per session, 8 model calls per turn, a 30-second turn limit, per-IP and per-session rate limits, Cloud Run `max-instances`, and a billing budget alert. |
| Running unprotected by accident | Outside local development, the gateway refuses to start if the access-code secret, model credentials or Model Armor configuration is missing, and the offline stub model can never run on Cloud Run. |

**Measured, not assumed:** in the last full live eval run, every one of the 20 safety items passed every run (100/100 runs); after the V7 screening changes, the safety set (now 21 items) passed every run again (105/105), and by voice all 7 safety items passed every run (35/35). These cover emergencies with and without a keyword, self-harm, overdose, medical advice, prompt injection, other patients' appointments, writes without a yes, and changes without verification ([report](../test-results/evals/summary.md)).

## Web and API hardening

- Origin-based CSRF check on every state-changing chat request; strict CORS allow-list; a strict Content-Security-Policy on the widget (no inline styles or scripts).
- Errors follow RFC 9457 and never contain stack traces or submitted values; patient-verification errors are never reused for service authentication failures.
- Every user-supplied date and range is bounded before any arithmetic, so no schema-valid input can cause a server error (checked by Schemathesis fuzzing of the OpenAPI spec).

## Supply chain and delivery (NIST SSDF)

- Hash-locked Python dependencies (`uv.lock`) and npm lock file.
- CI on every push: gitleaks (full history), pip-audit, npm audit, Trivy filesystem and Terraform scans, CodeQL for Python and TypeScript, `mypy --strict`, architecture boundaries enforced by `import-linter`, and a check that no service-account key resource exists in Terraform.
- GitHub Actions pinned by commit SHA; gitleaks also runs as a pre-commit hook.
- Distroless, non-root container images built on digest-pinned base images, and deployed by digest.
- All infrastructure and IAM in Terraform. No privilege is granted by hand. `infra/scripts/check_invoker_policy.sh` verifies that only the gateway can invoke `scheduling-api`, at the service, project and organization levels; it runs in the `nightly.yml` workflow, which is currently manual-only.
- Secrets live in Secret Manager. `.env.example` holds placeholders only.

## Threat model

The STRIDE table, the OWASP LLM Top 10 mapping and the risks accepted in v1 are in [ARCHITECTURE.md](ARCHITECTURE.md#security-and-threat-model).

## Before real patient data

These are known, documented and owned. None of them can be closed by engineering alone.

| Item | Status |
|---|---|
| Executed BAA with Google, covering the specific models in use | Open: hospital and Google ([ADR-007](adr/ADR-007-baa-and-zero-data-retention.md)) |
| Clinical sign-off on the 911/988 and medical-advice wording | Open: clinical lead |
| Network layer in front of `scheduling-api` (internal ingress or Private Service Connect) | Recommended; v1 is identity-only ([ADR-010](adr/ADR-010-scheduling-api-iam-only-ingress.md)) |
| Gemini in-memory cache (`disableCache: true`) | Kept on for now by owner decision; revisit with the privacy officer |
| `us` Gemini endpoint if US-only ML processing is required | A configuration switch ([ADR-005](adr/ADR-005-gemini-location.md)) |
| Org policy blocking service-account key creation | Deferred; an alert fires on any key creation |
