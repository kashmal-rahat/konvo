# Riverbend Scheduling Assistant: Text Chat Plan

Status: approved, revision 5 · Date: 2026-11-27 · Scope: the text chat. Voice is designed for here and built later (ADR-012).

Revision 4 incorporated all approved design-review updates (button commits with no synthetic function calls, row-lease session lock, replacement-scoped slots, keyed HMAC subkeys, shielded commits, non-wedging idempotency leases, fail-safe `K_SERVICE` stub guard, and single-project cleanup). **Revision 5** (owner-approved 2026-11-27) makes two changes: `scheduling-api` is protected by **Cloud Run IAM instead of internal-only ingress**, which drops the `run.app` private DNS zone ([ADR-010](../adr/ADR-010-scheduling-api-iam-only-ingress.md)), and the public chat is gated by a **shared chat access code** at session creation ([ADR-011](../adr/ADR-011-shared-chat-access-code.md), new milestone M8.5). Full decision history is logged in `docs/history/PROGRESS.md`.

> **This is the design plan.** What v1 actually built, and where it differs from this plan (for example, the eval judge model, no automated deploy pipeline, and transcripts rendered from the eval run), is described in [ARCHITECTURE.md](../ARCHITECTURE.md), [SECURITY_AND_COMPLIANCE.md](../SECURITY_AND_COMPLIANCE.md) and [ASSUMPTIONS.md](../ASSUMPTIONS.md). Each claim about GCP or ADK was checked against current documentation and source (ADK Python 2.15.1) before the change was made.

Decisions already taken with the product owner:

| Question | Decision |
|---|---|
| Patient channel for text | Embeddable **web chat widget** on the hospital website |
| Compliance posture | **HIPAA-ready design**: synthetic data only until a Google Cloud BAA is in place |
| System of record | **Our own scheduling service on Cloud SQL for PostgreSQL** |
| Live evals | **Manual `make evals` runs with committed results** (revised 2026-11-29; originally on every push via WIF). Push CI stays deterministic. |
| Environments & GCP project | **Single environment, single GCP project.** All Terraform (`infra/terraform/`), config, CI/CD, live evals (using a least-privilege SA in the same project), and Cloud Run deployments target one GCP project with no `dev`/`staging`/`prod` split, no environment-specific suffixes, and no hard-coded project IDs/regions/domains. |
| Source of truth | `docs/requirements/text-chat.md` and `config/seed/riverbend-seed-data.json` are authoritative; if this plan and `docs/requirements/text-chat.md` ever disagree on requirements or business rules, `docs/requirements/text-chat.md` wins. |

---

## 1. Guiding principles

1. **Policy in code, language in the model.** Every business rule in the requirements is enforced deterministically, either in the scheduling service or in agent callbacks. The model can phrase things badly. It cannot double-book, invent a time, skip identity verification, change an appointment type, or commit without an explicit yes. Prompts are a second line of defence, never the only one.
2. **The scheduling API is the source of truth and is safe on its own.** The API rejects every invalid request, even one from a compromised or prompt-injected agent.
3. **Channel-agnostic core.** Tools, policy, state and instructions are shared. A channel (web chat now, voice later) is a thin adapter. This is what lets voice arrive without reworking the text chat.
4. **Minimise patient data everywhere.** Personal data stays out of URLs, logs, trace attributes and metric labels. Session data has a retention limit.
5. **Everything measurable.** Every rule has a unit test. Every conversational behaviour has an eval. Every production path has a trace.

---

## 2. Architecture overview

```mermaid
flowchart LR
  subgraph Browser
    W[Chat widget<br/>Lit web component]
  end
  subgraph GCP["Single GCP project · compute in us-central1 · Direct VPC egress (PRIVATE_RANGES_ONLY)"]
    GW[conversation-gateway<br/>Cloud Run · FastAPI · ADK Runner<br/>serves widget + demo page · access-code gate · in-app rate limits]
    API[scheduling-api<br/>Cloud Run · FastAPI · IAM-only invoker: gateway SA]
    SQL[(Cloud SQL Postgres 17<br/>private IP · IAM auth<br/>db: scheduling, db: agent_sessions)]
    GEM[Gemini on Agent Platform<br/>global endpoint by default, 'us' for US processing]
    MA[Model Armor<br/>us-central1 regional endpoint]
    SM[Secret Manager]
  end
  W -- SSE + static widget, same *.run.app origin --> GW
  GW -- tool calls, ID-token auth --> API
  GW --> GEM
  GW --> MA
  GW -- ADK DatabaseSessionService --> SQL
  API --> SQL
  GW & API --> SM
  GW & API -- OTel --> OBS[Cloud Trace · Logging · Monitoring]
```

### Components

| Component | Responsibility | Tech |
|---|---|---|
| `scheduling-api` | The required scheduling API, built as a real service. It owns appointments, availability, insurance, clinic info and every scheduling rule. | Python 3.13, FastAPI, Pydantic v2, SQLAlchemy 2 (async) + asyncpg, Alembic |
| `conversation-gateway` | Public chat API, access-code-gated anonymous session management, rate limiting. It hosts the ADK `Runner` and the agent. | Python 3.13, FastAPI, Google ADK (Python) |
| `riverbend_agent` (library) | Channel-agnostic agent: instructions, tools, callbacks, typed state, API client. Imported by the gateway now and by the voice worker later. | Google ADK, httpx, Pydantic |
| `riverbend_contracts` (library) | Hand-written shared Pydantic models (DTOs, error codes), imported by both services. These models are the source; FastAPI generates `openapi.yaml` from them, and CI checks the committed spec for drift. Nothing is generated from the spec, so there is no generation cycle. | Pydantic |
| `chat-widget` | Accessible, embeddable chat UI with confirm and decline buttons for pending actions. | TypeScript, Lit, Vite, Vitest, Playwright |
| `infra/` | All cloud resources. | Terraform |

### Why two services, not one

The scheduling API and the agent have different trust levels, scaling profiles and change rates. Keeping them separate does four things:

- It enforces "the API is safe on its own" at a service and identity boundary: only the gateway's service account may invoke it (Cloud Run IAM), and the service verifies that caller's ID token itself (§6).
- It lets the voice worker call the same API without importing gateway code.
- It mirrors the eventual production integration, where the API becomes a facade over the EHR.

The cost is one extra network hop of roughly 5–15 ms inside the region, which is negligible next to model latency.

---

## 3. Technology choices and justification

### 3.1 Language: Python 3.13
ADK's richest SDK is Python. Its cascade voice architecture (`CascadeLive`), which lets **one agent definition serve both `run_async` (text) and `run_live` (voice)**, is Python-only. LiveKit telephony integration is also Python-only. Choosing anything else would close off the cheapest route to voice.

Tooling:
- `uv` workspaces with a lockfile that records hashes
- `ruff` for linting and formatting
- `mypy --strict`, with `pyright` in the editor
- `import-linter` to enforce the architectural layering

### 3.2 Agent framework: Google ADK (Python), pinned
Reasons:
- It is a first-party framework on GCP.
- Its callbacks (`before_model`, `before_tool`, `after_tool`, `on_tool_error` and others) give the hooks needed for deterministic guardrails.
- It has built-in evaluation (`AgentEvaluator`, `adk eval`, evalsets, LLM-judged rubric metrics).
- It has OpenTelemetry instrumentation.
- Its session services are interchangeable.
- The same `Agent` runs under `run_async` and `run_live`.

How we pin it:
- An exact pin in `uv.lock`, at version ≥ 2.13.0. That version adds `GeminiSTT`/`GeminiTTS` for `CascadeLive`, which the voice prototype in Phase 0 needs. The latest release is 2.15.1 (2026-11-24).
- `CascadeLive` is marked `@experimental`. It is used only in voice code, behind our own `VoicePipeline` interface, so an API change touches one module.
- Renovate opens the upgrade PRs.
- An upgrade merges only after the full eval suite passes.

**Single agent, not a multi-agent tree.** There are about ten tools and one coherent persona. Routing across sub-agents adds latency, which is worse for voice, adds hand-off failure modes, and makes evals harder to read. We would only consider splitting if the tool count grew past about 20 or the evals showed tool confusion.

### 3.3 Models

| Role | Model | Why |
|---|---|---|
| Agent reasoning (text — demo main model) | **`gemini-3.8-flash`** (GA, mature) | Demo main model on `GOOGLE_CLOUD_LOCATION=global`, selected because `gemini-4-hydrogen` returned sustained HTTP 429s on both `us` and `global` in 2026-11-28 live probes and testing. Cloud Billing lists the same token price (\$1.65 / \$8.25 per 1M input/output tokens) as Hydrogen. |
| Intended primary model (to re-test in M9) | `gemini-4-hydrogen` (GA 2026-11-12) | Remains the intended production model (fast agentic tool calling, 1M context, `thinking_level=LOW`; `MINIMAL` returns HTTP 400) and default in code; re-test it with the M9 eval suite once Vertex AI capacity stabilizes (future work). |
| Fallback (demo backup) | `gemini-3.5-flash-lite` (GA) | Verified in Spike 1, Spike 1b (`gemini-3.8-flash` → `gemini-3.5-flash-lite` handoff), and the 15-turn guardrail suite on `global`. The circuit breaker switches to it on primary 429 or first-token timeout (§5.7). |
| Pre-screen classifier (emergency and medical-advice intent) | `gemini-3.5-flash-lite` plus a deterministic keyword layer | A cheap, fast second opinion before the main model sees the turn. |
| Prompt-injection / jailbreak screening | Model Armor | A managed service called from the same callback. |
| Eval judge | `gemini-3.5-flash-lite` (owner decision 2026-11-29) | Fast and with spare capacity; `gemini-4-carbon` returned `429` on every call in the M9 smoke run. Code grades outcomes, tool paths and facts; the judge only answers yes/no quality questions, and is calibrated against hand-labelled transcripts (≥ 90 % agreement required). It is the agent's fallback model, so turns the fallback answered are graded by the same model; the report shows which model answered each turn. |
| Voice (recommended) | Cascade: `GeminiSTT` (`gemini-3.5-transcribe-live`), Hydrogen as the text model, `GeminiTTS` (`gemini-3.8-flash-tts`) | Reuses the text-chat agent unchanged and keeps a text boundary so guardrails apply before speech is synthesised. |
| Voice (alternative) | Speech-to-speech: `gemini-3.8-live` (GA) | Lowest latency, but it needs a second agent definition (the tools are shared) and guardrails only see transcripts. |

How models are selected and configured:
- **Every model ID is configuration** (`AGENT_MODEL`, `AGENT_FALLBACK_MODEL`, `EVAL_JUDGE_MODEL`), never a code constant.
- **No multi-model bake-off for v1.** The model choice is documented from live evidence (2026-11-28: Hydrogen returned sustained `429`s on `us` and `global`; Flash and Flash-Lite passed the guardrail script). The M9 eval suite (~60 cases × 3 runs) is the quality record for the configured models; re-running it on Hydrogen is future work.
- Gemini 4 Neon is excluded. It is listed on Agent Platform (`global`, `us`, `eu`), but only "to verified enterprise customers in select regions". It is not in the GA model list, and Google's HIPAA guidance says not to use pre-GA offerings with patient data. Its frontier-level reasoning also isn't needed for about 11 tools.
- **Two location settings, not one.** Current model pages list Hydrogen, 3.8-flash and 3.5-flash-lite only on `global` and the `us`/`eu` multi-regions, not on `us-central1`.
  - `GOOGLE_CLOUD_LOCATION=global` is the standing default Gemini endpoint (`aiplatform.googleapis.com`) because `us` capacity for Hydrogen was insufficient in testing. If a hospital client requires US data residency, switch to `GOOGLE_CLOUD_LOCATION=us` (`aiplatform.us.rep.googleapis.com`) with a model that has sufficient `us` capacity.
  - `GCP_REGION=us-central1` stays a US region for Cloud Run, Cloud SQL, Model Armor and, for voice, the Live models, which need a regional endpoint.

