# Architecture

The Riverbend Scheduling Assistant is a chat and voice agent that books, cancels, reschedules and confirms outpatient appointments, and answers insurance and FAQ questions from the hospital's seed data. Patients type in an embeddable chat widget or, since Part 2, start a voice call in the same widget; both channels run the same agent, tools and rules. It runs on Google Cloud with the agent built on Google ADK (Python) and Gemini.

The design follows one principle: **policy in code, language in the model.** Every business rule in the brief is enforced by deterministic code, in the scheduling API and in agent callbacks. The model can phrase something badly, but it cannot double-book, invent a time, skip verification, change an appointment type or write without an explicit yes. Prompts are a second line of defence, never the only one.

Gaps in the brief and how we resolved them are in [ASSUMPTIONS.md](ASSUMPTIONS.md). The routes are in [API.md](API.md) and [openapi.yaml](openapi.yaml). Individual decisions are in [`docs/adr/`](adr/README.md).

## Components

```mermaid
flowchart LR
  subgraph Browser
    W["Chat widget<br/>Lit web component"]
    VC["Voice call UI<br/>microphone 16 kHz, player 24 kHz"]
  end
  subgraph GCP["One GCP project (Cloud Run and Cloud SQL in us-central1)"]
    GW["conversation-gateway<br/>Cloud Run, FastAPI, ADK Runner<br/>access-code gate, sessions, SSE"]
    VP["Voice pipeline (riverbend_agent.voice)<br/>STT → VoiceTurnGate → same agent → TTS"]
    AG["riverbend_agent (library)<br/>instructions, tools, callbacks, policy"]
    API["scheduling-api<br/>Cloud Run, FastAPI<br/>invokable only by the gateway's service account"]
    SQL[("Cloud SQL PostgreSQL 17<br/>scheduling + agent_sessions")]
    GEM["Gemini on Vertex AI<br/>text, speech-to-text, text-to-speech<br/>global endpoint"]
    MA["Model Armor"]
    OBS["Cloud Trace, Logging, Monitoring"]
  end
  W -- "HTTPS, SSE, same origin" --> GW
  VC -- "WebSocket audio, same session cookie" --> GW
  GW --- AG
  GW --- VP
  VP --- AG
  VP -- "STT, TTS" --> GEM
  AG -- "tool calls with a Google ID token" --> API
  AG --> GEM
  AG -- "once per user turn" --> MA
  GW -- "ADK sessions, session locks" --> SQL
  API -- "appointments, exclusion constraint" --> SQL
  GW & API -- "OpenTelemetry, no message content" --> OBS
```

| Component | What it does | Code |
|---|---|---|
| `scheduling-api` | The brief's "mock API", built as a real service. It owns appointments, availability, insurance, clinic info and every scheduling rule, and rejects any invalid request even from a misbehaving agent. Hexagonal layout: `domain/` is pure Python with no I/O, so the rules are tested in isolation. | `services/scheduling_api/` |
| `conversation-gateway` | The public chat API. It serves the widget, creates anonymous sessions behind the shared access code, serialises turns per session, runs the ADK `Runner`, streams replies over SSE, and handles Confirm/Decline buttons without the model. | `services/conversation_gateway/` |
| `riverbend_agent` | The channel-agnostic agent: instructions, tools, ADK callbacks, typed session state and the API client. `policy/` holds the rules as plain functions with no ADK imports; `adk_callbacks/` are thin adapters over them. The voice channel (Part 2) reuses it unchanged; `voice/` adds the voice pipeline on top. | `packages/riverbend_agent/` |
| `riverbend_contracts` | Shared Pydantic models and error codes used by both services. FastAPI generates `docs/openapi.yaml` from them, and CI checks the committed file for drift. | `packages/riverbend_contracts/` |
| Chat widget | Accessible, embeddable chat UI (WCAG 2.2 AA) with slot cards and Confirm/Decline buttons. | `web/chat-widget/` |
| Voice (Part 2) | A browser voice call from the widget's phone-icon button: microphone capture and playback in the widget, a WebSocket route in the gateway (`/v1/chat/sessions/current/voice`, behind `VOICE_ENABLED`), and an STT → same agent → TTS cascade on Vertex AI with a per-turn safety gate and a spoken-yes commit rule. Design, limits and results in [VOICE.md](VOICE.md) and [ADR-012](adr/ADR-012-voice-cascade-spikes.md). | `web/chat-widget/src/voice/`, `services/conversation_gateway/src/conversation_gateway/voice/`, `packages/riverbend_agent/src/riverbend_agent/voice/` |
| Infrastructure | Terraform for both Cloud Run services, Cloud SQL, IAM, secrets, monitoring and SLOs, in one project. | `infra/terraform/` |

Locally, `make up` runs the same services in Docker Compose with PostgreSQL 17 and a scripted stub model, so the whole stack works offline.

## How the agent calls the API

The model never talks to the API directly. It calls typed tools; each tool is a thin wrapper over an HTTP client that returns a structured `{"status": ...}` result, never prose or a stack trace.

```mermaid
sequenceDiagram
  participant P as Patient (widget)
  participant G as conversation-gateway
  participant A as Agent (ADK)
  participant M as Gemini
  participant S as scheduling-api
  P->>G: message (SSE)
  G->>G: take the session lock (one turn at a time)
  G->>A: run turn
  A->>A: before_agent: safety screen + Model Armor (once per turn)
  A->>M: instruction + history
  M-->>A: call find_available_slots
  A->>S: GET /v1/availability (ID token)
  S-->>A: slots with signed slot_ids
  A-->>M: slots as S1..S6 (signed ids stay in session state)
  M-->>A: call propose_booking(S1, name, dob)
  A->>A: before_tool: slot gate, identity gate
  A-->>M: pending action + readback text
  M-->>P: "Book Follow-up, Thu Dec 3, 8:00 AM MST for ...?"
  P->>G: "Yes" (or the Confirm button)
  Note over G,A: a typed yes goes through the commit gate, and a button commits in the gateway with no model call
  A->>S: POST /v1/appointments (Idempotency-Key)
  S-->>A: 201 + confirmation code
  A-->>P: "Booked. Your code is DZAR0W4D."
```

The pieces that make this safe:

- **Service identity.** The gateway calls `scheduling-api` with a Google-signed ID token for its own service account. Cloud Run IAM rejects any other caller before the container, and the service verifies the token itself as a second check ([ADR-010](adr/ADR-010-scheduling-api-iam-only-ingress.md)).
- **Only real slots.** Availability returns HMAC-signed `slot_id`s that encode the type, start time, expiry and (for a reschedule) the appointment they belong to. Writes accept only a signed `slot_id`, so an invented time cannot be booked. The model sees short references (`S1`, `S2`); the gateway keeps the mapping in session state.
- **Verification.** `verify_patient` searches by confirmation code or by name and date of birth (`POST /v1/appointments:search`). On success the API returns an opaque 15-minute token per appointment. The agent stores the token, never the name or date of birth, and every read or change of that appointment sends it as `X-Appointment-Token`. The API enforces brute-force lockout itself.
- **Two-phase writes.** `propose_*` tools store a pending action (canonical arguments, a hash, a 10-minute expiry; patient data sealed with AES-256-GCM, [ADR-009](adr/ADR-009-pending-action-pii-sealing.md)) and return a readback. Only `commit_pending_action` writes, and a callback lets it run only if the next user turn is a strict, explicit yes to that same action ("yes, but make it 3pm" and "thanks" are not). The widget's Confirm button commits in the gateway without a model call and records the result as text-only history ([ADR-001](adr/ADR-001-button-commit-text-only-history.md)).
- **Safe retries.** Every write carries an `Idempotency-Key`. Commits are shielded from cancellation, and an ambiguous result is reconciled by retrying with the same key, so the agent never says a write failed when it may have succeeded.
- **Errors the model can use.** API problems (RFC 9457) are mapped to codes such as `slot_unavailable` or `verification_expired`, so the agent can re-offer times or ask the patient to verify again.