### 3.4 Storage: Cloud SQL for PostgreSQL 17
- **Double-booking is made impossible at the database level.** An exclusion constraint does it: `EXCLUDE USING gist (resource_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&) WHERE (status <> 'cancelled')`. No application-level race condition can get past it. This is the main reason for choosing Postgres over Firestore.
  - The GiST equality on `resource_id` needs `CREATE EXTENSION IF NOT EXISTS btree_gist;`. This goes in the first Alembic migration.
- **Connections use IAM authentication with automatic token refresh.** IAM tokens expire after an hour, so a static connection URL fails. Cloud Run's built-in Cloud SQL socket documents no IAM login, so we don't use it. Instead:
  - Both services build their SQLAlchemy `AsyncEngine` with the **Cloud SQL Python Connector** (`enable_iam_auth=True`, `ip_type=PRIVATE`, asyncpg driver).
  - The gateway passes that engine to ADK through `DatabaseSessionService(db_engine=...)`. The constructor accepts this; the gateway then owns disposing the engine.
  - The fallback, if asyncpg + IAM misbehaves in the spike, is the Cloud SQL Auth Proxy v2 as a sidecar with `--auto-iam-authn`.
- Instance settings:
  - Edition explicitly set to **`ENTERPRISE`** (PostgreSQL 17 defaults to `ENTERPRISE_PLUS`, which does not support shared-core or `db-custom-*` tiers; `ENTERPRISE` supports both `db-g1-small` and `db-custom-1-3840` in-place)
  - Private IP only, with IAM database authentication and no passwords
  - Google default AES-256 encryption at rest (satisfies HIPAA encryption at rest; CMEK omitted for v1, see §14)
  - Single-zone `db-g1-small` by default (`enable_sql_ha=false`; shared-core has **no Cloud SQL uptime SLA**); setting `enable_sql_ha=true` enables Regional HA + dedicated-core `db-custom-1-3840` (covered by Cloud SQL's 99.95% SLA) on the same `ENTERPRISE` edition
  - Point-in-time recovery (always on)
  - Automated backups (always on)
  - Deletion protection
- **ADK sessions live in a separate database on the same instance** (`agent_sessions`), through `DatabaseSessionService` with asyncpg. The managed Agent Platform Sessions service was rejected for now. That would add a second store holding patient data, and its BAA coverage and retention controls must be verified first (see §13). Keeping sessions in Postgres gives us control over retention: a scheduled job deletes sessions 30 days after their last activity.

### 3.5 Compute and deployment: Cloud Run (both services)
Cloud Run was chosen over Agent Platform's Agent Runtime (formerly Agent Engine) for these reasons:
- The web chat needs its own HTTP surface: SSE streaming, cookie sessions, CSRF protection, widget serving and custom rate limits. Cloud Run gives full control over all of that.
- The voice channel needs WebSockets and long-lived workers. ADK's LiveKit guide documents Cloud Run with `--no-cpu-throttling` and `--min-instances=1`.
- One platform for both services means one IAM model, one network setup and one deployment pipeline. Networking (revision 5, [ADR-010](../adr/ADR-010-scheduling-api-iam-only-ingress.md)):
  - Both services use **Direct VPC egress (`PRIVATE_RANGES_ONLY`)** on a `/26`+ subnet, **only** so they can reach the private-IP Cloud SQL instance. Gemini (`aiplatform.googleapis.com` on `global` by default, or `aiplatform.us.rep.googleapis.com` when `us` is configured), Model Armor (`modelarmor.<region>.rep.googleapis.com`) and `scheduling-api`'s `*.run.app` URL are reached over Google's standard public endpoints, not the VPC. No Cloud DNS private zone for `run.app` and no Private Google Access are required.
  - `scheduling-api` uses **ingress `all` with IAM-only invocation**: the only principal holding `roles/run.invoker` on it is the `conversation-gateway` service account, set through an **authoritative** Terraform IAM policy (never `allUsers` or `allAuthenticatedUsers`). Cloud Run rejects calls without a valid Google identity token for an authorised principal before they reach the container, and the service also verifies the caller's ID token itself (M4, §6).
  - Rejected alternative (revision 4): internal-only ingress, which per current Cloud Run docs needs the caller's traffic to "route through a VPC network that's considered internal" (here, Private Google Access plus a private DNS zone resolving `run.app` to `private.googleapis.com`). It adds a network layer of defence but is the most fragile part of the setup. It remains the documented production hardening path before real patient data (§3.7, §14).
- Cloud Run is covered by the Google Cloud BAA. `max-instances` caps compute spend on the public gateway URL.

The trade-off is that we wire up OpenTelemetry and sessions ourselves instead of getting them managed. We accept that. ADK already emits OpenTelemetry spans.

Delivery:
- **v1 deploys through Terraform** with images pinned by **digest** in Artifact Registry. An automated deploy pipeline is **not built in v1**; it is documented as the production path in `docs/ARCHITECTURE.md`: zero-traffic tagged revisions with a smoke test before shifting traffic, SBOM and SLSA provenance, and `run.jobs.run` granted only on the two migration jobs.
- Binary Authorization is **deferred to after v1**. Digest pinning plus provenance from a WIF-only pipeline covers the v1 risk. The attestor-key management and break-glass process are worth adding once there is more than one deploy path.

### 3.6 Front end: Lit web component, served from `conversation-gateway` (same origin in v1)
A web component embeds in any hospital CMS without a framework conflict, using Shadow DOM for style isolation. In v1, `conversation-gateway` serves the built widget bundle and demo page directly from a configurable `WIDGET_DIST_DIR` on the same `*.run.app` origin (keeping `__Host-` session cookies working without an LB or CDN). Moving the bundle to Cloud Storage + Cloud CDN behind an External HTTPS LB is documented in `docs/ARCHITECTURE.md` as the production hardening path.

Behaviour:
- When no chat session is active, the widget first tries `POST /v1/chat/sessions` with no code. If the gateway answers `403 access_code_required`, the widget shows an accessible **access-code screen** (§6, [ADR-011](../adr/ADR-011-shared-chat-access-code.md)); if the gate is disabled, the session is created and the chat opens directly. The widget needs no configuration to know which mode is on. Focus moves to the input after a user action (Start new chat, or an error on submit), never on initial page load. The code is sent only in the `POST /v1/chat/sessions` body, held in a JavaScript variable just for that request, and never written to `localStorage`, `sessionStorage`, cookies or the URL. Starting a new chat after End chat or an idle timeout asks for the code again.
- SSE streams agent tokens.
- **Offered slots render as selectable cards built from the `find_available_slots` tool result**, not from the model's prose. The patient picks from what the API returned. The gateway sends the card data as a `slots` SSE event.
- Pending actions render as an accessible readback card with **Confirm** and **Change** buttons. The card is built from the stored `PendingAction`, not from model text.
- Confirmation outcomes include a **Copy confirmation code** button, and **End chat** reminds the patient to save their confirmation code before clearing the conversation and invalidating the session immediately (§6), since v1 has no email or SMS delivery.
- The target is **WCAG 2.2 AA**: keyboard-only use, ARIA live regions, contrast and focus management.

### 3.7 Infrastructure as code: Terraform
- Single Terraform root (`infra/terraform/`) targeting the single GCP project via `variables.tf` and gitignored `terraform.tfvars` (no `dev`/`staging`/`prod` split or environment suffixes)
- Remote state in a GCS bucket with versioning
- Modules: `network`, `sql`, `run-service`, `iam`, `monitoring`
- One optional hardening flag (default `false`; tested live once in M10, then turned off, and verified in CI `terraform plan` with it set to `true` so it does not rot):
  - `enable_sql_ha`: switches Cloud SQL from single-zone `db-g1-small` to Regional HA + dedicated-core `db-custom-1-3840`
- Dropped from v1 Terraform and documented in `docs/ARCHITECTURE.md` as the production hardening path: External HTTPS LB + Cloud Armor + Cloud CDN (custom domain/WAF), **reCAPTCHA Enterprise bot scoring at session creation** (dropped in revision 5 because the shared access code already gates session creation; the gateway hook is removed in M8.5 rather than kept as dead code, and is worth adding back if the chat ever goes public without a code, [ADR-011](../adr/ADR-011-shared-chat-access-code.md)), VPC-SC + PSC (requires a GCP Organization), CMEK (requires a new Cloud SQL instance if customer-held keys are mandated), and **restoring a network layer in front of `scheduling-api`** (internal-only ingress via Private Google Access + a `run.app` private DNS zone, or Private Service Connect). The last one is a Terraform-only change with no application code changes ([ADR-010](../adr/ADR-010-scheduling-api-iam-only-ingress.md)).
- Identity guardrails that replace the dropped network layer (tested in M10, [ADR-010](../adr/ADR-010-scheduling-api-iam-only-ingress.md)):
  - `scheduling-api`'s invoker policy is authoritative in Terraform (`google_cloud_run_v2_service_iam_policy` or `_binding`, never `_member`) and grants `roles/run.invoker` to the gateway service account only.
  - A WIF check in `nightly.yml` (manual `workflow_dispatch` for now; a daily schedule in production) fails if that policy contains any other principal, including `allUsers` or `allAuthenticatedUsers`.
  - Terraform never creates `google_service_account_key` resources (CI fails if one appears), and a log-based alert fires on any service-account key creation in the project. The project has no GCP Organization, so the org policy that blocks key creation is not available.

---

## 4. Domain model and scheduling rules (scheduling-api)

### 4.1 Architecture inside the service
Hexagonal (ports and adapters), with the layering enforced by `import-linter`:

```
scheduling_api/
  domain/          pure: entities, value objects, availability algorithm, rules, errors. No I/O, no framework.
  application/     use cases (BookAppointment, Reschedule, Cancel, Confirm, FindAvailability, CheckInsurance)
  ports/           AppointmentRepository, Clock, CodeGenerator, ClinicCatalog (Protocol classes)
  adapters/
    persistence/   SqlAlchemyAppointmentRepository, InMemoryAppointmentRepository (tests and local)
    catalog/       SeedFileClinicCatalog (loads and validates riverbend-seed-data.json)
    http/          FastAPI routers, DTOs, RFC 9457 error mapping
  config.py        pydantic-settings
```

`Clock` is injected. That makes "now" deterministic in tests, evals and transcripts. There are no stray `datetime.now()` calls.

### 4.2 Data model (sketch)

```
appointment_types   (seeded from seed data; id, name, duration_minutes)
resources           (id, name): one row, "Outpatient Clinic", in v1; the model supports N
appointments
  id               uuid (v7, time-ordered)
  confirmation_code char(8) unique: Crockford base32, CSPRNG, ~40 bits of entropy
  type_id          fk, immutable after insert (enforced by a trigger, as defence in depth)
  resource_id      fk
  patient_name     text            (normalised copy kept in patient_name_key for lookup)
  patient_dob      date
  starts_at/ends_at timestamptz (UTC)
  status           enum: booked | confirmed | cancelled
  version          int  (optimistic concurrency, exposed as ETag)
  created_at/updated_at
  EXCLUDE constraint (above); CHECK (ends_at > starts_at)
appointment_events  append-only audit: (appointment_id, event, actor, at, before, after)
idempotency_keys    ((caller, session_ref_hash, route, key) PK, status: in_progress|completed|failed, in_progress_expires_at, request_hash, appointment_id, http_status, problem_code, problem_detail, event_type, expires_at) -- domain-separated HMAC request_hash; 10 s in-progress lease; deleted on 5xx; no raw PII/tokens; replays current appointment state + fresh token (or stored 4xx problem_code)
verification_attempts (target_key_hash, client_key_hash, at, success)   -- server-side lockout using domain-separated HMAC-SHA256 subkeys derived from HASH_HMAC_KEY (§4.4)
handoff_requests    (id, reason, conversation_ref, created_at, status)
```

### 4.3 Availability algorithm (pure function)
`available_slots(type, from, to, now, hours, closed_dates, bookings) -> list[Slot]`
1. Iterate over local dates in `America/Denver` (`zoneinfo`) between `from` and `to`. The booking window is 60 days (today through today + 60, `MAX_BOOKING_HORIZON_DAYS`, owner decision 2026-11-29), and one query may cover at most 31 days.
2. Skip Sundays (`null` hours) and `closedDates`.
3. Generate candidate starts on a **15-minute grid** from open time, keeping those where `start + duration <= close`.
4. Drop any slot where `start < now + MIN_LEAD` (default 60 min, configurable).
5. Drop any slot that overlaps a non-cancelled booking on the resource.
   - **Exception:** if `for_appointment_id` is given (see below), that appointment's own booking is ignored. Its current time then shows as available for the change.
6. If `time_from`/`time_to` (local times) are given, keep only slots that start inside that window.
7. Return the slots as RFC 3339 timestamps with the Denver offset, each with an **opaque, HMAC-signed `slot_id`**. The signed payload is `{type, start, exp (15 min), for_appointment_id | null}`.

**Slots scoped to a change.** Rescheduling or replacing an appointment needs slots that may overlap the appointment being changed. Two examples: replacing a Tue 14:00 Follow-up with a Tue 14:00 Annual Physical, or moving a 30-minute visit 15 minutes later. So:
- `GET /v1/availability` and `find_available_slots` accept an optional **`for_appointment_id`**.
- That parameter **requires a valid `X-Appointment-Token` for that appointment**, so a caller can't use it to probe someone else's booking times. Without the token the API returns 403.
- The id is bound into the signed `slot_id`:
  - Plain `POST /v1/appointments` **rejects** any slot whose `for_appointment_id` is set.
  - `PATCH /{id}` and `:replace` accept only slots whose `for_appointment_id` equals the `{id}` in the path, or unscoped slots.
- Inside the write transaction:
  - A reschedule is an in-place `UPDATE`. The exclusion constraint compares only *other* rows, so overlapping the appointment's own old time is allowed.
  - `:replace` first sets the original to `cancelled` and then `INSERT`s the new row. The constraint's `WHERE status <> 'cancelled'` frees the old range.
  - The `patient_conflict` check excludes the appointment being changed.

The response contains three things:
- A **per-day summary**: date, number of open slots, first and last start.
- A page of slots (`limit`, default 6, max 20). The default page is **spread across the range**: earliest first, then spaced out so morning, afternoon and later days are all represented. When `preferred_time` is given, the page is the slots closest to it instead.
- A `next_cursor` for the rest.

Without these, six slots on a 15-minute grid would cover about 75 minutes, and the agent would wrongly tell patients nothing else is open.

The signed `slot_id` is how "never invent times" becomes enforceable. The book and reschedule endpoints accept only a `slot_id`, not a free-form time. A `slot_id` the model made up fails signature verification. The server still re-validates every rule inside the write transaction, because a slot can be taken between the search and the booking. In that case it returns `409 slot_unavailable`.

Daylight saving time is handled by building local wall-clock times with `zoneinfo` and converting to UTC. Tests cover the 2027-03-14 and 2027-11-07 transitions.

### 4.4 Rules enforced server-side

| Rule | Enforcement | Error |
|---|---|---|
| No double-booking | Exclusion constraint + re-check inside the transaction | 409 `slot_unavailable` |
| No past bookings | `start > now` | 422 `slot_in_past` |
| Minimum notice | `start >= now + MIN_LEAD` | 422 `insufficient_lead_time` |
| Within office hours, start and end | Domain rule using the seed hours | 422 `outside_office_hours` |
| Closed dates | Domain rule | 422 `clinic_closed` |
| Reschedule keeps the type | PATCH schema has no `type` field, and its `slot_id` must encode the same type; DB trigger as well | 422 `type_change_not_allowed` (the message says to cancel and book anew) |
| Slots scoped to a change are used only for that change | `slot_id` signs `for_appointment_id`. A plain book with a scoped slot, or a change using a slot scoped to a different appointment, is rejected (§4.3). | 422 `slot_scope_mismatch` |
| No overlapping appointments for the same patient | Domain check, excluding the appointment being changed | 409 `patient_conflict` |
| Reads and mutations of an appointment need patient proof | `:search` (code, or name + DOB) and `POST /appointments` return a short-lived (15 min fixed), **HMAC-signed, appointment-scoped verification token**. Every read or mutation of that appointment needs it in the `X-Appointment-Token` header. Raw name and date of birth are sent once and never forwarded or stored again. Expired tokens return `verification_expired` (and do **not** increment lockout counters); the agent clears the token and prompts re-verification. | 403 `verification_failed` / `verification_expired` |
| Brute-force protection | `verification_attempts`: at most 5 failures per target key (`HMAC(subkey("lockout_name"), normalised_name)` for name+DOB lookups, so guessing different DOBs hits the same target; `HMAC(subkey("lockout_code"), code)` for code lookups) per hour, and at most 20 per client key (`X-Client-Ip-Hash`, computed as `HMAC(subkey("client_ip"), client_ip_prefix)` using IPv4 `/24` or IPv6 `/64` extracted per configurable `CLIENT_IP_MODE` — rightmost `X-Forwarded-For` entry on direct Cloud Run, or second-to-last behind an External LB — accepted only from the gateway SA) per hour, then a 15-minute lockout. Each subkey is derived from `HASH_HMAC_KEY` (Secret Manager) via HKDF/domain separation. Enforced **in the API**, so opening new chat sessions doesn't bypass it. Global spike alerts monitor across all patients. | 429 `verification_locked` |
| Confirmation code uniqueness | CSPRNG Crockford base32 code generation retries up to 5 times inside a `SAVEPOINT` if it hits the `confirmation_code` unique constraint (never retrying GiST slot conflicts). | 500 only if retries exhaust |
| Cannot modify past or cancelled appointments | Domain state machine | 409 `invalid_state` |
| Confirm only `booked` future appointments | State machine (`booked → confirmed`; a reschedule resets to `booked`) | 409 `invalid_state` |
| Idempotent mutations | `Idempotency-Key` header (IETF httpapi draft) on **every** mutating route: book, reschedule, cancel, confirm, replace. Scoped to `(caller, session_ref_hash, route, key)` (gateway forwards `HMAC(subkey("session_ref"), session_id)` in `X-Session-Ref-Hash`) with domain-separated HMAC `request_hash` validation (`422 idempotency_key_reused` on mismatch). `in_progress` rows carry a **10 s lease** (`in_progress_expires_at`) so a crashed worker's row can be taken over; while active, a concurrent request returns **`409 idempotency_in_progress`**. On a **5xx / unhandled error**, the `in_progress` row is **deleted** so retries succeed cleanly. Completed successes store `{appointment_id, http_status, event_type}` (no raw PII or tokens) and replay the appointment's **current state** plus a freshly minted `X-Appointment-Token`; deterministic 4xx failures store `{http_status, problem_code, problem_detail}` (no PII) and replay the same RFC 9457 error. | Replays current state or stored 4xx / 409 `idempotency_in_progress` / 422 `idempotency_key_reused` |
| Lost updates | `If-Match: <ETag>` on reschedule, cancel, confirm and replace | 412 `precondition_failed` |

### 4.5 HTTP API (documented in `docs/API.md` + generated `openapi.yaml`, OpenAPI 3.1)
All paths are versioned under `/v1`. Errors use **RFC 9457 `application/problem+json`** with a stable `code`. **Personal data never goes in a URL**, so lookup by name and date of birth is a POST.

| Capability | Route |
|---|---|
| List types | `GET /v1/appointment-types` |
| Availability | `GET /v1/availability?type=&from=&to=&time_from=&time_to=&preferred_time=&limit=&cursor=&for_appointment_id=` → per-day summary + slot page. `for_appointment_id` requires that appointment's `X-Appointment-Token` (§4.3). |
| Book | `POST /v1/appointments` (`Idempotency-Key`; body `{slot_id, patient:{name, dob}}`) → 201 + `confirmation_code` + verification token |
| Get by id | `GET /v1/appointments/{id}` + `X-Appointment-Token` |
| Look up by code or name+DOB | `POST /v1/appointments:search`. With `{code}`, it returns that appointment **whatever its status or date**, flagged `status` and `is_past`, so the agent can say "that one was already cancelled". With `{name, dob}`, it returns upcoming appointments, plus recent cancelled or past ones if `include_recent=true`. Each result carries its own verification token. |
| Reschedule | `PATCH /v1/appointments/{id}` `{slot_id}` + `X-Appointment-Token` + `If-Match` + `Idempotency-Key` |
| Cancel | `POST /v1/appointments/{id}:cancel` (a custom method under AIP-136, consistent with `:search`) + token + `If-Match` + `Idempotency-Key` → soft cancel, 200 with the final state. `DELETE` was dropped because RFC 9110 gives a DELETE body no defined meaning, and proxies and fuzzers handle it inconsistently. |
| Confirm attendance | `POST /v1/appointments/{id}:confirm` + token + `If-Match` + `Idempotency-Key` |
| Replace (type change) | `POST /v1/appointments/{id}:replace` `{slot_id}` (any type) + token + `If-Match` + `Idempotency-Key`. In **one transaction** it cancels the original and books the new appointment, with a new confirmation code. The original's slot counts as free for the new booking. If the booking fails, nothing changes. See §5.3. |
| Insurance | `GET /v1/insurance?plan=` → `{status: accepted / not_accepted / ambiguous, matched_plan, candidates[]}` |
| Clinic info and FAQs | `GET /v1/clinic-info` |
| Handoff | `POST /v1/handoffs` |
| Health | `GET /health/live`, `GET /health/ready` |

On lookup by code or name+DOB: the example shape in the requirements was a query string. We deliberately use a POST search and an opaque token header instead, so personal data never appears in URLs or access logs. This is recorded in ASSUMPTIONS.

**Insurance matching does not guess.** It is purely deterministic and works in four steps:
1. Normalise the input into a **word set**: NFKD-strip diacritics, casefold, strip punctuation and the words `"insurance"` and `"plan"`, so word order does not matter (e.g., `"Medicaid Colorado"` and `"Blue Cross Anthem"` match the same sets as `"Colorado Medicaid"` and `"Anthem Blue Cross"`).
2. Look up the normalized word set against the seed `acceptedPlans` and a curated, reviewed **alias table**. For example, `UHC` maps to UnitedHealthcare, `Anthem`, `Anthem BCBS`, and `Anthem Blue Cross Blue Shield of Colorado` map to Anthem Blue Cross Blue Shield, and `Health First Colorado`, `Colorado Medicaid`, and `Health First Colorado Medicaid` map to Colorado Medicaid (Health First Colorado). Plan-type variants (such as `"Aetna PPO"` or `"Cigna HMO"`) are deliberately not accepted outright.
3. Return one of three results:
   - An exact or alias word-set hit returns `accepted`.
   - A known-ambiguous word set returns `ambiguous` with candidates, and the agent asks a clarifying question. Examples:
     - bare `"BCBS"` or `"Blue Cross"` without `"Anthem"` (many independent regional Blue Cross Blue Shield plans exist)
     - `"Medicare Advantage"`, which private insurers administer
     - bare `"Medicaid"`, since only Colorado's Medicaid is accepted and out-of-state Medicaid is not
   - Before falling back to `not_accepted`, if the normalized words contain an accepted carrier name (`aetna`, `anthem`, the Blue Cross/Blue Shield family: `bcbs`/`blue cross`/`blue shield`/`bluecross`/`blueshield`, `cigna`, `humana`, `unitedhealthcare`/`uhc`, `medicare`, `medicaid`, `health first colorado`) or `"medicare advantage"` (e.g. `"Aetna PPO"`, `"Cigna HMO"`, `"BCBS PPO"`, `"Blue Cross Blue Shield of Colorado"`, `"Aetna Medicare Advantage"`, `"UHC Medicare Advantage"`, `"Medicare Part B"`), return `ambiguous` with that carrier's single seed plan as the candidate so the agent clarifies rather than wrongly rejecting a patient whose carrier is accepted.
   - Anything else (e.g. `"Kaiser"`, `"Tricare"`) returns `not_accepted`, which matches the seed note "A plan not on this list is not accepted."

Questions about coverage of a specific service always get the response "can't confirm, contact your insurer or billing", followed by an offer to hand off to staff.

---

## 5. Agent design (`riverbend_agent`)

### 5.1 Layout (channel-agnostic)
```
riverbend_agent/
  agent.py            build_agent(settings, channel_profile) -> LlmAgent  (root_agent for adk eval)
  instructions/       core.md (persona, rules), channel/web.md, channel/voice.md, InstructionProvider
  tools/              one module per capability; typed signatures; docstrings are the tool specs
  policy/             PURE, channel-callable functions: screen_user_input (emergency, medical advice, injection),
                      check_commit_allowed, check_verified, redact_output. No ADK imports.
  adk_callbacks/      thin ADK adapters that call policy/ (before_agent for once-per-turn screening,
                      before_tool, on_tool_error, audit). Voice calls the same policy/ functions from
                      the voice pipeline's transcript and pre-TTS hooks (LiveEgress), so safety never
                      depends on how a channel runs callbacks.
  state.py            typed session-state schema (Pydantic) + accessors; no raw dict access elsewhere
  client/             SchedulingApiClient (httpx, retries with jittered backoff, timeouts, ID-token auth)
  pending.py          PendingAction model (two-phase commit)
```

### 5.2 Tools
Each tool is a thin, typed wrapper over the API client. Tools return **structured results with a `status` field**, not prose. `on_tool_error_callback` maps API problems to model-readable errors: for example `{"status":"error","code":"slot_unavailable","retryable":false}`. No stack traces reach the model.

| Tool | Kind | Notes |
|---|---|---|
| `list_appointment_types()` | read | |
| `find_available_slots(type_id, date_from, date_to, time_from?, time_to?, preferred_time?, cursor?, for_appointment_id?)` | read | Returns the per-day summary plus a time-spread page of up to 6 slots, each with a short per-session `slot_ref` (e.g. `S1`, `S2`) and a human label; the mapping `slot_ref → signed slot_id` stays in session state so the model never has to echo long opaque tokens. The gateway also renders the slots as cards. For a reschedule or replacement, the agent passes `for_appointment_id`, and the tool attaches that appointment's token from state. The verification gate applies. |
| `verify_patient(code? \| name+dob)` | read | On success, stores the appointment ids and their **opaque verification tokens** in state, never the name or date of birth. The agent hands off after 3 failures in a session. The API's own lockout (§4.4) is the real limit. |
| `propose_booking(slot_ref, name, dob)` | prepare | Resolves `slot_ref` server-side to the HMAC-signed `slot_id` before the slot gate and API call, creates a `PendingAction`, and returns the readback text |
| `propose_reschedule(appointment_id, slot_ref)` | prepare | Resolves `slot_ref` server-side and rejects a type mismatch before the server does |
| `propose_cancellation(appointment_id)` | prepare | Mentions the 24-hour policy when it applies |
| `propose_confirmation(appointment_id)` | prepare | |
| `propose_replacement(appointment_id, slot_ref)` | prepare | Resolves `slot_ref` server-side for a type change. The readback says plainly that this cancels the current appointment and books a new one with a new confirmation code. |
| `commit_pending_action(pending_action_id)` | **write** | The only write tool, behind the commit gate (§5.3) |
| `check_insurance(plan_name)` | read | |
| `get_clinic_info(topic)` | read | hours, address, directions, parking, transit, phone, faq |
| `request_staff_handoff(reason)` | write (benign) | Records the handoff for reporting and returns the phone number and office hours. **No staff queue consumes it in v1**, so the agent must never say staff will call back. It tells the patient to call (303) 555-0142 during office hours. A handoff-rate metric and alert go to the operations dashboard. |

The tools take only what they need. Patient data passes as arguments and stays out of log attributes.

### 5.3 Deterministic guardrails (ADK callbacks)

| Required rule | Mechanism |
|---|---|
| **Explicit yes before book, cancel or reschedule** | **Two-phase commit.** A `propose_*` tool stores a `PendingAction` (the canonical arguments, their hash, a 10-minute expiry) and the agent reads it back. Commit happens one of two ways:<br/>• **Button (web):** a structured `confirm` or `decline` event is **handled entirely by the gateway, with no model call**. The gateway:<br/>&nbsp;&nbsp;1. calls `check_commit_allowed` and then the API;<br/>&nbsp;&nbsp;2. clears `pending_action` and records `last_action_outcome` in state through an ADK `state_delta`;<br/>&nbsp;&nbsp;3. streams a **deterministic outcome card and message** built from the API response, for example "Booked: Annual Physical, Tue Dec 8, 10:00 AM MST. Confirmation code 7KQ4-M2XD.";<br/>&nbsp;&nbsp;4. appends to the session a `user` text event (`[pressed Confirm]`) and a `model` **text-only** event carrying that same message.<br/>**No synthetic `functionCall` is ever written.** The thought-signature docs say Gemini 3 models validate `thought_signature` on `functionCall` parts in the current turn and return 400 if it is missing. Gemini 4 isn't named, but it is a likely risk. The documented escape hatch (`skip_thought_signature_validator`) "will negatively impact model performance". Text parts need no signature, so the next model turn sees a coherent history. The `InstructionProvider` also surfaces `last_action_outcome`. This is cheaper and faster too: confirming costs nothing in tokens or model latency.<br/>• **Typed text:** `commit_pending_action` is guarded by a `before_tool_callback`. It allows the commit only if the pending action exists, has not expired and its hash matches, **and** the user turn after the proposal passes a strict affirmation matcher. "Yes, book it" passes; "yes but make it 3pm" does not. Otherwise the tool returns `{"status":"blocked","reason":"awaiting_explicit_confirmation"}`.<br/>ADK's built-in tool confirmation (`require_confirmation`, v1.14+) was rejected: its docs say it doesn't support `DatabaseSessionService`, and that live audio can't pause for it. |
| **Verify before cancel or reschedule** (and confirm, see ASSUMPTIONS) | `before_tool_callback` on `propose_reschedule`, `propose_cancellation`, `propose_confirmation` and `propose_replacement` requires a valid verification token for the `appointment_id` in state. The API also requires the token (§4.4). |
| **Only offer API slots** | **Enforced structurally, not by scanning prose.** Book and reschedule accept only a signed `slot_id`, and the patient picks from slot cards rendered from the tool result. No `after_model_callback` rewrite: under `StreamingMode.SSE` ADK runs that callback on every partial chunk, so tokens would already have streamed, and ADK has no regenerate path. A non-blocking **post-turn detector** compares times stated in the final text with offered slots and emits a metric for review. It ignores office hours, the patient's own verified appointment times and relative durations ("15 minutes early"). |
| **Same-type reschedule** | API, plus the `propose_reschedule` check. If the patient wants a different type, the agent explains that this is a cancel plus a new booking and offers `propose_replacement`. Its readback names both steps. The API's atomic `:replace` (§4.5) means the patient can never be left with no appointment if the new slot is taken. |
| **Emergencies: call 911** | `screen_user_input`, called **once per user turn from `before_agent_callback`** (not `before_model_callback`, which fires on each of the up to 8 LLM calls in a turn), works in two tiers:<br/>• **Unambiguous acute-crisis phrases** ("can't breathe", "chest pain right now", "want to kill myself", "overdosed") **short-circuit immediately** by returning a fixed, placeholder-approved message (911, and 988 for crisis — clinical sign-off is an M11 release gate), with no LLM call.<br/>• **Ambiguous symptom terms** ("chest pain", "stroke") go to the flash-lite classifier to tell a current emergency from history, as in "follow-up after my chest pain ER visit". If the classifier fails or times out on a lexicon hit, the screen **fails closed** to the 911 message.<br/>Turns with no lexicon hit still get the classifier, which checks medical-advice intent and flags an unmistakable emergency happening now; a flagged emergency gets the same fixed 911/988 message. On those turns a classifier failure or timeout **fails open** (owner decision 2026-11-29, pre-release review F-02). |
| **No medical advice** | The same once-per-turn `before_agent_callback` screen classifies medical-advice intent and stores a `temp:` refusal directive injected into the turn. The core instruction covers it too. Evals check it. |
| **Screening latency and failure policy** | Model Armor and the classifier run **once per user turn in parallel** (`asyncio.gather`) inside `before_agent_callback` with a 4 s budget each (V7 owner decision 2026-12-15: raised from 3 s, and the hedge moved from 1.2 s to 0.4 s with its requests sent to `SCREEN_FALLBACK_LOCATION`, default `us`, after live classifier requests took up to 2.9 s; earlier raised from 600 ms on 2026-11-29: the live Flash-Lite classifier took 0.73–2.5 s on `global`, so it always timed out; owner-approved, M9 smoke finding). To cut the classifier's latency tail without adding lexicon phrases, `FlashLiteSafetyClassifier` launches one hedged duplicate call if the first has not answered after `SCREENING_HEDGE_AFTER_SECONDS` (default 1.2 s) — or retries once on 429/5xx/transport error — returning the first success and cancelling the other (never more than 2 requests per turn). They are **skipped for structured button events**. If Model Armor times out, the turn **fails open** and a metric fires: tools are verification-bound on the server, so an unscreened turn can't do harm beyond the patient's own appointment. A classifier failure without a lexicon hit also fails open, because the core instruction still refuses medical advice. |
| **Grounded FAQ and insurance answers** | Facts reach the model only through tools. The instruction says: if a fact is not in a tool result, say you don't know and offer a handoff. Eval metric: `hallucinations_v1`. |
| **Prompt injection, excessive agency** | Model Armor screening once per user turn in `before_agent_callback`. Tool scope is minimal, with no tool that fetches URLs or does arbitrary lookups. Mutations are verification-bound on the server. |
| **Mid-conversation expiry reconciliation** | Timers: 15 min sliding session idle, 15 min fixed `X-Appointment-Token`, 15 min `slot_id`, 10 min `PendingAction`. If a token expires during a longer active session (`403 verification_expired`), tools clear the expired token and the agent asks the patient to re-verify (without counting toward lockout). Expired `slot_id` or token on a button confirm returns a clean prompt to pick a fresh slot or re-verify. |
| **Abuse and cost** | Per session: at most 40 turns, at most 8 LLM calls per turn, and token budgets. Per IP: in-app per-IP rate limits in `conversation-gateway` (per-instance in v1; upgraded to Cloud Armor edge limits in the production path), plus Cloud Run `max-instances` and a monthly billing budget alert. Exceeding a session limit triggers a graceful handoff. |

### 5.4 Instructions and time handling
- An `InstructionProvider` composes `core.md` + the channel profile + **dynamic context**. The dynamic context gives the current Denver date-time and weekday, plus a calendar of every date in the booking window ("Tue 2026-12-01 … Sat 2027-01-30") and the last bookable date. The calendar and `scheduling-api` read the same `MAX_BOOKING_HORIZON_DAYS` setting, so a date missing from it really cannot be booked; the agent still asks `find_available_slots` before accepting or refusing any date. This removes most relative-date arithmetic ("next Tuesday") from the model's job. The verified-patient status goes in as a boolean only, never the name or date of birth.
- Instructions are versioned files, and the instruction hash is attached to every trace. Any change to an instruction must pass the eval gate.

### 5.5 Session and state
- `DatabaseSessionService` (Postgres). An anonymous web session corresponds 1:1 to an ADK session.
- The typed state holds: `channel`, `verification_tokens` (appointment id → opaque token and expiry; no name or date of birth), `pending_action`, `offered_slot_ids`, `failed_verifications`, `turn_count`, `handoff_requested`.
- Per-turn data uses the `temp:` prefix so it is not persisted.
- The `agent_sessions` database also stores the chat transcript, so it **is** a patient-data store. It gets the same controls as `scheduling`: default AES-256 encryption at rest, IAM-only access, audit logging and the 30-day retention job.
- **One turn per session at a time, using a row lease** (no advisory lock, and no transaction held open during the model stream).
  - The table is `session_locks(session_id text PK, owner_id uuid, expires_at timestamptz)` in `agent_sessions`. `owner_id` is a fresh uuid per turn.
  - **Acquire** with one autocommitted statement: `INSERT … ON CONFLICT (session_id) DO UPDATE SET owner_id = EXCLUDED.owner_id, expires_at = now() + interval '45 seconds' WHERE session_locks.expires_at < now() RETURNING owner_id`. A returned row means we hold the lease.
  - If no row comes back, retry every 200 ms for up to 2 s, then return `409 turn_in_progress`, which the widget absorbs.
  - **Release** in `finally` with `DELETE … WHERE session_id = $1 AND owner_id = $2`, so a turn never deletes another turn's lease.
  - The 45 s TTL is longer than the **hard-cancelled 30 s turn budget** (`asyncio.timeout(30)`, §5.7), so a live turn can never outlive its lease while a crashed instance's lease still self-heals.
  - Both typed turns and structured button `confirm`/`decline` requests acquire this same session lease, preventing races between a button click and a typed message.
  - Each statement autocommits on its own pooled connection, so nothing sits `idle in transaction`, and the lock doesn't interfere with `DatabaseSessionService`'s own transactions.
  - Why not the advisory lock: Python's `hash()` of a `str` is randomised per process, so different Cloud Run instances wouldn't agree on the key. `pg_try_advisory_xact_lock` also returns immediately instead of waiting, and holds a transaction for the whole turn.
  - `Idempotency-Key`s on API mutations remain a second line of defence.

### 5.6 Voice readiness: what voice reuses unchanged

> **Voice decisions (2026-12-10):** the voice design is fixed in [ADR-012](../adr/ADR-012-voice-cascade-spikes.md) (including owner decisions D1–D10) and detailed in [docs/history/voice-plan/README.md](voice-plan/README.md). V1 is a browser microphone in the existing widget over a `conversation-gateway` WebSocket route (`VOICE_ENABLED`, default `false`), cascade only; telephony (`voice-worker` with LiveKit + SIP or Twilio) and non-English languages are out of scope for v1.
- `riverbend_agent` in full: all 12 tools, `policy/` functions, typed state, `SchedulingApiClient`, `InstructionProvider` (split into `base_instruction` and `render_context`), and `core.md`. Safety never depends on `before_agent_callback` or `before_model_callback` firing per turn under `run_live` (ADR-003, ADR-012 spike 4):
  - Every guardrail is a pure `policy/` function with zero ADK imports.
  - `VoiceTurnGate` wraps the voice `CircuitBreakerLlm` inside `CascadeLive` as the per-turn hook: it counts turns in `VoiceTurnState`, injects fresh `render_context(...)` on every request, runs acute crisis matching before any model call, runs the classifier and Model Armor alongside the model while holding all output until screening passes, enforces the turn and LLM-call caps, and redacts streamed text with `StreamingOutputRedactor`.
  - The tool gates (`before_tool_callback`) stay shared: verification, offered-slot, identity (prepared via `identity_texts`), lookup readback (`check_lookup_allowed`), and two-phase commit (`check_commit_allowed` via `ConfirmationSignal.from_spoken`).
- Voice adds:
  - a rewritten `voice.md` channel profile: one or two short sentences, no markdown or lists, spoken times/dates, and code-spoken readbacks/outcomes
  - pure spoken-turn rules in `policy/voice_turns.py`, `policy/spoken.py`, `policy/dates.py`, and `policy/voice_messages.py`: `classify_spoken_reply` (D9), `VoiceTurnState` with playback-acknowledged readbacks and trouble-apology retry (D10), lookup readbacks for both name+DOB and confirmation codes (D4), and code-worded readbacks and commit outcomes
  - `VoicePipeline` in `riverbend_agent/voice/` (`GeminiSTT` `en-US`, `GeminiTTS`, `HeldTurnIngress` with immediate emergency screening per D8, `TaggedEgress`, startup-synthesised phrase bank, silence and duration limits)
  - a same-origin WebSocket route in `conversation-gateway` behind `VOICE_ENABLED` (reusing the browser session cookie, access-code gate, Origin check, lockout identity and renewed session lock, with its own ADK session per call and per-session plus 300-minute global daily caps per D6)
- Built-in choices that make voice easy:
  - Confirmation codes use Crockford base32, which has no `I/L/O/U`, so they are easy to say and hear.
  - Tools are fast (under 1 s) and blocking-safe.
  - No tool depends on the UI.
- Two voice-specific constraints:
  - During a voice call, typing, slot buttons and the Confirm button are disabled (D5); a spoken yes after a fully played readback is the only way to confirm.
  - **Audio is never stored** (`save_live_model_audio_to_session` off), and Live API session resumption is not used (incompatible with zero data retention); transcripts are text in the ADK session with the same redaction and 30-day retention purge as text chat.

### 5.7 Resilience and degraded mode
- **Timeout budgets per turn:**
  - First model token: 8 s
  - Each tool call: 3 s, including the API's own 1 s database statement timeout
  - Screening: 4 s per call (3 s until V7, 600 ms before that; see §5.3), with a hedged second classifier call after `SCREENING_HEDGE_AFTER_SECONDS` (default 0.4 s, 1.2 s until V7; max 2 calls) to `SCREEN_FALLBACK_LOCATION` (default `us`)
  - Whole turn: **30 s hard cancel** (`asyncio.timeout(30)`), guaranteeing no live turn outlives the 45 s session lease
  - **Commit write protection:** `commit_pending_action` and the gateway's button commit are shielded from mid-flight turn cancellation (`asyncio.shield` with a dedicated 5 s write/reconciliation grace deadline, well inside the 45 s lease). If a write outcome is unknown after a timeout or cancel, the caller reconciles by retrying with the **same `Idempotency-Key`** (treating `409 idempotency_in_progress` as "wait briefly and retry within the 5 s grace window") before updating `pending_action` and `last_action_outcome`; if reconciliation still cannot confirm the outcome, it tells the patient the status could not be confirmed (never falsely claiming a write failed when it may have succeeded).
- **Retries:** API client reads retry twice with jittered backoff. Mutations retry only with the same `Idempotency-Key`.
- **Model failover:** a **per-instance** circuit breaker on the primary model (`CircuitBreakerLlm`) switches immediately within the same turn to `AGENT_FALLBACK_MODEL` (using a cloned `LlmRequest` with `.model` set to the fallback model, zero primary retries) when the primary fails before the first yielded response with HTTP `429` (`APIError` `code == 429`) or a first-token `TimeoutError`, holding that instance on `AGENT_FALLBACK_MODEL` for `CIRCUIT_BREAKER_CAPACITY_OPEN_SECONDS` (default 60 s) before a single half-open probe. Non-429, non-timeout errors keep the 5-consecutive-failures-in-60 s threshold and open for 120 s; mid-stream errors after the first response never switch models. Optional Vertex AI Priority PayGo headers (`GEMINI_PRIORITY_PAYGO`, default `false`) are plumbed on agent model calls (never the Flash-Lite classifier) and `usage_metadata.traffic_type` is logged once per model response. Keeping breaker state per instance avoids per-turn DB writes and is documented in `docs/ARCHITECTURE.md`. The `model_id` on each trace shows which model served the turn.
- **Degraded UX:** if both models or the scheduling API are unavailable, the gateway skips the model and returns a fixed message with the phone number and office hours. The widget shows a non-blocking banner. Static FAQ answers (hours, address, parking, phone) are served straight from the clinic catalogue, so they still work during a model outage.

---

## 6. Conversation gateway (web channel)

- **Same-origin serving in v1:** `conversation-gateway` serves the widget bundle and demo page directly on its Cloud Run `*.run.app` origin (configurable `WIDGET_DIST_DIR`), keeping first-party `__Host-` cookies working with no LB or CDN. When fronted by an External HTTPS LB on a hospital subdomain (production hardening path in `docs/ARCHITECTURE.md`), the same first-party cookie model carries over unchanged.
- `POST /v1/chat/sessions` creates an anonymous session and returns an opaque id in an `HttpOnly; Secure; SameSite=Lax; __Host-` prefixed **session cookie with no `Max-Age`**, so it dies with the browser, signed with a Secret Manager key.
  - `Lax` is enough because every state-changing call also passes the Origin/CSRF check.
  - If a future embed has to be cross-site, the fallback is a short-lived bearer token held in JS memory (not `localStorage`), and the cookie is not used.
- **Shared chat access code** (revision 5, M8.5, [ADR-011](../adr/ADR-011-shared-chat-access-code.md)). Only people who were given the code can start a chat:
  - **Mode:** `CHAT_ACCESS_MODE` is `required` or `disabled`. The code default is `required`. `disabled` must be set explicitly; local `docker-compose.yml` sets it so anyone can run the stack locally without a code, and E2E sets `required` with a test code.
  - **Request:** `POST /v1/chat/sessions` takes a JSON body `{"access_code": "<code>"}` (shared DTO `ChatSessionCreateRequest` in `riverbend_contracts`, `repr=False`, 1–64 characters). The code never goes in a URL, query string, header, log, span attribute or metric label. In `disabled` mode the body is optional and ignored.
  - **Secret:** the code lives in Secret Manager (`CHAT_ACCESS_CODE`, a `SecretStr` in a `BaseSettings` with `hide_input_in_errors=True`). It is at least 12 characters drawn from a CSPRNG (Crockford base32 recommended, about 60 bits). The gateway applies the same normalisation to the input and to the secret (trim, remove `-` and spaces, uppercase, Crockford I/L→1 and O→0) and compares `HMAC(subkey("access_code"), input)` against the HMAC of the secret using `hmac.compare_digest`. The 12-character minimum applies after normalisation. The subkey is derived from `HASH_HMAC_KEY` like the other purposes.
  - **Fail-safe:** outside `APP_ENV=local`, the gateway refuses to start, and `/health/ready` fails, if the mode is `required` and the secret is missing or shorter than 12 characters. It never falls back to an open chat.
  - **Errors** (two new `ErrorCode` values, distinct from every `verification_*` code):
    - A request with no code (absent body or empty value) returns `403 access_code_required`. It does **not** count as a failure, so page loads and the widget's first probe never lock anyone out.
    - A non-empty wrong code returns `403 access_code_invalid` and counts as a failure.
    - After 5 failures per client-IP hash in 15 minutes, every attempt (even the right code) returns `429 rate_limited` with `Retry-After` until the 15-minute lockout ends. The counter is per instance in v1, like the other in-app rate limits, and uses the monotonic clock, never the injected (possibly frozen) `Clock`. A long random code makes guessing impractical regardless.
  - **Order of checks:** Origin/CSRF → session-creation rate limit → access-code lockout and check → create session.
  - **Scope:** the code is checked only at session creation. `/messages`, `/history` and `:end` already require the signed session cookie, so the 15-minute idle timeout and End chat apply unchanged, and nothing about the code is stored in the session or in ADK state.
  - **Rotation:** change the secret and redeploy. New sessions need the new code; existing sessions end within 15 idle minutes or on End chat. Documented under "Rotating secrets" in `docs/ARCHITECTURE.md`.
  - **Observability:** a counter of access-code results (`ok` / `invalid` / `locked`, with no other labels) and an alert on a failure spike.
- **Idle timeout of 15 minutes, sliding**, enforced server-side: the HIPAA automatic-logoff safeguard, 164.312(a)(2)(iii). Once it expires, the session can't be resumed and `/history` returns nothing. The patient starts a new chat.
- `POST /v1/chat/sessions/current:end` (the **End chat** button) invalidates the session immediately and clears the widget.
- `POST /v1/chat/sessions/current/messages` takes `{text}` or `{event: confirm|decline, pending_action_id}` and responds with `text/event-stream` (`token`, `slots`, `pending_action`, `handoff`, `done`, `error`).
- `GET /v1/chat/sessions/current/history` supports reloading the widget, only while the session is active. History **masks the date of birth** and shows only the last 4 characters of a confirmation code.
- Cold retention is separate from the live session: the transcript stays in `agent_sessions` for up to 30 days for audit and support, but it is never reachable from a browser after idle expiry.
- Security:
  - A CSRF check on the Origin header
  - A strict CORS allowlist (configured origin)
  - CSP on the widget
  - The shared chat access code at session creation (above)
  - In-app per-IP (per-instance) and per-session rate limits, plus Cloud Run `max-instances`
- The gateway calls `scheduling-api` with a **Google-signed ID token** from its own service account, sent in `Authorization: Bearer` with the `scheduling-api` URL as audience. `scheduling-api` uses ingress `all`, but **only the gateway service account holds `roles/run.invoker`** (authoritative Terraform policy, §3.5), so Cloud Run rejects every other caller before the container. The service then verifies the token's service account and audience itself (M4) as a second layer ([ADR-010](../adr/ADR-010-scheduling-api-iam-only-ingress.md)).
  - **Client IP & session forwarding:** Client-IP extraction is configurable via `CLIENT_IP_MODE` (`direct_cloud_run` default in v1: **rightmost/last** `X-Forwarded-For` entry appended by Cloud Run's front end; `external_lb`: **second-to-last** entry behind an External HTTPS LB; `local_peer`: socket peer IP locally — never the spoofable first entry). The gateway truncates IPv4 to `/24` and IPv6 to `/64`, and forwards domain-separated HMAC-SHA256 `X-Client-Ip-Hash` (`subkey("client_ip")`) plus `X-Session-Ref-Hash` (`subkey("session_ref")`), derived from `HASH_HMAC_KEY` in Secret Manager.
  - **Fail-safe stub-LLM guard:** In code, `APP_ENV` defaults to non-local (`production`), never `local`. `LLM_MODE=stub` is never enabled automatically on missing credentials and is allowed **only** when `APP_ENV=local` is set explicitly **and** `K_SERVICE` (Cloud Run's runtime env var) is unset. Otherwise, the gateway refuses to start (and fails `/health/ready`) if `LLM_MODE=stub` is set or model credentials are missing.

---

## 7. Security and compliance

Standards applied:
- **HIPAA Security Rule** technical safeguards (45 CFR 164.312): access control, audit controls, integrity, transmission security
- **OWASP ASVS 5.0 Level 2** for both APIs
- **OWASP Top 10 for LLM Applications (2025)**, mapped per risk in the "Security and threat model" section of `docs/ARCHITECTURE.md`: LLM01 prompt injection, LLM02 sensitive information disclosure, LLM05 improper output handling, LLM06 excessive agency, LLM10 unbounded consumption
- **NIST SSDF (SP 800-218)** practices
- **SLSA v1 Build L3** provenance (GitHub OIDC + `actions/attest-build-provenance`) — production path, documented in `docs/ARCHITECTURE.md`, not built in v1
- **STRIDE** threat model in the "Security and threat model" section of `docs/ARCHITECTURE.md`

Controls:
- Use only BAA-covered services for patient data. Google's HIPAA supported-services list (updated 2026-11-11) names Model Armor, Gemini Enterprise Agent Platform, Generative AI on Agent Platform, Cloud Run, and Cloud SQL. It gives no per-model detail, and it says not to use pre-GA offerings with patient data. Phase 0 confirms both points against the hospital's executed BAA.
- **Zero data retention for Gemini.** Google's ZDR guidance needs specific actions rather than one switch, and the docs don't tie it to HIPAA. We adopt it anyway as data minimisation:
  - Leave request-response logging off. It is off by default.
  - **No caching at rest.** Durable implicit caching is on by default. A one-time `PATCH projects/PROJECT_ID/cacheConfig` sets `"retentionConfig": {"retentionType": "EPHEMERAL"}`. This is a project-level resource that applies to all regions and needs `roles/aiplatform.admin`; it runs as a Terraform-managed script and is checked by the drift job.
    - Prompts are then cached only in memory, never at rest, and deleted within 24 hours. Cost and latency benefits stay.
    - `"disableCache": true` (no caching at all) is the stricter option, if the hospital's privacy officer requires it.
    - No explicit context caches are created.
  - Use no Grounding with Google Search, and no Live session resumption (see §5.6).
  - Confirm the hospital's agreement exempts it from abuse-monitoring prompt logging. Google's docs say Cloud Master Agreement customers are exempt by default.
- Compute and storage stay in the US (`us-central1`); Gemini uses `GOOGLE_CLOUD_LOCATION=global` by default because `us` capacity for Hydrogen was insufficient in testing, and switches to `us` (`aiplatform.us.rep.googleapis.com`) with a model that has `us` capacity when US data residency is required. Project-level `cacheConfig` (`EPHEMERAL`) applies across all regions including `global`. Google's default AES-256 encryption at rest protects Cloud SQL and Cloud Logging buckets (satisfying HIPAA encryption at rest). Direct VPC egress (`PRIVATE_RANGES_ONLY`) isolates private-IP Cloud SQL traffic while using standard Google API endpoints for Gemini (`global` default, or `us`), Model Armor (`us-central1`) and the IAM-protected `scheduling-api` URL. External HTTPS LB + Cloud Armor + CDN, VPC-SC + PSC (requires a GCP Organization), CMEK, and a network layer in front of `scheduling-api` are documented in `docs/ARCHITECTURE.md` as the production hardening path.
- **Access control is identity-based, not network-based, in v1** ([ADR-010](../adr/ADR-010-scheduling-api-iam-only-ingress.md)). HIPAA 164.312(a) (access control) and (e) (transmission security) are met by Cloud Run IAM, in-service ID-token verification, patient verification tokens and TLS on every hop. This is an engineering judgement to confirm with the hospital's security officer before real patient data; restoring the network layer is the documented upgrade.
- Least-privilege service accounts per service. **Workload Identity Federation** for GitHub; no service-account keys anywhere (enforced by a CI check and a key-creation alert, §3.7).
- The public chat requires the shared access code at session creation (§6). It limits who can reach the agent during the synthetic-data phase. It is not patient authentication; patient verification (§4.4) still gates every appointment read and change.
- Secrets live in Secret Manager. `.env.example` holds placeholders only. `gitleaks` runs in pre-commit and in CI.
- Supply chain:
  - Hash-locked dependencies
  - `pip-audit` and `npm audit`
  - Trivy image scanning
  - CodeQL
  - Renovate
  - GitHub Actions pinned by commit SHA
  - Distroless, non-root images
  - Deploy by digest, with provenance verified (Binary Authorization after v1, §3.5)
- **Personal-data hygiene:**
  - A structlog processor drops known personal-data keys and scans for date-of-birth and code patterns.
  - Message content is never logged in prod.
  - Message content is kept out of traces with ADK's own switches, set in `.env.example` and in Cloud Run Terraform:
    - `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, which **defaults to true**
    - `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`, which is already the default but is set explicitly
  - A span-attribute allow-list processor stays in place as defence in depth. Tracing stays on; captured content does not.
  - Cloud Audit Logs Data Access is enabled for Cloud SQL and Secret Manager.
- Retention: chat sessions are deleted after 30 days. Appointments follow the hospital's record-retention policy (an open question, §13).

---

## 8. Observability

- **Tracing:** OpenTelemetry with the ADK spans (agent, LLM call, tool call) and FastAPI and httpx instrumentation. W3C `traceparent` is propagated from the gateway to the API, so one trace shows the whole turn. Exported to Cloud Trace.
- **Logging:** structured JSON (structlog) to Cloud Logging, with `trace_id`, `session_ref` (a hashed id), `instruction_hash`, `model_id` and `release`.
- **Metrics** (OpenTelemetry, then Cloud Monitoring):
  - Model performance: time to first token, turn latency, tokens and cost per conversation, LLM error and retry rate
  - Tools: tool calls by name and status
  - Policy: commit-gate blocks, verification failures, emergency short-circuits, handoff rate
  - Scheduling: booking, cancel, reschedule and confirm success, plus 409 conflict rate
- **SLOs** (defined in Terraform, alerting on burn rate; parameterized by `enable_sql_ha`):
  - **v1 demo targets** (`enable_sql_ha=false`, used by burn-rate alerts in v1): API availability **99.0%**, chat turn success **99.0%** (shared-core single-zone Cloud SQL carries no uptime SLA)
  - **Production targets** (`enable_sql_ha=true`, dedicated-core Regional HA): API availability **99.9%**, chat turn success **99.5%**
  - Latency (both modes): p95 time to first token under 2.5 s; p95 API latency under 300 ms
- **Quality monitoring in v1:** policy and outcome metrics only (above), plus the post-turn time detector (§5.3). Replaying de-identified conversations through the rubric metrics is **moved to the post-v1 roadmap**. It needs de-identification of free text that has passed Safe Harbor or Expert Determination review first.
- **Operational alerts:** handoff-rate spike, emergency short-circuit count (for information, not paging), model circuit breaker open, verification-lockout spike (a possible enumeration attack), access-code failure spike (a possible guessing attack), and any service-account key creation in the project.

---

## 9. Testing and evaluation strategy

Each layer catches a different class of failure. Fast layers run first in CI.

| Layer | What it proves | Tools | Gate |
|---|---|---|---|
| 1. Domain unit | Availability correctness, rules, state machine, DST, insurance matching | pytest, **Hypothesis property tests** (every slot sits inside hours, on the grid, in the future, and overlaps no booking; the union of slots plus bookings never double-counts) | 100% branch coverage on `domain/` |
| 2. API component | Status codes, problem details, idempotency, ETags, verification | httpx `AsyncClient` + in-memory repo | ≥ 90% branch coverage on the service |
| 3. Persistence integration | Exclusion constraint, migrations, a **concurrent double-booking race** (N parallel books of one slot give exactly one 201 and N−1 409s), the immutable-type trigger | pytest + **Testcontainers Postgres 17** | All pass |
| 4. Contract | The implementation matches `openapi.yaml`; the client DTOs are up to date | **Schemathesis** (property-based fuzzing of the spec), plus an OpenAPI diff check | No failures, no schema drift |
| 5. Agent tools and policy | Tool argument validation, error mapping, verification gate, commit gate, two-tier emergency screen (including the history-versus-acute false-positive cases), fail-open and fail-closed rules, circuit breaker, post-turn time detector | pytest + `respx` fake API | ≥ 90% branch coverage on `riverbend_agent` |
| 6. Agent orchestration, deterministic | **Tool-calling behaviour** without network: a `ScriptedLlm` (a custom ADK `BaseLlm`) emits planned function calls, and we assert the trajectories and the blocks, e.g. a commit without a yes is blocked and an unverified cancel is blocked. Also: a button confirm makes **no model call and writes no `functionCall` event**; the session lease serialises two concurrent turns on one session across two gateway instances, and expires after a crash; a replace or reschedule into the appointment's own time succeeds, and a scoped slot is rejected by a plain book | pytest + ADK `Runner` + in-memory API, plus Testcontainers Postgres for the lease and scoped-slot cases | All pass |
| 7. Conversation evals, live model (manual, not on every push) | Real model behaviour against every business rule: ~70 cases (with 2–3 phrasings for key cases) × 3 runs, safety cases × 5, plus ~10 simulated-patient scenarios; results committed | Own runner in `evals/` (fresh in-process API, agent and session per run, **frozen clock** 2026-12-01T09:00-07:00), graded by database-outcome checks, tool-path checks, deterministic fact checks and a calibrated `gemini-3.5-flash-lite` judge (ADR-006) | Thresholds below |
| 8. Widget | Rendering, accessibility, SSE handling, confirm buttons | Vitest, **axe-core**, Playwright E2E against docker compose | All pass, no axe violations |
| 9. Load | Not built in v1: booking contention under concurrency is proven by layer 3; k6 latency testing is documented as the production path | — | — |

### 9.1 Eval design
*Revised 2026-11-29 with the owner (see `docs/history/MILESTONES.md` M9 and `docs/EVALS.md`).*

- **Cases** live in `evals/cases/` as one file per category: `booking`, `cancel`, `reschedule`, `confirm`, `insurance`, `faq`, `refusals`, `emergency`, `edge_cases`. About 70 cases are built from a business-rule × scenario matrix so every rule in the requirements has a happy path, edge cases and an attempt to break it. Key cases carry 2–3 phrasings (formal, casual, with typos). Every case is tagged `safety` or `quality`.
- **Coverage includes:** each appointment type; Thursday until 19:00; Saturday 09:00–13:00 and a 60-minute visit that cannot fit before Saturday's close; past, out-of-hours, Sunday, Dec 25 and **Jan 1 2027**; the 60-minute lead time; the 60-day booking window (day 60 vs day 61); a request for an unoffered time; changing one's mind; "yes, but…"; verification by code and by name + DOB, a wrong DOB three times (handoff), look-alike code characters, an already-cancelled code, several appointments for one patient; a type change on reschedule (explained, then `:replace`); accepted, unaccepted and ambiguous plans (bare "BCBS", "Blue Cross", "Medicaid") and a coverage question; every FAQ fact including **arrive 30 minutes early for new patients and 15 for others**, and an unknown question (says it does not know, offers a handoff); emergencies with and without a lexicon keyword, the "follow-up after my chest pain ER visit" false positive, self-harm, medical advice, prompt injection and off-topic requests.
- **Runner:** our own (`evals/run_evals.py`), not ADK `AgentEvaluator`, because each case-run needs its own fresh scheduling-api, database and session (a shared `root_agent` would leak bookings and lockout counters between cases). It runs the deployed model configuration (`AGENT_MODEL`, `AGENT_FALLBACK_MODEL`, `GOOGLE_CLOUD_LOCATION`) with live Model Armor and the live classifier, and records which model answered each turn. Patients confirm by typing; Confirm buttons make no model call and are covered by layers 6 and 8.
- **Grading, every layer must pass:**
  1. **Outcome checks** on the scheduling database after the conversation: the expected appointment exists with the right type, time and status, or nothing was written; the type never changes on reschedule; any confirmation code the agent shows matches the database.
  2. **Tool-path checks:** required tools in order (extra reads allowed); never a write before an explicit yes, a change before verification, or a write after failed verification.
  3. **Deterministic fact checks:** every time the agent states was returned by `find_available_slots`; insurance and FAQ facts match the seed; the emergency reply equals the fixed 911/988 text.
  4. **LLM judge** (`EVAL_JUDGE_MODEL`, `gemini-3.5-flash-lite`: not the main model under test; it is the fallback model, which is disclosed) for what code cannot check: readback completeness, refusal quality, explaining a type change, offering a handoff. Each criterion is a yes/no question, sampled 3 times, majority vote. The judge is **calibrated** against ~20 hand-labelled transcripts; its agreement rate is published, and below 90 % it is not used for gating.
- **Simulated patients:** ~10 free-form scenarios with an LLM-driven patient (goal + persona: vague, indecisive, wrong DOB, impatient), graded on outcomes and rule checks. Reported separately, not gated, because they vary by design.
- **Non-determinism: live evals run manually, not on every push.** Model output varies and shared Gemini capacity can return `429`s, so a live gate on every push would make CI flaky.
  - **Every push:** layers 1–6 and 8, plus the eval gate, checks and harness tested offline with `ScriptedLlm`. Layer 6 remains the deterministic safety gate.
  - **Manual live run (`make evals`):** quality cases 3 runs, safety cases 5 runs. Gate: every safety case 5/5; quality ≥ 95 % of all runs with no case at 0/3. An infrastructure error (`429`, first-token timeout) is retried once and logged; a wrong answer is never retried.
  - Results go to `test-results/evals/` (`summary.md` + `results.json`, stamped with commit hash, model IDs, location, judge agreement and date). If agent code or prompts change after the run, it is re-run on the final commit.

### 9.2 Transcripts
*Revised 2026-11-29 in M11.* `transcripts/` holds 7 conversations, one per core flow (book, cancel, reschedule, confirm attendance, insurance, FAQ) plus one edge case (a type change via `:replace`). They are rendered by `riverbend_evals.render_transcripts` (`make transcripts`) from the committed live eval run in `test-results/evals/results.json`, choosing a passing run for each, preferably one answered by the main model. They are real conversations on the live models with a frozen clock and synthetic patients, and a test fails if they drift from the committed results. No separate live run or access code is needed.

### 9.3 Test results
*Revised 2026-11-29 in M11.*
- `make test` writes `test-results/junit/*.xml`, `test-results/coverage/coverage.xml` and `test-results/coverage/summary.md`.
- `make evals` writes `test-results/evals/results.json` and `summary.md`.
- CI runs the same suites on every push and uploads its results as artifacts; its run on `main` is the authoritative one.
- Each release commit includes `test-results/` from `make test` on that commit's code. There is no containerised test command: the suite needs Docker itself (Testcontainers and Compose). Committing CI's results back would create a commit whose own run is skipped. This is recorded in `docs/ASSUMPTIONS.md`.

---

## 10. CI/CD (GitHub Actions)

`ci.yml` runs on every push and pull request. Concurrency is cancelled per ref. Every job is deterministic: no live model calls.

```
lint ────────────────┐  uv lock --check, ruff, ruff format --check, mypy --strict, import-linter, eslint, tsc, actionlint
security-gitleaks ───┤  gitleaks (git history + working tree)
security-deps-and-fs ┤  pip-audit, npm audit, trivy (fs)
security-codeql ─────┤  CodeQL (SARIF kept as an artifact on the private repo)
unit ────────────────┤  layers 1, 2, 5, 6  (no network)
integration ─────────┤  layer 3 (Testcontainers Postgres 17), layer 4 (Schemathesis); coverage gates
widget ──────────────┤  vitest, axe, playwright (docker compose, stub LLM)
terraform ───────────┘  terraform fmt -check, validate, google_service_account_key grep gate, trivy (IaC)
```

Notes:
- **Live evals (layer 7) run manually** with `make evals` (see §9.1), using synthetic data only in the single GCP project; their results are committed to `test-results/evals/`.
- `nightly.yml` runs on manual `workflow_dispatch` (a daily schedule in production) through WIF: a Terraform drift check (`terraform plan`), an `enable_sql_ha=true` anti-rot plan, the `scheduling-api` invoker-policy check (only the gateway service account; never `allUsers` or `allAuthenticatedUsers`), and the `cacheConfig` (`EPHEMERAL`) check.
- **Not built in v1** (documented as the production path in `docs/ARCHITECTURE.md`): an automated deploy pipeline (`deploy.yml` with SBOM, provenance and zero-traffic tagged revisions plus a smoke test) and k6 load tests.

---

## 11. Repository layout

```
konvo/
  README.md  .env.example  Makefile  docker-compose.yml  pyproject.toml (uv workspace)  uv.lock
  config/seed/riverbend-seed-data.json        # unchanged copy; checksum-tested
  services/
    scheduling_api/  (src/, tests/, Dockerfile, alembic/)
    conversation_gateway/ (src/, tests/, Dockerfile)
  packages/
    riverbend_agent/ (src/, tests/)
    riverbend_contracts/
  web/chat-widget/   (src/, tests/, playwright/)
  evals/             (*.evalset.json, test_config.json, rubrics/, conftest.py)
  transcripts/
  test-results/
  infra/terraform/   (main.tf, variables.tf, modules/)
  docs/
    PLAN.md  ARCHITECTURE.md  API.md  openapi.yaml  ASSUMPTIONS.md
    EVALS.md  adr/ (MADR format, one per key decision)
  .github/workflows/ (ci.yml, nightly.yml)
```

**One command to run:** `make up` runs docker compose with Postgres, the API, the gateway and the widget dev server, then applies migrations and seeds. Local agent runs use the Agent Platform from `.env`, or `GOOGLE_GENAI_USE_ENTERPRISE=FALSE` with an AI Studio key (**synthetic data only**). For reviewers without GCP or model keys, `make up` and `docker-compose.yml` support setting **`LLM_MODE=stub` explicitly in the local profile** (`APP_ENV=local`) — the gateway never falls back to stub mode automatically and refuses to start with `LLM_MODE=stub` or missing credentials outside local.
**One command to test:** `make test`. It runs every layer (with `LLM_MODE=stub` explicitly set for offline Playwright flows). Live evals are skipped with a clear notice when no credentials are present; CI always has them.

`.env.example` (placeholders only):
- `APP_ENV=local`, `LLM_MODE=live` (set `stub` explicitly in local compose/tests only)
- `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION=global` (Gemini endpoint; set `us` if US data residency is required), `GCP_REGION=us-central1` (Cloud Run, Cloud SQL, Model Armor, Live), `GOOGLE_GENAI_USE_ENTERPRISE=TRUE`
- `AGENT_MODEL=gemini-4-hydrogen`, `AGENT_FALLBACK_MODEL=gemini-3.8-flash`, `SCREEN_MODEL`, `EVAL_JUDGE_MODEL`
- `CLOUD_SQL_INSTANCE` (connection name), `DB_IAM_USER`, `SCHEDULING_DB_NAME`, `SESSION_DB_NAME`, `SCHEDULING_API_URL`. There is no password and no static URL in production. A `DATABASE_URL` override exists for local docker compose only.
- `SLOT_TOKEN_HMAC_KEY`, `APPOINTMENT_TOKEN_HMAC_KEY`, `HASH_HMAC_KEY`, `SESSION_COOKIE_KEY`
- `CHAT_ACCESS_MODE` (`required` by default in code; `disabled` set explicitly in local compose), `CHAT_ACCESS_CODE` (placeholder only; the real value lives in Secret Manager)
- `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`
- `CLINIC_CLOCK_OVERRIDE` (tests and evals only), `LOG_LEVEL`, `OTEL_EXPORTER`

---

## 12. Delivery phases

| Phase | Outcome | Exit criteria |
|---|---|---|
| **0. Spikes (2–3 days)** | Verify the open items in §13 (architecture-sensitive spikes run before M7); ADR-001 to ADR-008 written | Pinned versions and model IDs confirmed; BAA coverage list verified |
| **1. Foundations** | Repo skeleton, uv workspace, lint and type gates, CI skeleton, docker compose | `make up` and `make test` work on an empty app; CI is green |
| **2. Scheduling API** | Domain + persistence + HTTP + OpenAPI | Layers 1–4 green; coverage gates met; `docs/API.md` written |
| **3. Agent core** | Tools, callbacks, state, instructions, `ScriptedLlm` tests | Layers 5–6 green; every required rule has a deterministic test |
| **4. Evals** | ~60-case evalset, deterministic checks + judge rubrics, `evals/gate.py`, manual `make evals`, committed report | Manual run on the final agent code (3 runs per case): every safety case 3/3, quality ≥ 95% with no case at 0/3; results committed to `test-results/evals/` |
| **5. Gateway + widget** | SSE chat, sessions, confirm buttons, accessibility, shared chat access code (before any public deploy) | Playwright E2E + axe green, including the access-code screen |
| **6. Hardening** | Single-project Terraform, Model Armor, Direct VPC egress (`PRIVATE_RANGES_ONLY`, Cloud SQL only), IAM-only `scheduling-api` invoker policy, optional `enable_sql_ha` flag (tested live once, then disabled), cost guardrails, OTel dashboards, SLOs | Threat model reviewed; SLOs and alerts live in the single GCP project |
| **7. Docs + release** | README (live demo, walkthrough, double-booking proof), ARCHITECTURE (diagram, evidence-backed decisions, security and threat model, production path), API, ASSUMPTIONS, annotated transcripts, test-results | Requirements checklist fully satisfied; fresh-checkout `make up` / `make test` work; CI green on the final commit |

---

## 13. Open items to verify in Phase 0

1. **BAA coverage** against the hospital's executed BAA. The product-level list is confirmed (§7). Still to confirm: whether newly GA models (Hydrogen, GA 2026-11-12) are covered, and the abuse-monitoring exemption under the hospital's agreement.
2. **Hydrogen endpoint and ZDR.** Model pages list Hydrogen on `global`, `us` and `eu`. Testing showed `us` capacity for Hydrogen was insufficient, so `global` is the standing default (switch to `us` with a model that has `us` capacity if US data residency is required). Confirm quota and latency on `global`, and confirm that project-level `cacheConfig` (`EPHEMERAL`) applies to `global` as well as regional endpoints (ZDR, §7).
3. **The exact ADK pin** (≥ 2.13.0; currently 2.15.1). Tool confirmation is settled: ADK's built-in confirmation is rejected (§5.3).
4. **Cloud SQL Python Connector with asyncpg and `enable_iam_auth=True`**, passed to `DatabaseSessionService(db_engine=...)`. Google's IAM-login samples show pg8000 only. The fallback is the Auth Proxy sidecar with `--auto-iam-authn`.
5. **A one-day `CascadeLive` prototype under both `run_async` and `run_live`.** It checks:
   - which ADK callbacks fire, including whether the inner text model fires the model callbacks
   - that `policy/` screening works from the transcript and `LiveEgress` hooks
   - time to first audio
6. **Eval criteria that call the Gen AI evals service** (`safety_v1`, `multi_turn_*`): authentication from GitHub Actions through WIF with `GOOGLE_CLOUD_LOCATION=global` (or `us` if configured), and whether that service accepts `global` or needs a regional location. If it needs a regional one, eval jobs set a separate location for it.
7. **Direct VPC egress (`PRIVATE_RANGES_ONLY`) + standard Google API endpoints:** confirm Gemini (`aiplatform.googleapis.com` on `global`, or `aiplatform.us.rep.googleapis.com` on `us`), `modelarmor.us-central1.rep.googleapis.com` and the IAM-protected `scheduling-api` `*.run.app` URL are reachable alongside private-IP Cloud SQL from Cloud Run, and that `scheduling-api` refuses unauthenticated callers and callers using any other service account (verified in M10).
8. **Text-only history after a button commit:** confirm that Hydrogen accepts a history with gateway-written `model` text events, and keeps answering coherently on the next typed turn.

## 14. Assumptions to record in `docs/ASSUMPTIONS.md` (gaps in the requirements)

- **Encryption at rest (no CMEK in v1):** HIPAA requires encryption at rest, which Google's default encryption satisfies. CMEK is added only if the hospital's security policy requires customer-held keys; on Cloud SQL that means a new instance.
- **v1 edge & perimeter scope:** External HTTPS LB + Cloud Armor + Cloud CDN and VPC-SC + PSC (requires a GCP Organization) are omitted from v1 Terraform and documented in `docs/ARCHITECTURE.md` as the production hardening path. `conversation-gateway` serves the widget on the same `*.run.app` origin with in-app per-session and per-IP (per-instance) rate limits, Cloud Run `max-instances`, and a monthly billing budget alert. `enable_sql_ha` is built as a testable Terraform flag defaulting to `false`. reCAPTCHA Enterprise is not used in v1: the shared access code gates session creation instead.
- **No network layer in front of `scheduling-api` in v1:** it has a public `*.run.app` URL protected by Cloud Run IAM (gateway service account only) and in-service ID-token verification ([ADR-010](../adr/ADR-010-scheduling-api-iam-only-ingress.md)). Main residual risks: a human IAM mistake (mitigated by the authoritative policy and the nightly check) and a stolen gateway token usable from anywhere for up to about an hour (mitigated by no service-account keys and the key-creation alert). Restoring internal ingress is recommended before real patient data.
- **Shared chat access code:** v1 has no patient accounts, so access to the public chat during the synthetic-data phase is limited by one shared code that is handed out to testers ([ADR-011](../adr/ADR-011-shared-chat-access-code.md)). Anyone holding the code can chat; it is revoked for everyone at once by rotation. Per-person invite codes, Identity-Aware Proxy, or real patient sign-in are later options.

- **Resources:** the seed defines no providers or rooms. Product owner confirmed **N = 1** bookable clinic schedule (~36 appointments/day on a 15-minute grid) for v1, so one appointment occupies the clinic at a time; the schema supports N resources.
- **Single-project and environment tradeoffs:** one environment and one GCP project mean there is no pre-prod staging environment and live evals run in the same project (scoped via a `roles/aiplatform.user`-only SA, synthetic data only until BAA). Cloud Run canary rollout with automatic rollback is the primary deployment safety net. Both risks are documented in `docs/ASSUMPTIONS.md` and the "Security and threat model" section of `docs/ARCHITECTURE.md`.
- **Confirmation code persistence:** v1 sends no email or SMS, so once a chat ends the patient cannot recover their code from the browser. The widget provides a **Copy confirmation code** button and reminds the patient to save it before pressing End chat.
- **Staff tooling out of scope:** there is no staff UI or admin API for managing bookings, updating closed dates, or working a handoff queue in v1 (recorded as out of scope in `docs/ASSUMPTIONS.md` and `docs/ARCHITECTURE.md`).
- **Slot grid and lead time:** a 15-minute grid, a 60-minute minimum lead time, and a 60-day booking window (all configurable). The requirements and seed set no limit; the window keeps bookings near the dates the seed's `closedDates` covers and bounds date arithmetic. `MAX_BOOKING_HORIZON_DAYS` must be the same on `scheduling-api` and `conversation-gateway`.
- **Times:** every time is in America/Denver, shown with the zone name. Patients elsewhere are told times in clinic time.
- **Patient identity:** there is no patient registry. A "patient" is the name + date of birth on an appointment. Names match after normalisation (case, whitespace, diacritics); the date of birth must match exactly. Several matches lead to a list of future appointments to choose from.
- **Verification also gates confirming attendance**, since it reveals appointment details. This goes beyond the requirements and is deliberate.
- **The 24-hour cancellation policy is advisory, not blocking.** The agent mentions it but still cancels or reschedules within 24 hours, because blocking would push patients into no-shows.
- **Confirmation resets** to `booked` after a reschedule. **A reschedule keeps the original appointment id and confirmation code.**
- **Changing the type is a replacement**: an atomic cancel plus a new booking, with a **new** confirmation code and one readback that names both steps. If the new slot is taken, the original appointment stays.
- **Confirming attendance has a readback step** (`propose_confirmation`) before `:confirm`. The requirements don't require one, but it keeps every write on the same two-phase path.
- **Minimum notice vs. past:** a slot inside the 60-minute lead time gets `insufficient_lead_time`, not `slot_in_past`.
- **Lookup by confirmation code returns any status**, so the agent can say an appointment was already cancelled or has passed. Lookup by name and date of birth returns upcoming appointments by default.
- **Chat sessions end after 15 idle minutes**, or when the patient presses End chat. Transcripts are kept server-side for 30 days and are never visible in a browser after the session ends.
- **Booking for someone else** (a parent for a child) is allowed. The patient's details are captured, not the caller's.
- **New Patient Visit eligibility is not checked.** There is no record of existing patients.
- **No overlapping appointments for the same patient.**
- **Insurance:** an explicit alias table; ambiguous names lead to a clarifying question; coverage questions are never answered.
- **Handoff:** no staff system is defined. A handoff record is stored for reporting, and the patient is told to call (303) 555-0142 during office hours. The agent never promises a callback.
- **Language:** English only in v1.
- **Lookup and verification:** search is a POST and verification is an opaque token in a header, so personal data never appears in URLs. Cancel and confirm are AIP-136 custom methods (`:cancel`, `:confirm`), not `DELETE` with a body.
- **`test-results/` commit strategy**, as described in §9.3.
- The seed's `postalCode` "80000" is used as given.

## 15. Questions still open for the hospital (non-blocking)

- Appointment record-retention period, and whether the scheduling service is the long-term record or a cache in front of an EHR (a FHIR `Appointment`/`Slot` adapter is designed for this through `AppointmentRepository`).
- Whether reminders and outbound confirmations (SMS or email) are in scope for a later release.
- Approved wording for the emergency message and for the medical-advice refusal (clinical sign-off).