## Where each rule in the brief is enforced

| Rule | In `scheduling-api` | In the agent |
|---|---|---|
| No double-booking | PostgreSQL `EXCLUDE USING gist` constraint on the clinic's time ranges, re-checked inside the write transaction | — |
| No bookings in the past or outside office hours | Domain rules: lead time, grid, office hours, Sundays and closed dates, all in `America/Denver` | — |
| Only offer slots from the availability API | Writes accept only signed `slot_id`s | Slot gate: a proposal must use a slot offered in this session; a post-turn detector flags any stated time that wasn't offered |
| Same type on reschedule | `PATCH` has no `type_id`; a slot of another type returns `422`; a database trigger blocks type changes | The agent explains the rule first, then offers the atomic `:replace` |
| Read back and get an explicit yes | — (the API cannot see the conversation) | Two-phase commit and the strict affirmation gate |
| Verify before cancel or reschedule | Every change needs a valid `X-Appointment-Token`; lockout after repeated failures | Verification gate on every `propose_*` for an existing appointment; handoff after 3 failures |
| Booking returns a confirmation code | Generated on booking (Crockford base32, no look-alike characters) | Shown with a Copy button in the widget |
| Insurance and FAQ answers only from the data | Insurance alias table and seed-backed clinic info | Facts reach the model only through tools; the instruction says to admit not knowing and offer a handoff |
| No medical advice; emergencies told to call 911 | — | Once-per-turn screen: crisis phrases short-circuit to a fixed 911/988 message with no model call; well-known red flags with no crisis keyword ("turning blue", "collapsed") are on the same list; ambiguous terms go to a classifier that fails closed to 911. Sentences with no listed term at all are checked by the classifier for medical advice and emergencies, and pass if it errors or times out (a known limitation, [VOICE.md](VOICE.md#known-limitations)). Voice runs the same screen on each spoken turn |

## Key design decisions and trade-offs

| Decision | Why | Trade-off |
|---|---|---|
| Two services instead of one | The API stays safe on its own behind an identity boundary, and another channel (a future telephony service) can call it without gateway code. | One extra in-region network hop (milliseconds, small next to model latency). |
| PostgreSQL instead of in-memory storage | The no-double-booking rule must hold when two patients book at once. A database constraint proves it under concurrency; an in-process check cannot across instances. | More setup than the brief requires. Tests use Testcontainers; `make up` starts Postgres. |
| Rules in code, not in the prompt | A model can be talked out of a rule; a callback or a database constraint cannot. | More code and tests than a prompt-only agent. |
| Confirm buttons bypass the model | Faster, free, deterministic, and avoids writing a synthetic function call into history, which Gemini can reject ([ADR-001](adr/ADR-001-button-commit-text-only-history.md)). | Two commit paths to test (typed and button); both share one commit gate. |
| `gemini-3.8-flash` main, `gemini-3.5-flash-lite` fallback | Hydrogen (the code default) returned capacity `429`s on most live calls from this project. A circuit breaker switches to the fallback on a `429` or a slow first token ([ADR-004](adr/ADR-004-agent-model-choice.md)). | Time to first token is still above the 2.5 s target (see ASSUMPTIONS). |
| Gemini on the `global` endpoint | It had the capacity. Compute and data stay in `us-central1` ([ADR-005](adr/ADR-005-gemini-location.md)). | Google does not say which region processes a request. Switch to `us` if US processing is required. |
| Identity-only protection for `scheduling-api` | Cloud Run IAM plus in-service token checks, with no service-account keys, at no extra cost ([ADR-010](adr/ADR-010-scheduling-api-iam-only-ingress.md)). | No network layer in v1; a stolen gateway token would work from anywhere for up to an hour. |
| Shared access code for the public chat | Keeps the demo to invited people while data is synthetic ([ADR-011](adr/ADR-011-shared-chat-access-code.md)). | Not patient authentication; rotation revokes everyone. |
| ADK `DatabaseSessionService` on Cloud SQL | Sessions survive instance restarts and scale-out; turns are serialised with a database lease ([ADR-002](adr/ADR-002-database-session-service-engine-factory.md)). | Postgres is on the turn's critical path. |
| Own live-eval harness instead of ADK's `AgentEvaluator` | Each eval run needs a fresh database and API so bookings and lockouts don't leak between runs ([ADR-008](adr/ADR-008-eval-harness-design.md)). | More code to maintain; its grading is tested offline. |
| Channel-agnostic agent library | Part 2 (voice) reuses tools, policy and state; only the channel adapter and turn source change ([ADR-003](adr/ADR-003-cascade-live-callbacks.md), [ADR-012](adr/ADR-012-voice-cascade-spikes.md)). | Slightly more structure than a single-channel bot needs. |

## Testing strategy

| Layer | What it proves | Runs |
|---|---|---|
| Domain unit + property tests | Availability, office hours, grid, lead time, closed dates, DST, insurance matching. Hypothesis checks that every slot is in hours and on the grid, and never overlaps a booking. | Every push; `domain/` has 100% branch coverage |
| API component tests | Status codes, problem details, idempotency, ETags, verification, lockout | Every push |
| PostgreSQL integration | Exclusion constraint, migrations, the immutable-type trigger, and a 12-way parallel booking race on one slot that must produce exactly one booking | Every push (Testcontainers) |
| Contract | Schemathesis fuzzes the API against `openapi.yaml`; the spec is checked for drift | Every push |
| Agent tools and policy | Tool argument checks, error mapping, verification and commit gates, emergency screening (including history-versus-now cases), circuit breaker | Every push |
| Agent orchestration | A scripted model (`ScriptedLlm`) drives the real ADK runner through planned tool calls, proving that a write without a yes is blocked, an unverified cancel is blocked, and a button confirm makes no model call | Every push |
| Voice pipeline | The voice cascade with fake speech-to-text and text-to-speech (audio mocked): every Part 1 flow by voice, interruptions, silence timers, held turns, the spoken-yes rule, emergency screening before any model call, and the WebSocket route's limits ([VOICE.md](VOICE.md#where-to-look)) | Every push |
| Widget | Rendering, accessibility (axe-core, no violations), SSE handling, and Playwright end-to-end tests against the Compose stack | Every push |
| Live evals | Text: 94 items (84 gated) against the real Gemini models, Model Armor and the classifier: database-outcome checks, tool-path checks, fact checks and a calibrated LLM judge. Last full run: safety 20/20 items on every run, quality 100% of 189 runs; the safety set rerun after V7 (21 items) passed 105/105. Voice: 29 items with synthetic spoken callers; safety 35/35 runs, other runs 60/66 (90.9%) ([EVALS.md](EVALS.md)) | On demand (`make evals`, `make evals-voice`); results committed in `test-results/evals/` |

Live evals are not run on every push because they cost money, vary between runs and can hit shared-capacity `429`s. Their method is in [EVALS.md](EVALS.md).

## Security and threat model

The full HIPAA safeguard mapping, data-protection and supply-chain controls are in [SECURITY_AND_COMPLIANCE.md](SECURITY_AND_COMPLIANCE.md); this section covers the threat model. Patient data is synthetic until the hospital signs a BAA with Google. The system is built to the HIPAA Security Rule's technical safeguards, OWASP ASVS 5.0 Level 2 for both APIs, and the OWASP Top 10 for LLM Applications (2025).

### STRIDE

| Threat | Example | Controls |
|---|---|---|
| **S**poofing | Someone calls `scheduling-api` directly, or poses as a patient | Cloud Run IAM allows only the gateway's service account, plus an in-service ID-token check. Patients must verify by code or name and date of birth; tokens are HMAC-signed, scoped to one appointment and expire after 15 minutes. |
| **T**ampering | Forged slot ids, edited requests, replayed writes | HMAC-signed `slot_id`s and tokens; `If-Match` ETags; `Idempotency-Key` with a request hash (`422` on reuse with a different body). |
| **R**epudiation | "I never cancelled that" | Append-only `appointment_events`; structured audit logs with hashed session references; Cloud Audit Logs for Cloud SQL and Secret Manager. |
| **I**nformation disclosure | Enumerating appointments, leaking personal data in logs | Lookup is a POST (no personal data in URLs); lockout per name, code and client IP; a log scrubber; OpenTelemetry message capture off; history masks dates of birth and shows only the last 4 characters of a code. |
| **D**enial of service | Floods of sessions or messages; cost abuse | Access code at session creation; per-IP and per-session rate limits; 40 turns per session and 8 model calls per turn; a 30 s turn cap; Cloud Run `max-instances`; a billing budget alert. |
| **E**levation of privilege | Prompt injection making the agent act on another patient's appointment | Tools act only on appointments verified in this session; the API requires that appointment's token; the only write tool sits behind the commit gate; least-privilege service accounts and no service-account keys. |

### Voice: microphone and WebSocket

| Threat | Example | Controls |
|---|---|---|
| Spoofing | A page on another site opens the voice WebSocket with the user's cookie | The WebSocket checks `Origin` against the allowed origins before accepting, and needs the same access-code-gated session cookie as text chat. No token or code travels in the URL. |
| Tampering | A crafted client sends a fake `playback_done` to make a yes count before the readback was heard | A yes counts only for a readback whose reply id the server issued, acknowledged after its audio was sent, and the next caller turn; an early, unknown or missing acknowledgement never allows a commit (`test_playback_done_early_cut_unknown_and_missing_never_allow_commit`). Writes still go through the same commit gate, verification and API checks as text. |
| Information disclosure | Recording or leaking the caller's voice | No audio is stored (`RunConfig(save_live_blob=False)`); transcripts are text in the ADK session with the same log redaction as text chat; no message content in logs or traces. The browser asks for microphone permission, which is used only while a call is open, and capture stops when the call ends. |
| Denial of service and cost | Flooding audio, many calls, long calls | Audio is rate-limited to 1.5× real time with a 5 s burst and a 10 s server buffer; invalid frames close the socket; per-IP rate limit on connect; 4 calls per instance; 3 calls and 20 minutes per session a day; 300 voice minutes a day in total; 10 minutes and 80 turns per call. |
| Elevation of privilege | Spoken prompt injection | Each spoken turn is screened (crisis phrases before any model call, then the classifier and Model Armor) and model output is held until screening passes; the tools and their verification are the same as text. |

### OWASP Top 10 for LLM Applications (2025)

| Risk | Controls |
|---|---|
| LLM01 Prompt injection | Model Armor once per user turn; no tool fetches URLs or does open-ended lookups; every action is bounded by server-side verification and the commit gate, so an injected instruction cannot reach another patient's data or write without a yes. Covered by eval cases. |
| LLM02 Sensitive information disclosure | Name and date of birth never stored in session state or sent in headers; tokens instead; history masking; no message content in logs or traces. |
| LLM05 Improper output handling | The widget renders model text through a restricted Markdown renderer under a strict CSP; slot cards and outcome cards are built from tool results, not model text. |
| LLM06 Excessive agency | One write tool, gated by an explicit, bound yes; tools take only the arguments they need; the API rejects anything invalid regardless of the agent. |
| LLM10 Unbounded consumption | Turn and call limits per session, rate limits, the access code, `max-instances` and a budget alert. |

### Known risks we accept in v1

- No network layer in front of `scheduling-api`; a stolen gateway token would be usable from anywhere until it expires (about an hour). Mitigated by having no service-account keys and an alert on key creation.
- The access code is shared, so anyone who has it can chat. It protects the demo, not patient data.
- Lockout by name is shared: two patients with the same common name share a lockout counter.
- In-app rate limits are per instance, not global.
- The emergency and medical-advice wording needs clinical sign-off before real patients.

## Deployment and operations

- Both services run on Cloud Run from images pinned by digest. Cloud SQL (PostgreSQL 17) has a private IP and IAM database authentication. Secrets are in Secret Manager. Everything is in Terraform ([`infra/terraform/`](../infra/terraform/README.md)).
- CI (`.github/workflows/ci.yml`) runs on every push: lint and type checks, architecture boundaries (`import-linter`), unit, PostgreSQL integration, widget and Playwright tests with coverage gates, Terraform validation, and security scans (gitleaks, pip-audit, npm audit, Trivy, CodeQL). Actions are pinned by commit SHA.
- Traces, logs and metrics go to Cloud Trace, Logging and Monitoring through OpenTelemetry, with message content excluded. SLO burn-rate alerts cover API availability, chat turn success and time to first token.

### Rotating secrets

All secrets live in Secret Manager. Rotate by adding a new version and redeploying the services that read it.

- **Chat access code (`CHAT_ACCESS_CODE`):** new chats need the new code at once. Chats already open carry on until they end or idle out (15 minutes), because the code is checked only when a chat starts. Share the new code with testers separately.
- **`HASH_HMAC_KEY`:** every keyed hash changes, so active lockout windows reset, idempotency keys still in flight can no longer be matched, and pending bookings awaiting a yes (at most 10 minutes old) are refused on confirm and must be proposed again ([ADR-009](adr/ADR-009-pending-action-pii-sealing.md)). Rotate at a quiet time.
- **`SLOT_TOKEN_HMAC_KEY`, `APPOINTMENT_TOKEN_HMAC_KEY`:** slots offered and verification tokens issued before the rotation stop working; patients pick a time again or verify again. Both expire within 15 minutes anyway.

## Production path (described, not built)

v1 is deliberately small: one GCP project, Terraform applies by hand, images pinned by digest. These are the next steps before real patients and real traffic, in rough order. The compliance gates are listed in [SECURITY_AND_COMPLIANCE.md](SECURITY_AND_COMPLIANCE.md#before-real-patient-data).

**Delivery**
- An automated `deploy.yml`: build once; attach an SBOM and SLSA v1 Build L3 provenance (GitHub OIDC with `actions/attest-build-provenance`); deploy by digest as a zero-traffic tagged revision (`gcloud run deploy --no-traffic --tag`); smoke-test the tag's URL; then shift traffic. Rolling back is routing traffic to the previous revision.
- Binary Authorization, so only images with verified provenance can run.
- The deploy identity stays least-privilege. The custom `riverbendCloudRunDeployer` role already omits `run.routes.invoke` and `run.jobs.run`; in the pipeline, `run.jobs.run` is granted only on the two migration jobs.

**Network and edge**
- A network layer in front of `scheduling-api` (internal-only ingress or Private Service Connect). This is a Terraform-only change with no application changes, and it is recommended before real patient data ([ADR-010](adr/ADR-010-scheduling-api-iam-only-ingress.md)).
- An external HTTPS load balancer on the hospital's domain, with Cloud Armor (WAF and edge rate limits) and Cloud CDN for the widget.
- VPC Service Controls and Private Service Connect for Google APIs (these need a GCP Organization), and CMEK if the hospital requires customer-managed keys (on Cloud SQL that means a new instance).

**Scale and resilience**
- `enable_sql_ha=true` for a regional, high-availability Cloud SQL instance. It was applied and failed over live on 2026-11-28, then switched off to save cost. The SLO targets rise with it to 99.9% (API) and 99.5% (chat turns).
- Rate limits and circuit-breaker state shared across instances, instead of per instance.
- k6 load tests for the latency SLOs. Booking contention is already proven by the parallel-race test.

**Access**
- reCAPTCHA Enterprise at session creation was dropped because the access code already gates the chat. Add it back, with a live test, if the chat is ever opened without a code ([ADR-011](adr/ADR-011-shared-chat-access-code.md)).
- Beyond the shared code: per-person invite codes, Identity-Aware Proxy for staff testers, or real patient sign-in.

**Voice.** Telephony through a SIP provider (Twilio or LiveKit SIP) as a separate voice service that reuses `riverbend_agent` and the `VoicePipeline` interface; a project-wide cap on concurrent voice calls to match the speech-to-text session quota; and a TTS quota increase. See [VOICE.md](VOICE.md#known-limitations).
