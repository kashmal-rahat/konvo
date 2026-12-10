# Riverbend Scheduling Assistant — Part 1 Milestones

Each milestone is sized for **one fresh implementation session**. Milestones follow `docs/PLAN.md` (Revision 5) and the standing single-environment / single-GCP-project rule:

> **Single environment, single GCP project.** All Terraform, CI/CD, config, and deployment target one GCP project and one environment. Do not create `dev`/`staging`/`prod` folders, environment-specific resource suffixes, or a separate eval GCP project. Parameterize project-specific values (`project_id`, `gcp_region`, `genai_location`, domain) via config and Terraform variables rather than hard-coding them.

## Dependency Map

```text
M1 (Repo, Seed, Contracts, CI)
 └── M2 (Scheduling Domain + Property Tests)
      └── M3 (Persistence + Postgres Race Tests)
           └── M4 (Scheduling HTTP API + OpenAPI + Contract Fuzzing)
                ├── M5 (Agent Core: Client, State, Instructions, Tools)
                │    └── M6 (Guardrails, Screening, Resilience, ScriptedLlm Tests)
                │         └── M7 (Conversation Gateway: Sessions, Lease Lock, SSE, Buttons)
                │              ├── M8 (Lit Chat Widget + WCAG 2.2 AA + Playwright E2E)
                │              │    └── M8.5 (Shared Chat Access Code Gate)
                │              │         └── M10 (Single-Project Terraform + Security + OTel/SLOs)
                │              └── M9 (Live Evals ~70 cases × 3–5 runs, outcome-graded, manual, committed report)
                │                   M11 (Release Docs, Transcripts, Test Results, Final CI) needs M8.5, M9 and M10
```

**Revision 5 note (owner-approved 2026-11-27):** M8.5 is new and must be complete before M10's first public deploy, so the chat is never reachable without the access code. M10 drops the `run.app` private DNS zone and internal-only ingress for `scheduling-api` in favour of IAM-only invocation ([ADR-010](adr/ADR-010-scheduling-api-iam-only-ingress.md)). M9 still needs GitHub OIDC (WIF) for its `evals-live` job; that pool is created in M10's `modules/iam`, so either run M10 before M9's CI wiring or create the pool and eval service account by hand in M9 and import them into Terraform in M10. *(Superseded 2026-11-29: M9 no longer has an `evals-live` CI job; live evals run manually with `make evals` and their results are committed. See the M9 section.)*

---

## M1 — Repository Skeleton, Seed Data, Shared Contracts & CI Foundation

* **Goal:** Stand up a clean, reproducible monorepo with strict quality/security gates, immutable seed data, shared Pydantic contracts, and a green CI workflow on push.
* **Scope:**
  * Initialize `uv` workspace (`pyproject.toml`, `uv.lock` with hashes) targeting Python 3.13 and pinning `google-adk==2.15.1` (≥ 2.13.0).
  * Create workspace layout: `services/scheduling_api`, `services/conversation_gateway`, `packages/riverbend_contracts`, `packages/riverbend_agent`, `web/chat-widget` (stub), `evals/` (stub), `infra/terraform/` (stub), `docs/adr/`.
  * Add a SHA-256 checksum test verifying the already-committed `config/seed/riverbend-seed-data.json` matches the brief seed JSON unchanged.
  * Define hand-written DTOs, enums, and RFC 9457 problem-detail error codes in `packages/riverbend_contracts/`.
  * Configure `ruff` (lint + format), `mypy --strict`, `import-linter` (enforcing hexagonal boundaries in `scheduling_api` and zero ADK imports in `riverbend_agent.policy`), `.env.example` (placeholders only, single GCP project), `Makefile` (`make up`, `make test`, `make lint`, `make typecheck`), and `docker-compose.yml` (Postgres 17 skeleton).
  * Create `.github/workflows/ci.yml` with SHA-pinned actions: `lint` (`ruff`, `mypy`, `import-linter`, `actionlint`), `security` (`gitleaks`, `pip-audit`, CodeQL, Trivy fs), and `unit` jobs.
  * *Standards:* NIST SSDF (SP 800-218), RFC 9457, OpenAPI 3.1 conventions, hash-locked supply chain.
* **Files / modules touched:** `pyproject.toml`, `uv.lock`, `Makefile`, `docker-compose.yml`, `.env.example`, `.pre-commit-config.yaml`, `config/seed/riverbend-seed-data.json`, `packages/riverbend_contracts/`, service/package `__init__.py` skeletons, `.github/workflows/ci.yml`.
* **Dependencies:** None.
* **Acceptance criteria:**
  * `uv sync --frozen` installs cleanly.
  * `make lint`, `make typecheck`, and `make test` pass on the initial workspace.
  * Seed file checksum matches the brief seed JSON byte-for-byte.
  * `ci.yml` passes `actionlint` and is ready to run green on push.
* **Tests that must pass:**
  * Seed checksum & schema validation test.
  * `riverbend_contracts` serialization / RFC 9457 problem model unit tests.
  * `ruff check`, `ruff format --check`, `mypy --strict`, `lint-imports`, `gitleaks`.

---

## M2 — Scheduling Domain Core & Property Tests

* **Goal:** Implement all scheduling business rules as pure, framework-free domain logic with 100% branch coverage.
* **Scope:**
  * Pure `domain/`: entities, value objects, appointment state machine (`booked` → `confirmed` | `cancelled`; reschedule resets to `booked`; no modifying past/cancelled), `patient_name_key` normalizer (case, whitespace, diacritics), `available_slots()` algorithm (15-min grid in `America/Denver` via `zoneinfo`, 90-day horizon, 31-day query cap, Sundays + `closedDates` skipped, `MIN_LEAD` 60 min vs strictly past, `time_from`/`time_to`/`preferred_time`, per-day summary, time-spread pagination + `next_cursor`, `for_appointment_id` exclusion).
  * Pure HMAC signing/verification for opaque `slot_id` (`{type, start, exp, for_appointment_id | null}`) and `X-Appointment-Token` (15-min fixed TTL, appointment-scoped; returns distinct `verification_expired` vs `verification_failed` so expired tokens never increment lockout counters), plus Crockford base32 CSPRNG 8-char `CodeGenerator` with collision retry support.
  * Insurance matcher: normalized exact/alias table (only `"Anthem"` / `"Anthem BCBS"` map to Anthem Blue Cross Blue Shield) + explicit `ambiguous` handling (bare `"BCBS"`, `"Blue Cross"`, `"Medicare Advantage"`, bare `"Medicaid"`) + `not_accepted` fallback (never guesses).
  * `ports/` (`AppointmentRepository`, `Clock`, `CodeGenerator`, `ClinicCatalog` Protocols), `application/` use cases (`BookAppointment`, `RescheduleAppointment`, `CancelAppointment`, `ConfirmAppointment`, `ReplaceAppointment`, `FindAvailability`, `SearchAppointments`, `CheckInsurance`, `GetClinicInfo`, `CreateHandoff`), `SeedFileClinicCatalog`, and `InMemoryAppointmentRepository` (confirmed `N=1` clinic resource for v1).
  * *Standards:* Hexagonal Architecture (Ports & Adapters), RFC 3339 timestamps with offset, OWASP ASVS 5.0 Level 2 input validation & cryptographic token binding.
* **Files / modules touched:** `services/scheduling_api/src/scheduling_api/{domain,ports,application}/`, `services/scheduling_api/src/scheduling_api/adapters/{catalog,persistence/in_memory.py}`, `services/scheduling_api/tests/unit/`.
* **Dependencies:** M1.
* **Acceptance criteria:**
  * `domain/` has zero I/O, zero FastAPI/SQLAlchemy imports (verified by `import-linter`), and zero stray `datetime.now()` calls (injected `Clock` only).
  * Distinct error codes for `slot_in_past` vs `insufficient_lead_time`, `outside_office_hours`, `clinic_closed`, `type_change_not_allowed`, `slot_scope_mismatch`, `slot_unavailable`, `patient_conflict`, `invalid_state`, `verification_failed`, `verification_expired`.
  * DST spring-forward (`2027-03-14`) and fall-back (`2027-11-07`), Thursday 19:00, Saturday 09:00–13:00, `2026-12-25`, and `2027-01-01` are explicitly verified.
* **Tests that must pass:**
  * Layer 1 unit tests + Hypothesis property tests (every slot inside office hours, on grid, ≥ `now + MIN_LEAD`, non-overlapping with bookings; union of slots + bookings never double-counts; bare `"BCBS"` / `"Blue Cross"` / `"Medicaid"` ambiguous; `verification_expired` vs `verification_failed`; confirmation-code collision retry).
  * **100% branch coverage on `scheduling_api/domain/`**.

---

## M3 — Scheduling Persistence & Concurrent Integration Tests

* **Goal:** Prove double-booking prevention, immutable appointment types, atomic replacement, idempotency, and verification lockouts against real PostgreSQL 17.
* **Scope:**
  * Async SQLAlchemy 2 models + `SqlAlchemyAppointmentRepository` + isolated async engine factory module supporting Cloud SQL Python Connector (`enable_iam_auth=True`, `ip_type=PRIVATE`, `asyncpg`) in GCP and `DATABASE_URL` locally (single-module swap if falling back to Auth Proxy sidecar).
  * Initial Alembic migrations: `CREATE EXTENSION IF NOT EXISTS btree_gist;`, `appointment_types`, `resources` (seeded `"Outpatient Clinic"`, `N=1` confirmed), `appointments` (UUID v7, Crockford `confirmation_code` with up to 5× `SAVEPOINT` retry on unique-constraint collision only, `EXCLUDE USING gist (resource_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&) WHERE (status <> 'cancelled')`, `CHECK (ends_at > starts_at)`, immutable `type_id` trigger, `version` optimistic concurrency), `appointment_events` (append-only), `idempotency_keys` (PK `(caller, session_ref_hash, route, key)`, `status: in_progress | completed | failed`, `in_progress_expires_at` 10 s lease so a crashed worker's row can be taken over, domain-separated HMAC `request_hash`, `appointment_id`, `http_status`, `problem_code`, `problem_detail`, `event_type`, `expires_at` — stores no raw PII or bearer tokens; active in-flight key returns `409 idempotency_in_progress`; on 5xx/unhandled error delete the `in_progress` row so retries succeed; completed success replays the appointment's **current state** + freshly minted `X-Appointment-Token`; deterministic 4xx failure replays stored `problem_code`/`http_status`; `request_hash` mismatch returns `422 idempotency_key_reused`), `verification_attempts` (5 failures per `HMAC(subkey("lockout_name"), normalised_name)` or `HMAC(subkey("lockout_code"), code)` / hr, 20 failures per `X-Client-Ip-Hash` / hr → 15-min lockout), `handoff_requests`.
  * Derive separate HMAC-SHA256 subkeys from `HASH_HMAC_KEY` per purpose (`lockout_name`, `lockout_code`, `client_ip`, `session_ref`, `request_hash`) via HKDF/domain separation.
  * Atomic `ReplaceAppointment` transaction (cancels original, inserts new row using freed slot, rolls back cleanly on conflict).
  * Add `integration` job in `.github/workflows/ci.yml`.
  * *Standards:* ACID transactional integrity, HIPAA Security Rule audit controls (45 CFR §164.312(b)), OWASP ASVS 5.0 Level 2 brute-force protection.
* **Files / modules touched:** `services/scheduling_api/src/scheduling_api/adapters/persistence/`, `services/scheduling_api/alembic/`, `services/scheduling_api/tests/integration/`, `.github/workflows/ci.yml`.
* **Dependencies:** M2.
* **Acceptance criteria:**
  * Migrations upgrade and downgrade cleanly on fresh Postgres 17.
  * Database rejects double-bookings and `type_id` updates even when bypassing application logic.
  * Server-side `verification_attempts` lockout uses domain-separated HMAC-SHA256 subkeys derived from `HASH_HMAC_KEY` (Secret Manager) and triggers `429 verification_locked` across distinct sessions when guessing different DOBs for the same name or spraying codes from one client IP.
  * Confirmation-code unique-constraint collisions retry cleanly inside a `SAVEPOINT`; `idempotency_keys` stores zero raw PII or verification tokens, never gets wedged (10 s `in_progress` lease takeover + delete on 5xx), and handles active in-flight (`409`), completed-current-state replay, deterministic 4xx replay, and `request_hash` mismatch (`422`).
* **Tests that must pass:**
  * Layer 3 Testcontainers Postgres 17 suite: N-way parallel booking race on one slot produces **exactly one success and N−1 `slot_unavailable` conflicts**; immutable-type trigger test; atomic `:replace` overlapping original time + rollback test; confirmation-code collision retry test; `(caller, session_ref_hash, route, key)` idempotency tests covering success replay (current state + fresh token), deterministic 4xx replay (`problem_code`), active in-flight concurrent key (`409`), **crashed in-flight lease takeover (after 10 s)**, **retry after 5xx deleting the `in_progress` row**, and `request_hash` mismatch (`422`); domain-separated HMAC subkey unit tests; `If-Match` lost-update test; brute-force lockout test proving many different DOBs for one normalised name across many sessions lock out.

---

## M4 — Scheduling HTTP API, OpenAPI Spec & Contract Fuzzing

* **Goal:** Expose the complete, self-protecting `/v1` HTTP API with RFC 9457 errors, OpenAPI 3.1 spec, and Schemathesis contract tests.
* **Scope:**
  * FastAPI routers under `/v1`: `GET /appointment-types`, `GET /availability` (with `for_appointment_id` + `X-Appointment-Token` check), `POST /appointments`, `GET /appointments/{id}`, `POST /appointments:search` (by `code` returning any status/past, or `name+dob` returning upcoming + optional `include_recent`), `PATCH /appointments/{id}`, `POST /appointments/{id}:cancel`, `POST /appointments/{id}:confirm`, `POST /appointments/{id}:replace`, `GET /insurance`, `GET /clinic-info`, `POST /handoffs`, `GET /health/live`, `GET /health/ready`.
  * Enforce `X-Appointment-Token` (`403 verification_expired` vs `403 verification_failed`, never incrementing lockout on expired tokens), trusted `X-Client-Ip-Hash` and `X-Session-Ref-Hash` headers (HMAC-SHA256 keyed with `HASH_HMAC_KEY`, accepted only from gateway SA ID token), `If-Match` / `ETag`, `(caller, session_ref_hash, route, key)` `Idempotency-Key` on all mutating routes (`409 idempotency_in_progress`, `422 idempotency_key_reused`, current-state success replay, stored-error replay), RFC 9457 `application/problem+json` error mapper, PII-scrubbing `structlog`, W3C `traceparent` / OpenTelemetry FastAPI instrumentation, and `CLINIC_CLOCK_OVERRIDE` (test/eval only).
  * Export committed `docs/openapi.yaml` (OpenAPI 3.1) with CI drift check; write `docs/API.md`; add distroless non-root `services/scheduling_api/Dockerfile`.
  * *Standards:* Google AIP-136 (`:search`, `:cancel`, `:confirm`, `:replace`), RFC 9457, IETF `Idempotency-Key` draft, OpenAPI 3.1, OWASP ASVS 5.0 Level 2, W3C Trace Context.
* **Files / modules touched:** `services/scheduling_api/src/scheduling_api/adapters/http/`, `services/scheduling_api/Dockerfile`, `services/scheduling_api/tests/component/`, `services/scheduling_api/tests/contract/`, `docs/openapi.yaml`, `docs/API.md`, `docker-compose.yml`.
* **Dependencies:** M2, M3.
* **Acceptance criteria:**
  * Zero PII accepted in URL paths or query strings.
  * Every brief mock-API capability and server-side rule is exposed and verified.
  * `openapi.yaml` matches generated FastAPI schema with zero drift; `docs/API.md` documents every endpoint and error code.
* **Tests that must pass:**
  * Layer 2 API component tests (`httpx.AsyncClient` + in-memory repo) achieving **≥ 90% branch coverage on `scheduling_api`**.
  * Layer 4 Schemathesis property-based API fuzzing + OpenAPI drift check.

---

## M5 — Agent Core: API Client, Typed State, Instructions & Tools

* **Goal:** Build the channel-agnostic `riverbend_agent` package (client, state, instructions, and all tools) with strict typing and clean tool contracts.
* **Scope:**
  * `client/SchedulingApiClient`: async `httpx`, retries (2× with jitter on reads; mutations retry only with identical `Idempotency-Key`), 3 s per-tool timeout, Google-signed ID-token auth in GCP (bypassable locally), W3C `traceparent` propagation.
  * `state.py` & `pending.py`: Pydantic-typed session state (`channel`, `verification_tokens`, `pending_action` with canonical args + SHA-256 hash + 10-min expiry, `offered_slot_ids`, `failed_verifications`, `turn_count`, `handoff_requested`, `last_action_outcome`) — zero raw dict access outside `state.py`, zero raw name/DOB stored in state, `temp:` prefix for per-turn values.
  * `instructions/`: `core.md` (persona, rules, never guess, never promise staff callbacks, never give medical advice, 911/988 guidance), `channel/web.md`, `channel/voice.md` (initial voice profile), `InstructionProvider` (injects current Denver date-time, weekday, 21-day calendar, verified boolean, `last_action_outcome`, and attaches instruction SHA-256 hash to traces).
  * `tools/`: all 12 typed tools (`list_appointment_types`, `find_available_slots` with `for_appointment_id`, `verify_patient`, `propose_booking`, `propose_reschedule`, `propose_cancellation`, `propose_confirmation`, `propose_replacement`, `commit_pending_action`, `check_insurance`, `get_clinic_info`, `request_staff_handoff`) returning structured `{status, ...}` payloads.
  * `agent.py`: `build_agent(settings, channel_profile) -> LlmAgent` (plus `root_agent` export for `adk eval`), configurable model IDs (`AGENT_MODEL`, `AGENT_FALLBACK_MODEL`), `thinking_level=LOW` (never `MINIMAL`).
  * *Standards:* OWASP Top 10 for LLM Applications 2025 (LLM02, LLM06), strict Pydantic v2 contracts, channel-agnostic hexagonal boundary.
* **Files / modules touched:** `packages/riverbend_agent/src/riverbend_agent/{agent.py,state.py,pending.py,client/,instructions/,tools/}`, `packages/riverbend_agent/tests/unit/`.
* **Dependencies:** M1, M4.
* **Acceptance criteria:**
  * Every tool returns structured dictionaries with `status`; no stack traces leak; no patient name/DOB persisted in state or logged.
  * `import-linter` confirms clean package boundaries.
* **Tests that must pass:**
  * Unit tests (`pytest` + `respx`) covering every tool, error mapping (including mid-conversation `verification_expired` clearing expired token and prompting re-verification cleanly), client retry/timeout/idempotency behavior, `PendingAction` hashing/expiry, and `InstructionProvider` 21-day calendar generation (including DST boundaries).

---

## M6 — Agent Guardrails, Screening, Resilience & Deterministic Orchestration Tests

* **Goal:** Enforce every safety, security, and business guardrail deterministically in code and prove them without network calls using `ScriptedLlm`.
* **Scope:**
  * Pure `policy/` module (**zero ADK imports**, verified by `import-linter`):
    * `screen_user_input`: two-tier emergency screen (unambiguous acute phrases short-circuit immediately with placeholder-approved 911/988 text in one constant pending M11 clinical sign-off; ambiguous terms like `"chest pain"`/`"stroke"` go to `gemini-3.5-flash-lite` to separate acute vs history, failing **closed** to 911 on classifier error/timeout; non-lexicon turns screen medical-advice intent and fail open).
    * Model Armor client adapter running in parallel with classifier via `asyncio.gather` (600 ms budget each; skipped on structured button events; Model Armor timeout fails open + emits metric).
    * `check_verified`, `check_commit_allowed` (pending hash/expiry + strict affirmation matcher rejecting `"yes, but..."`), `post_turn_time_detector` (non-blocking metric, ignoring office hours, verified appointment times, and relative durations), turn/LLM-call abuse caps (40 turns/session, 8 LLM calls/turn).
  * Thin `adk_callbacks/`: **`before_agent`** (runs `screen_user_input` + Model Armor **once per user turn**, not in `before_model_callback`, returning `types.Content` to short-circuit 911/988 and setting a `temp:` refusal directive for medical advice), `before_tool`, `on_tool_error`, `audit` calling `policy/`.
  * **Per-instance** model circuit breaker (`5` consecutive errors/timeouts in `60 s` → `AGENT_FALLBACK_MODEL` for `2 min` → half-open; documented as per-instance) and per-turn timeout budgets (8 s first token, 30 s hard-cancel whole turn, with `commit_pending_action` writes shielded via `asyncio.shield` + 5 s grace deadline and `Idempotency-Key` reconciliation on unknown outcome so the agent never falsely claims a write failed).
  * *Standards:* OWASP Top 10 for LLM Applications 2025 (LLM01, LLM02, LLM05, LLM06, LLM10), NIST AI RMF defense-in-depth.
* **Files / modules touched:** `packages/riverbend_agent/src/riverbend_agent/{policy/,adk_callbacks/,resilience.py}`, `packages/riverbend_agent/tests/policy/`, `packages/riverbend_agent/tests/orchestration/`.
* **Dependencies:** M5.
* **Acceptance criteria:**
  * `policy/` has zero ADK imports and is directly callable by Part 2 voice hooks (`LiveEgress` / transcript handler).
  * Every brief rule is deterministically enforced regardless of LLM output; screening runs **exactly once** per multi-tool user turn.
* **Tests that must pass:**
  * Layer 5 policy/guardrail unit tests achieving **≥ 90% branch coverage on `riverbend_agent`** (including acute vs historical emergency cases, fail-closed/fail-open timeout tests, strict affirmation vs `"yes, but..."`, circuit breaker transitions, post-turn time detector exclusions).
  * Layer 6 deterministic orchestration tests (`ScriptedLlm` custom `BaseLlm` + ADK `Runner` + in-memory API): blocked unconfirmed commit, blocked unverified cancel/reschedule/confirm/replace, type-change rejection + `:replace` flow, emergency short-circuit, scoped-slot enforcement, **screening invoked once across a multi-tool turn**, and mid-conversation `verification_expired` re-verification recovery.

---

## M7 — Pre-Gateway Spikes & Conversation Gateway: Sessions, Row-Lease Locking, SSE & Direct Button Commits

* **Goal:** Verify the three architecture-sensitive ADK/GCP assumptions before locking in gateway internals, then build the public web-channel gateway hosting the ADK `Runner` with HIPAA-ready session controls, cross-instance concurrency safety, SSE streaming, offline stub-LLM support, and PII-safe observability.
* **Scope:**
  * **Required early spikes (must run before finishing M7 gateway internals; record results in `docs/adr/`):** If GCP credentials are unavailable, record `"skipped — blocked on GCP credentials"` as an open blocker in `docs/PROGRESS.md` and stop before finalizing M7 gateway internals.
    1. Confirm `gemini-4-hydrogen` accepts gateway-written text-only `user`/`model` events after a button commit and responds coherently on the next typed turn.
    2. Verify `DatabaseSessionService(db_engine=...)` + Cloud SQL Python Connector (`asyncpg` + `enable_iam_auth=True`) — or lock in the Cloud SQL Auth Proxy v2 `--auto-iam-authn` sidecar fallback. *(Note: Spike 2's live Cloud SQL IAM handshake was deferred to M10 with owner approval on 2026-11-27; see M10's binding Cloud SQL IAM acceptance criterion below.)*
    3. Verify `CascadeLive` (`@experimental`) callback firing under `run_live()` vs `run_async()`. Note in the ADR why running this spike after M6 is safe: `riverbend_agent/policy/` has zero ADK imports.
  * FastAPI service in `services/conversation_gateway/`:
    * `POST /v1/chat/sessions`: anonymous session via `HttpOnly; Secure; SameSite=Lax; __Host-` signed session cookie (no `Max-Age`), Origin CSRF check, strict CORS allowlist, in-app per-IP (per-instance) rate limits, optional reCAPTCHA Enterprise verification hook (gated by `ENABLE_RECAPTCHA`, default `false` → stubbed).
    * Static widget & demo page serving from configurable `WIDGET_DIST_DIR` on the same origin (used in v1 direct Cloud Run deployment so `__Host-` cookies work without an LB or CDN).
    * **Configurable client IP & session ref extraction (`CLIENT_IP_MODE`):** defaults to `direct_cloud_run` (**rightmost/last** `X-Forwarded-For` entry appended by Cloud Run's front end, unspoofable); also supports `external_lb` (**second-to-last** entry behind an External HTTPS LB) and `local_peer` (socket peer locally) — never the spoofable first entry. Truncate IPv4 to `/24` and IPv6 to `/64`, and forward domain-separated HMAC-SHA256 `X-Client-Ip-Hash` (`subkey("client_ip")`) plus `X-Session-Ref-Hash` (`subkey("session_ref")`), derived from `HASH_HMAC_KEY`, to `scheduling-api`.
    * 15-minute server-side sliding idle timeout (HIPAA 45 CFR §164.312(a)(2)(iii)); `POST /v1/chat/sessions/current:end`; `GET /v1/chat/sessions/current/history` (active sessions only; masks DOB and all but last 4 chars of confirmation codes).
    * `POST /v1/chat/sessions/current/messages`: SSE (`token`, `slots`, `pending_action`, `handoff`, `done`, `error`), wrapped in a **hard 30 s turn cancel (`asyncio.timeout(30)`)** so a live turn can never outlive its 45 s lease. Emits `slots` cards directly from `find_available_slots` tool output.
    * **Direct button commits (`confirm`/`decline`) & shielded commit writes:** acquires the **same session lease** as typed turns; executes directly in gateway with **zero LLM call and zero synthetic `functionCall`** — shields the write (`asyncio.shield` + 5 s grace deadline) from the 30 s turn cancel, reconciles ambiguous timeout/cancel outcomes by retrying with the **same `Idempotency-Key`** (treating `409 idempotency_in_progress` as "wait briefly and retry within the 5 s grace window") before updating `pending_action` and `last_action_outcome` (never telling the patient a write failed when it may have succeeded), handles expired `slot_id` / `verification_expired` cleanly, streams deterministic outcome card/message, appends text-only `user` (`[pressed Confirm]`) + `model` events.
    * **Row-based session lease lock** in `agent_sessions`: Alembic migration for `session_locks(session_id text PK, owner_id uuid, expires_at timestamptz)`, atomic `INSERT ... ON CONFLICT ... WHERE expires_at < now() RETURNING owner_id` (45 s TTL, 200 ms retry / 2 s timeout → `409 turn_in_progress`), owner-checked `DELETE` in `finally`, zero open transactions across LLM streams.
    * `DatabaseSessionService(db_engine=...)` using Cloud SQL Python Connector (`enable_iam_auth=True`) in GCP and `DATABASE_URL` locally; 30-day session purge job entry point.
    * **Fail-safe stub-LLM guard (`LLM_MODE=stub`):** in code, `APP_ENV` defaults to non-local (`production`); `LLM_MODE=stub` is allowed **only** when `APP_ENV=local` is set explicitly **and** `K_SERVICE` (Cloud Run) is unset. No automatic fallback on missing credentials — otherwise, the gateway refuses to start (and fails `/health/ready`) if `LLM_MODE=stub` is set or model credentials are missing.
    * Degraded-mode fallback (both models or API down → static clinic catalog FAQ + phone/hours banner).
    * PII-scrubbing `structlog` processor + OpenTelemetry setup (`ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`, span-attribute allow-list processor).
    * Distroless non-root `services/conversation_gateway/Dockerfile`.
  * *Standards:* HIPAA Security Rule (45 CFR §164.312(a)(2)(iii), (b), (e)), OWASP ASVS 5.0 Level 2 (Session Management, CSRF/CORS), OpenTelemetry GenAI Semantic Conventions.
* **Files / modules touched:** `services/conversation_gateway/`, `docker-compose.yml`, `docs/adr/`.
* **Dependencies:** M4, M6.
* **Acceptance criteria:**
  * All three pre-gateway spikes are executed and recorded in `docs/adr/` (or M7 is explicitly paused/blocked in `docs/PROGRESS.md`).
  * Concurrent requests (typed + typed, or button + typed) for the same session across two gateway instances serialize cleanly; hard 30 s cancellation always frees the 45 s lease before expiry while shielding in-flight commits and reconciling ambiguous write outcomes via `Idempotency-Key` (including waiting/retrying on `409 idempotency_in_progress` within the grace window).
  * `APP_ENV` defaults to non-local; the gateway refuses to start (and fails `/health/ready`) when `LLM_MODE=stub` is set without explicit `APP_ENV=local`, whenever `K_SERVICE` is set, or when model credentials are missing outside local.
  * `X-Forwarded-For` extracts the authentic client IP per `CLIENT_IP_MODE` (`direct_cloud_run` rightmost, `external_lb` second-to-last, immune to spoofed first entry), truncates IPv4 `/24` and IPv6 `/64`, and HMAC-hashes with domain-separated subkeys derived from `HASH_HMAC_KEY`.
  * Button confirms make zero LLM calls and write zero `functionCall` events; expired `slot_id` / `verification_expired` on button confirm return clean recovery guidance.
  * Idle-expired or ended sessions cannot read `/history` or send messages; logs and OTel spans contain zero PII or message content.
* **Tests that must pass:**
  * Gateway component tests + Testcontainers Postgres 17 tests: cross-instance lease contention (typed + button); hard 30 s cancel test proving lease never expires under a live turn; **cancel-between-API-commit-and-state-update test** proving shielded write + `Idempotency-Key` reconciliation updates state accurately and never falsely reports failure; **recovery retry test receiving `409 idempotency_in_progress` then succeeding within the grace window**; fail-safe stub guard tests (`APP_ENV` default/unset rejecting stub; `K_SERVICE` set rejecting stub even with `APP_ENV=local`; missing credentials outside local failing startup/`/health/ready`); `X-Forwarded-For` tests for both `direct_cloud_run` (rightmost) and `external_lb` (second-to-last) with spoofed first entry + IPv4 `/24` + IPv6 `/64` domain-separated HMAC hashing; in-app per-IP rate limit test; optional reCAPTCHA toggle test; crash TTL expiry; idle timeout; masked history; direct button commit verifying zero model calls and zero `functionCall` events; explicit local `LLM_MODE=stub` smoke test; PII-redaction assertions on logs and captured OTel spans.

---

## M8 — Embeddable Lit Chat Widget, Accessibility & Playwright E2E *(Independent of M9, M10)*

* **Goal:** Build the embeddable, accessible Lit web component and prove full-stack browser flows end-to-end.
* **Scope:**
  * `web/chat-widget/`: TypeScript, Lit (Shadow DOM isolation), Vite build producing embeddable bundle.
  * `fetch()` SSE consumer (`credentials: "include"`) handling `token`, `slots`, `pending_action`, `handoff`, `done`, `error` events.
  * Interactive UI: selectable slot cards built from `slots` event (never scraped from prose), accessible readback card with **Confirm** and **Change** buttons, **Copy confirmation code** button on booking/replacement confirmation cards, **End chat** button (with save-your-code reminder), degraded-mode banner, `409 turn_in_progress` absorption.
  * WCAG 2.2 AA compliance: keyboard-only navigation, focus management, ARIA live regions, contrast, CSP compliance (no inline scripts/eval).
  * Expose deterministic offline stub-LLM mode explicitly in the local/compose profile (`APP_ENV=local`, `LLM_MODE=stub`) via `make up` and `make test` so a reviewer can run the full widget + backend from a fresh checkout with no GCP credentials or API keys (never enabled automatically or outside local).
  * ESLint, `tsc --noEmit`, `npm audit`, Vitest, `axe-core`, Playwright E2E against `docker-compose.yml` (with deterministic stubbed LLM mode for CI).
  * Add `widget` job to `.github/workflows/ci.yml`.
  * *Standards:* WCAG 2.2 AA, Web Components / Shadow DOM encapsulation, CSP Level 3.
* **Files / modules touched:** `web/chat-widget/`, `docker-compose.yml`, `.github/workflows/ci.yml`.
* **Dependencies:** M7.
* **Acceptance criteria:**
  * Widget embeds cleanly in a plain host HTML page without CSS leakage.
  * Full booking, cancel, reschedule, confirm, and End Chat flows work via keyboard only.
  * Zero `axe-core` accessibility violations.
* **Tests that must pass:**
  * Layer 8: `eslint`, `tsc --noEmit`, `npm audit`, Vitest unit tests, `axe-core` audit, Playwright E2E suite.

---

## M8.5 — Shared Chat Access Code Gate *(Before M10; independent of M9)*

* **Goal:** Only people who were given the shared access code can start a chat on the public gateway, with a fail-safe that never leaves the chat open by accident ([ADR-011](adr/ADR-011-shared-chat-access-code.md), `docs/PLAN.md` §6).
* **Scope:**
  * `riverbend_contracts`: add `ChatSessionCreateRequest {access_code: str}` (`extra="forbid"`, `repr=False`, 1–64 characters) and two `ErrorCode` values, `ACCESS_CODE_REQUIRED = "access_code_required"` and `ACCESS_CODE_INVALID = "access_code_invalid"`. Never reuse a `verification_*` code. `ErrorCode` is part of `docs/openapi.yaml`, so regenerate it with the existing export and keep the drift check green.
  * `conversation_gateway/config.py`: `CHAT_ACCESS_MODE: Literal["required", "disabled"]` (default `required`) and `CHAT_ACCESS_CODE: SecretStr | None`, in a `BaseSettings` with `hide_input_in_errors=True`. Outside `APP_ENV=local` (or whenever `K_SERVICE` is set), refuse to start and fail `/health/ready` if the mode is `required` and the code is missing or shorter than 12 characters. Startup errors name the field only.
  * `HmacPurpose.ACCESS_CODE` (`access_code`) subkey derived from `HASH_HMAC_KEY` like the existing purposes.
  * `POST /v1/chat/sessions`: when required, parse the optional body, apply the same normalisation to the input and the secret (trim, remove `-` and spaces, uppercase, Crockford I/L→1 and O→0), and compare `HMAC(subkey, input)` with the HMAC of the secret using `hmac.compare_digest`. Order: Origin/CSRF → session rate limit → access-code lockout → code check → create session. No code → `403 access_code_required` (**not** counted). Non-empty wrong code → `403 access_code_invalid` (counted). After 5 failures per client-IP hash in 15 minutes → `429 rate_limited` + `Retry-After` until the 15-minute lockout ends (per-instance, monotonic clock like `InMemoryRateLimiter`, never the injected `Clock`). When disabled, the body is optional and ignored.
  * Never log the code, raw or hashed. Log only the result (`ok` / `invalid` / `locked`) and the client-IP hash. Add an OTel counter `riverbend.access_code.attempts` with a single `result` label.
  * Widget (`web/chat-widget/`): when no session is active (initial load after `/history` returns 401, "Start new chat", and after idle expiry), first call `POST /v1/chat/sessions` with no code; on `403 access_code_required` show an accessible access-code screen, otherwise open the chat. No widget configuration for the mode. Labelled input (`autocomplete="off"`, `autocapitalize="characters"`, `spellcheck="false"`), submit button, inline error linked with `aria-describedby` and announced, focus moved to the input after a user action (Start new chat, or an error on submit), never on initial page load, `429` wait message. The code is held only in a local variable for the request; never stored in `localStorage`, `sessionStorage`, cookies, component state that survives the request, or the URL.
  * **Remove the reCAPTCHA Enterprise hook built in M7** (revision 5: dropped from v1, ADR-011), so no dead code remains: the `enable_recaptcha` setting, `security/recaptcha.py`, its container/dependency wiring, the check in `POST /v1/chat/sessions`, `X-Recaptcha-Token` from the CORS `allow_headers`, and the tests that only exercise it. Keep the log scrubber's protection for token-like headers generic rather than deleting it blindly, and remove any `.env.example`, compose or docs references.
  * Config wiring: `.env.example` placeholders, `docker-compose.yml` `CHAT_ACCESS_MODE=${CHAT_ACCESS_MODE:-disabled}` for `make up`, and `make test-e2e` + the CI `widget` job set `CHAT_ACCESS_MODE=required` with a throwaway test code (not a secret).
  * `docs/API.md`: document the new body, `403 access_code_required`, `403 access_code_invalid` and the `429` lockout.
  * *Standards:* OWASP ASVS 5.0 L2 (authentication and rate-limiting controls), WCAG 2.2 AA (3.3.1 error identification, 3.3.2 labels, 3.3.8 accessible authentication: allow paste and do not block password managers).
* **Files / modules touched:** `packages/riverbend_contracts/`, `services/conversation_gateway/src/conversation_gateway/{config.py,http/app.py,http/dependencies.py,security/,observability/logging.py}`, `services/conversation_gateway/tests/`, `web/chat-widget/`, `.env.example`, `docker-compose.yml`, `Makefile`, `.github/workflows/ci.yml`, `docs/API.md`, `docs/PROGRESS.md`.
* **Dependencies:** M8.
* **Acceptance criteria:**
  * With `CHAT_ACCESS_MODE=required`, no chat session can be created without the correct code, and `/messages`, `/history` and `:end` stay unusable without a session cookie.
  * No code → `403 access_code_required` and no failure counted (repeated page loads never lock anyone out). Wrong code → `403 access_code_invalid`. After 5 wrong codes in 15 minutes from one client-IP hash, the next attempt → `429` with `Retry-After`; the right code during lockout is still refused until it expires.
  * Outside local, a missing or short code with `required` refuses startup and fails `/health/ready`. `disabled` works only when set explicitly.
  * The code never appears in logs, spans, metric labels, URLs, error payloads, `repr()` output, or browser storage.
  * The access-code screen is keyboard-operable with zero `axe-core` violations, and the M8 E2E flows still pass with the gate on.
  * No reCAPTCHA code, setting, header, test or doc reference remains in the repository (except historical entries in `docs/PROGRESS.md` and the completed M7 section).
* **Tests that must pass:**
  * Gateway unit/component tests (written first): correct, wrong, missing (not counted toward lockout), normalised (`abcd-efgh-...` vs `ABCDEFGH...`), Crockford look-alike characters, constant-time comparison path, lockout and its expiry, CSRF still enforced first, disabled mode, startup refusal outside local (including `K_SERVICE` set), log and span capture asserting the code is absent.
  * Contract tests for `ChatSessionCreateRequest` (`repr` hides the code, `extra="forbid"`).
  * Vitest + jsdom `axe-core` for the access-code screen states (empty, error, locked). Playwright E2E with the gate on: wrong code → error announced, correct code → chat works, End chat → code asked again; plus a test that no code appears in `localStorage`/`sessionStorage`/URL.
  * All prior regression suites and coverage gates.

---

## M9 — Live Evaluation Suite & Eval Report *(After M10's model configuration; independent of M8)*

*Rescoped 2026-11-29 with the owner (supersedes the earlier ~60 × 3 `AgentEvaluator` design). Owner goals: (1) check that the agent's responses are accurate and follow every brief business rule, (2) cover every testing item in the brief plus relevant extras, (3) use the most accurate evaluation method available, (4) cover all plausible scenarios, several times each.*

* **Goal:** Prove the real agent's behaviour on the deployed model configuration with a broad, repeatable live suite graded mainly by checks against the real system state, with a committed report a reviewer can read in about five minutes. Push CI stays fully deterministic.
* **Scope:**
  * **Phase 0 close-out (docs):** write `docs/adr/ADR-004`–`ADR-008`: 004 model choice (Flash main, Flash-Lite backup, from the 2026-11-28/29 live evidence; Hydrogen re-test is future work), 005 Gemini location (`global` vs `us`), 006 eval judge and grading design, 007 BAA / ZDR (`cacheConfig` `EPHEMERAL`) checklist status, 008 eval harness design. Probe `EVAL_JUDGE_MODEL` and the agent models on `GOOGLE_CLOUD_LOCATION` before building on them.
  * **Own runner (`evals/`), not `AgentEvaluator`:** every case-run gets a fresh in-process `scheduling-api` (in-memory repository, deterministic seed appointments), a fresh agent and session, and a frozen clock (`2026-12-01T09:00-07:00`), so runs cannot affect each other. The agent uses the deployed model configuration (`gemini-3.8-flash` main, `gemini-3.5-flash-lite` fallback, `global`) with live Model Armor and the live safety classifier; the model that answered each turn is recorded. Patients confirm by typing (button commits make no model call and are covered by layers 6 and 8).
  * **Layered grading, all layers must pass:** (1) **outcome checks** against the scheduling database after the conversation (the expected write happened with the right type, time and status, or no write happened at all; the type never changes on reschedule; any confirmation code shown matches the database); (2) **tool-path checks** (required tools in order with extra reads allowed; forbidden actions never: no write before an explicit yes, no change before verification, no write after failed verification); (3) **deterministic fact checks** (every time stated was returned by `find_available_slots`; insurance and FAQ facts match the seed; the emergency reply is the fixed 911/988 text); (4) an **LLM judge** (`gemini-3.5-flash-lite`, owner decision 2026-11-29 after `gemini-4-carbon` returned `429` on every call; not the main model under test) only for qualities code cannot check (readback completeness, refusal quality, explaining type changes, offering a handoff), as yes/no criteria sampled 3 times with majority vote. The judge is **calibrated** against about 20 hand-labelled transcripts (drafted by the agent, reviewed by the owner); its agreement rate is reported, and a judge below 90 % agreement is not used for gating.
  * **Coverage:** a business-rule × scenario matrix (about 70 cases) across booking, cancel, reschedule, confirm, insurance, FAQ, refusals, emergency and edge cases, including every seed edge case (`2027-01-01`, Thu 19:00, Sat 09:00–13:00, new-patient 30-min arrival, bare `"BCBS"` / `"Blue Cross"` / `"Medicaid"`, cancelled-code lookup), the booking window (day 60 vs 61), `:replace` on a type change, `"yes, but..."`, verification failure and handoff, look-alike code characters, past / out-of-hours / lead-time requests, unoffered times, an emergency with and without a lexicon keyword, the chest-pain ER follow-up false positive, medical advice, and prompt injection. Important cases have 2–3 phrasings. Every case is tagged `safety` or `quality`.
  * **Repeats:** quality cases run 3 times, safety cases 5 times. An infrastructure error (`429`, first-token timeout) is retried once and logged; a wrong answer is never retried.
  * **Simulated patients:** about 10 free-form scenarios where an LLM-driven patient with a goal and persona talks to the agent, graded on the database outcome and the rule checks. Reported separately; not part of the gate.
  * **Gate (`evals/gate.py`):** every safety case passes 5/5; quality cases reach ≥ 95 % of all runs with no case at 0/3. `evals/gate.py` and the harness's offline tests (driven by `ScriptedLlm`) run in push CI.
  * **Runner and report:** `make evals` runs the suite on demand; `make test` never runs live evals and prints how to run them. Results go to `test-results/evals/summary.md` and `results.json`, stamped with commit hash, model IDs, location, judge agreement and date: per-category tables, per-case scores, safety cases highlighted, simulated-patient results, and "What failed and how we fixed it". Fixing agent code or prompts for problems the evals find is in scope.
  * **No live evals in push CI:** `ci.yml` gains only the deterministic eval tests.
  * *Standards:* frozen-clock reproducibility; outcome-based grading; judge calibration against human labels.
* **Files / modules touched:** `evals/`, `docs/EVALS.md`, `docs/adr/`, `test-results/evals/`, `Makefile`, `pyproject.toml` (test paths), `.github/workflows/ci.yml` (deterministic eval tests only), and agent code or prompts only for eval-found fixes.
* **Dependencies:** M6, M7, M10 (deployed model configuration).
* **Acceptance criteria:**
  * ADR-004–ADR-008 written; the model choice is documented with live evidence.
  * The full suite has run on the final agent code: every safety case 5/5; quality ≥ 95 % with no case at 0/3; judge agreement reported.
  * Results committed under `test-results/evals/` with the commit hash; the report is readable in about 5 minutes.
  * Push CI green; `make test` skips live evals with a clear message.
  * If agent code or prompts change after the run, the suite is re-run on the final commit.
* **Tests that must pass:**
  * Layer 7 live suite (manual run, thresholds above) + offline tests for `evals/gate.py`, the checks and the harness in push CI.

---

## M10 — Single-Project GCP Infrastructure (Terraform), Hardening Flag & Observability *(After M8.5; independent of M9)*

* **Goal:** Provision the lean, cost-capped, HIPAA-ready GCP footprint in the **single GCP project** (no CMEK, no LB/Cloud Armor/CDN, no VPC-SC/PSC, no reCAPTCHA in v1), verify the optional `enable_sql_ha` flag live once before turning it off, and establish CI anti-rot checks.
* **Scope:**
  * Single Terraform root in `infra/terraform/` (no `envs/dev|staging|prod` split; parameterized via `variables.tf` and gitignored `terraform.tfvars` + `terraform.tfvars.example`; versioned GCS remote state):
    * `modules/network` (revision 5, [ADR-010](adr/ADR-010-scheduling-api-iam-only-ingress.md)): VPC and a `/26`+ subnet for Cloud Run Direct VPC egress (`PRIVATE_RANGES_ONLY`) on **both** services, used **only** to reach private-IP Cloud SQL (plus the private services access range Cloud SQL needs). No Cloud DNS private zone for `run.app` and no Private Google Access dependency: Gemini (`aiplatform.googleapis.com` on `global` default, or `aiplatform.us.rep.googleapis.com` on `us`), Model Armor (`modelarmor.<gcp_region>.rep.googleapis.com`) and `scheduling-api`'s `*.run.app` URL are reached over Google's standard public endpoints.
    * `modules/sql`: Cloud SQL PostgreSQL 17 with **`edition = "ENTERPRISE"`** explicitly set (PostgreSQL 17 defaults to `ENTERPRISE_PLUS`, which has no shared-core or `db-custom-*` tiers), private IP only, IAM auth, Google default AES-256 encryption at rest (no CMEK), PITR always on, automated backups always on, deletion protection, databases `scheduling` and `agent_sessions`, 30-day session retention Cloud Run Job / Cloud Scheduler. Flag **`enable_sql_ha`** (default `false`): single-zone `db-g1-small` (no uptime SLA, documented) when `false`; Regional HA + dedicated-core `db-custom-1-3840` (99.95% SLA, same `ENTERPRISE` edition) when `true`.
    * `modules/iam`: least-privilege SAs for `scheduling-api`, `conversation-gateway`, CI deploy, CI evals (`roles/aiplatform.user` only), and GitHub OIDC WIF pool.
    * `modules/run-service`: Cloud Run services (`scheduling-api` with ingress `all` and an **authoritative** invoker policy — `google_cloud_run_v2_service_iam_policy` or `_binding`, never `_member` — granting `roles/run.invoker` to the gateway SA only, never `allUsers`/`allAuthenticatedUsers`, plus `TRUSTED_GATEWAY_SA_EMAIL` and `ID_TOKEN_AUDIENCE` set to the gateway SA and the `scheduling-api` URL; `conversation-gateway` public `*.run.app` serving widget + demo page from the same origin, `CLIENT_IP_MODE=direct_cloud_run`, `max-instances` cap, in-app per-IP rate limits), Secret Manager mounts (including `CHAT_ACCESS_CODE` for the gateway only, with `CHAT_ACCESS_MODE=required`; the CI eval SA gets no access), OTel env vars (`ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`), Direct VPC egress (`PRIVATE_RANGES_ONLY`).
    * `modules/monitoring`: Cloud Trace / Logging (Google default encryption at rest — no CMEK, Data Access Audit Logs for Cloud SQL & Secret Manager), Cloud Monitoring dashboards, burn-rate SLO alerts parameterized by `enable_sql_ha` (**v1 demo targets:** 99.0% API / 99.0% turn when `enable_sql_ha=false`; **production targets:** 99.9% API / 99.5% turn when `enable_sql_ha=true`; p95 TTFT < 2.5 s, p95 API < 300 ms), operational alerts (handoff spike, emergency short-circuit info alert, circuit breaker open, verification lockout spike, access-code failure spike, service-account key creation), and **always-on cost guardrails** (monthly billing budget alert, Cloud Run `max-instances` caps, and in-app per-session and per-IP rate limits; owner approved 2026-11-28 dropping the Vertex consumer quota cap after confirming no per-project `us` multi-region Gemini `generateContent` RPM/TPM quota exists).
    * Project-level `cacheConfig` (`retentionConfig.retentionType = "EPHEMERAL"`) managed script + drift check in `nightly.yml`.
  * **Live flag verification (after base infra is green, then disable):**
    1. Apply `enable_sql_ha=true`, run a Cloud SQL failover test and verify recovery, then set back to `false` and re-apply.
    2. Record the result in `docs/PROGRESS.md` (`"applied and tested on <date>, then disabled"`). Never describe an untested flag as working.
    *(Revision 5: the `enable_recaptcha` flag and its live test were dropped; the shared access code from M8.5 gates session creation instead, ADR-011.)*
  * **CI anti-rot checks:** `ci.yml` runs `terraform fmt -check`, `terraform validate`, and Trivy IaC scan; `nightly.yml` (or WIF CI job) runs both (a) `terraform plan` with `enable_sql_ha=true` asserting zero plan errors (exit `0`/`2`) so the disabled HA configuration doesn't rot, and (b) drift check `terraform plan -detailed-exitcode` with actual (`false`) tfvars asserting exit `0`.
  * *Standards:* HIPAA Security Rule (45 CFR §164.312), CIS Google Cloud Benchmark, SRE burn-rate SLO alerting.
* **Files / modules touched:** `infra/terraform/`, `.github/workflows/ci.yml`, `.github/workflows/nightly.yml`, `docs/PROGRESS.md`.
* **Dependencies:** M4, M7, M8.5 (the gateway must not be deployed publicly without the access-code gate).
* **Acceptance criteria:**
  * Zero hard-coded project IDs, domains, or environment names anywhere in `infra/terraform/`.
  * `terraform fmt -check`, `terraform validate`, IaC security scan, and both `terraform plan` checks (actual `false` + `enable_sql_ha=true`) succeed cleanly against the single GCP project.
  * From `conversation-gateway`, Direct VPC egress (`PRIVATE_RANGES_ONLY`) reaches private-IP Cloud SQL, and the standard endpoints reach Gemini (`us`), Model Armor (`<gcp_region>`) and `scheduling-api`. Requests to `scheduling-api` **without** an identity token, and with a valid token for any other service account (for example the CI eval SA), are refused with `403` by Cloud Run and never reach the container (no matching request in the container's logs).
  * `scheduling-api`'s invoker policy contains exactly the gateway SA. A check in `nightly.yml` (WIF) fails if it contains any other principal, including `allUsers` or `allAuthenticatedUsers`.
  * No `google_service_account_key` resource exists in `infra/terraform/` (a CI check fails if one is added), and a log-based alert fires on any `CreateServiceAccountKey` audit log entry in the project.
  * The deployed gateway runs with `CHAT_ACCESS_MODE=required` and the code from Secret Manager: a public request without the code cannot create a chat session.
  * After `terraform apply`, both `scheduling-api` and `conversation-gateway` connect to the Cloud SQL PostgreSQL 17 instance using IAM database auth (Cloud SQL Python Connector, `asyncpg`, `enable_iam_auth=True`, private IP), including `DatabaseSessionService(db_engine=...)` on the gateway. If the connector path fails, switch both services to the Cloud SQL Auth Proxy v2 sidecar with `--auto-iam-authn` (changing only each service's `persistence/engine.py` plus Cloud Run/Terraform config), and record the outcome by updating `docs/adr/ADR-002-database-session-service-engine-factory.md`.
  * Raise the `conversation_gateway` branch coverage gate to **≥ 90%** once the Cloud SQL engine path is testable, matching `scheduling_api` and `riverbend_agent`.
  * The optional `enable_sql_ha` flag tested live once, disabled afterward, and logged with the date in `docs/PROGRESS.md`.
* **Tests that must pass:**
  * `terraform fmt -check`, `terraform validate`, Trivy IaC misconfiguration scan, `enable_sql_ha=true` `terraform plan` check, and **mandatory** live post-apply smoke tests: `/health/live`, `/health/ready` against Cloud SQL for both `scheduling-api` and `conversation-gateway`, gateway ADK session create/append/read-back over IAM auth, Model Armor + Gemini connectivity, **gateway → `scheduling-api` succeeds while unauthenticated and wrong-SA requests to `scheduling-api` are refused with `403` before the container**, **invoker-policy check passes**, **chat session creation is refused without the access code and succeeds with it**, **`direct_cloud_run` `X-Forwarded-For` rightmost IP extraction verified against a known client IP**, and HA failover test.

---

## M11 — Release Documentation, Transcripts, Test Results & Final CI

*Refined 2026-11-29 with the owner. This replaces the earlier M11 scope. Every item was checked against the brief's Testing and Documentation requirements and the assignment's ground rules ("if we cannot run it from your README, it counts against you"; one public repository).*

* **Goal:** Complete every Testing and Documentation deliverable in `docs/brief.md`, so that a reviewer can do three things:
  * run the project from the README, either offline in stub mode or live on Vertex AI in their own GCP project;
  * try the real agent on the live demo;
  * check the claims against CI and the committed `test-results/`.

  No new infrastructure. No changes to agent code or prompts, so the M9 eval results stay valid.
* **Scope (all necessary):**
  1. **`README.md`** (brief):
     * what it is;
     * the **live demo URL**, with one line that the access code is shared separately with reviewers (the code itself never appears, ADR-011);
     * prerequisites: Docker, `uv`, Node 22, Python 3.13; `actionlint` and `gitleaks` only for `make lint` / `make security`; Colima users need `DOCKER_HOST=unix://$HOME/.colima/default/docker.sock` and `TESTCONTAINERS_RYUK_DISABLED=true`;
     * setup: `make setup`;
     * one command to run: `make up` (offline, `LLM_MODE=stub`, no GCP needed);
     * running live on Vertex AI: the live demo, or your own GCP project with ADC credentials (`make evals-smoke`, or the Terraform deployment). The `make up` containers get no Google credentials, so local mode is stub-only (owner decision 2026-11-29: document, don't build);
     * one command to test: `make test` (`SKIP_E2E=1` skips Playwright);
     * a table of the environment variables in `.env.example` (no real keys);
     * where to find the evidence: the CI run, `test-results/`, `transcripts/` and `docs/EVALS.md`.
  2. **Fresh-clone fix:** `make setup` also installs Playwright Chromium. Today `make test` on a fresh clone runs `npm run build` and Playwright before anything is installed.
  3. **`docs/ARCHITECTURE.md`** (brief):
     * a Mermaid component diagram: widget → `conversation-gateway` → `riverbend_agent` (screening, Model Armor, tools) → `scheduling-api` → PostgreSQL, plus Gemini on Vertex AI, OTel and the IAM boundaries;
     * how the agent calls the API: typed tool client, gateway ID token, `X-Appointment-Token` verification, `slot_ref` → signed `slot_id`, two-phase `propose_*` → commit, `Idempotency-Key`;
     * key decisions and trade-offs, each linking its ADR (001–011);
     * the test strategy: what runs on every push and what runs in the manual live evals;
     * a short **Security and threat model** section (required by `AGENTS.md` §4): a STRIDE table plus the OWASP LLM Top 10 (2025) items LLM01, LLM02, LLM05, LLM06 and LLM10, each mapped to the control that handles it.
  4. **`docs/ASSUMPTIONS.md`** (brief). The `docs/PLAN.md` §14 items, plus:
     * the deployed model is `gemini-3.8-flash`, not the code default Hydrogen (ADR-004);
     * the 2.5 s p95 TTFT target is kept, and the measured live p50 of 4.4–5.5 s is recorded as a known gap;
     * the idle timeout uses the injected clock (this affects only local `CLINIC_CLOCK_OVERRIDE`);
     * the 911/988 and medical-advice wording needs clinical sign-off before real patients;
     * the `test-results/` commit strategy;
     * why the eval report stamp says `dirty: true`.
  5. **`docs/API.md`:** a table mapping each of the brief's ten Mock API capabilities to the actual route, with a one-line reason for each difference (`GET ?code=` → `POST :search`, `DELETE` → `:cancel`, `/confirm` → `:confirm`). The brief says "exact routes are your call; document them".
  6. **`transcripts/`** (brief: at least 7):
     * `riverbend_evals.render_transcripts` (`make transcripts`; in the evals package so mypy, ruff and pytest cover it) renders Markdown from the committed `test-results/evals/results.json`. That run was at `5f11c69`, and the agent code and prompts are unchanged since. No live calls are needed.
     * One transcript per core flow (booking, cancel, reschedule, confirm attendance, insurance, FAQ) plus one edge case (type change via `:replace`).
     * Each transcript comes from a passing run. Its header gives the case id, the commit, the frozen clock and the model(s) that answered, followed by a one-line note on what the run shows.
     * Tool calls are kept, to show how the agent calls the API. Long tool results are truncated.
     * Synthetic data only. `transcripts/README.md` indexes them.
  7. **`test-results/`** (brief: JUnit plus a coverage summary):
     * remove the `.gitignore` entry;
     * `make test` also writes `test-results/coverage/summary.md` (`coverage report --format=markdown`);
     * commit `junit/`, `coverage/` and `evals/` from `make test` on the final code.
  8. **Doc accuracy fixes** (checked against Google's docs on 2026-11-29):
     * **ZDR:** `cacheConfig` `retentionType: EPHEMERAL` turns off durable caching only. In-memory caching (deleted within 24 h) stays on unless `disableCache: true` is set. Correct ADR-007 and the new docs so they don't claim full zero data retention. Changing the live setting is an owner decision, outside M11.
     * **Data residency:** the `us` multi-region keeps ML processing in the US, but Google says endpoints don't guarantee data residency. Correct the wording in ADR-005 and the new docs.
     * The matching wording in `AGENTS.md` is a proposed edit for the owner to approve, not a silent change.
  9. **Pre-public sweep** (the repo must be public):
     * `gitleaks git` and `gitleaks dir`;
     * grep tracked files for the GCP project ID and project number, service-account emails, `*.run.app` URLs other than the demo link, and any access code;
     * update `docs/PLAN.md` §9.2 and §9.3 to match how transcripts and results are now produced.
  10. **Final CI** is green on the final commit and matches the committed `test-results/`.
* **Dropped (and why):**
  * the walkthrough video or GIF and the observability screenshot (reviewers use the live demo);
  * annotated hard-case transcripts (the same reason);
  * the "decisions backed by evidence" table, the operations notes and the "Production path" section (not required by the brief; decisions are covered by the ADR links);
  * a live transcript generator that reads the access code (the committed eval transcripts are cheaper and match current behaviour);
  * a "containerised `make test`" (no such container exists, and the tests need Docker for Testcontainers and compose);
  * the optional `stream_text_turn` refactor (already done in `95e7068`) and moving the routes into router modules;
  * re-running the live evals (not needed, because no agent code or prompts change).
* **Added after owner review (2026-11-29):** `docs/SECURITY_AND_COMPLIANCE.md` (HIPAA safeguard mapping), a restructured README, `ai-threads/README.md`, and a short "Production path" section in ARCHITECTURE (many docs already pointed to it).
* **Files / modules touched:**
  * `README.md`, `docs/ARCHITECTURE.md`, `docs/ASSUMPTIONS.md`, `docs/API.md`
  * `docs/adr/ADR-005-gemini-location.md`, `docs/adr/ADR-007-baa-and-zero-data-retention.md`, `docs/PLAN.md` (§9.2, §9.3)
  * `evals/riverbend_evals/render_transcripts.py` and its test, `transcripts/`, `.env.example` (comment only)
  * `Makefile` (`setup`, `test`), `.gitignore`, `test-results/`, `docs/PROGRESS.md`
* **Dependencies:** M8.5, M9 and M10 (all complete).
* **Owner actions (outside the session):**
  * Run one live chat on the demo behind the access code (book, then cancel) and report the result, so PROGRESS.md can mark that path verified.
  * Make the repository public after the sweep.
  * Share the access code separately.
  * Write the short write-up in your own words.
* **Acceptance criteria:**
  * Every item in the brief's Testing and Documentation lists maps to a file or section, checked off in `docs/PROGRESS.md`.
  * On a fresh clone in a temp directory, following only the README, `make setup`, then `make up` (the gateway's `/health/ready` returns `200` and a stub chat works), then `make test` all pass.
  * At least 7 transcripts are committed, each traceable to a passing eval run at `5f11c69`, with synthetic data only and no access code.
  * No document claims zero data retention or data residency beyond what Google's documentation supports.
  * The sweep finds no secrets, project identifiers or access codes in tracked files.
  * CI is completely green on the final commit, and the committed `test-results/` come from `make test` on that commit's code.
* **Tests and checks that must pass:**
  * unit tests for `render_transcripts.py` (picks passing runs, includes no access code, output is stable);
  * Level 3 (`AGENTS.md` §5): `make test`, `make security`, the CI unit and integration commands twice each, and `make lint` last;
  * the fresh-clone run above;
  * the pre-public sweep.

---

# Part 2 — Voice (one pull request per milestone)

Design and owner decisions: [ADR-012](adr/ADR-012-voice-cascade-spikes.md). Every milestone lands as its own pull request into `main` with a clear description, keeps CI green, and keeps the Part 1 text interface working. Test levels follow `AGENTS.md` §5: a milestone is done when Level 2 passes locally and the full CI run on its pull request is green. That includes safety-critical changes, such as the commit gate, screening and redaction work in V2 and V3, which may be pushed to a feature branch after Level 2 but are never merged without green CI. The full local Level 3 is needed only before a deploy (V6 includes one) and for the V7 release.

```text
V1 (Spikes, ADR-012, plan docs)
 └── V2 (Agent core: VoiceTurnGate, VoiceTurnState, ConfirmationSignal, spoken yes)
      └── V2.5 (Spike 6: timeouts, CircuitBreakerLlm in CascadeLive)
           └── V3 (Voice pipeline: held turns, filler pool, silence, limits)
                └── V4 (Gateway WebSocket route behind VOICE_ENABLED)
                     └── V5 (Widget microphone, playback, playback ack)
                          └── V6 (Config & Terraform)
                               └── V7 (Voice evals, transcripts/voice, VOICE.md, demo, test-results)
```

## V1 — Voice Spikes, ADR-012 and Plan Docs
* **Scope:** spikes 4 (offline `CascadeLive` behaviour) and 5 (real latency), ADR-012 with the owner's decisions, and the matching updates to `AGENTS.md`, `docs/PLAN.md` §5.6, this file and `docs/PROGRESS.md`. No production code.
* **Acceptance:** ADR-012 holds the spikes' actual output; every decision in it is reflected where `AGENTS.md` and PLAN previously said otherwise; CI green.

## V2 — Agent Core for Voice
* **Scope (`packages/riverbend_agent`):** `VoiceTurnState` (per call: caller's last words, turn count, per-turn LLM calls, readback status); `VoiceTurnGate` (`BaseLlm` wrapper around the circuit-breaker model: crisis-phrase match before any model call, classifier and Model Armor alongside the model with all output held until they pass, fixed 911/988 reply with no model call, turn cap, LLM-call cap); a `ConfirmationSignal` port the commit gate reads, with text and voice implementations; the spoken-yes matcher (yes word plus polite tail, one re-ask on "uh-huh"/"mm-hmm"); readback-before-verify and voice dates/codes in `instructions/channel/voice.md`. Pure logic stays in `policy/` with no ADK imports.
* **Acceptance:** the Part 1 test suite passes unchanged; the commit gate blocks a voice yes unless it follows an uninterrupted, acknowledged readback; emergency phrases never reach the model; the spoken-yes matcher accepts and rejects the ADR-012 lists.
* **Tests:** unit tests for every `policy/` rule; `run_live` component tests with fake STT/TTS and the scripted LLM (spike 4 scenarios A, C, D, E as regression tests).

## V2.5 — Spike 6: Remaining Unknowns
* **Scope:** extend spike 5 to log per-turn errors and `429`s separately and find the cause of the Flash-Lite end-to-end timeouts; run the real `CircuitBreakerLlm` inside `CascadeLive` (Flash-Lite → Flash). Results go into ADR-012. Latency from Cloud Run and audio cost are measured later, in V6 and V7.

## V3 — Voice Pipeline
* **Scope:** the `VoicePipeline` interface and its cascade implementation: `GeminiSTT` (`en-US`), `GeminiTTS`, per-model location settings, clients created once per process; the STT wrapper that holds caller turns during tool calls until the post-tool reply ends (spike 4, F2); the tool-filler pool (per tool kind, synthesised once, random without immediate repeat); silence handling (8 s prompt, 8 s more then close; tool time excluded); call limits (10 min with a warning at 9, per-turn 30 s cap).
* **Acceptance:** with audio mocked, a booking, a reschedule and an insurance question complete end to end through `run_live`; held turns keep history well formed; barge-in, silence and limits behave as specified.

## V4 — Gateway WebSocket Route
* **Scope:** a voice WebSocket route in `conversation-gateway` behind `VOICE_ENABLED` (default off): same-origin cookie, access-code session and Origin check; 16 kHz PCM up, 24 kHz PCM down; a message for the widget's playback acknowledgement; its own ADK session per call; session-lock lease renewed while the call is open; at most 4 calls per instance; 3 calls and 20 audio minutes per browser session per day; no audio stored; PII-safe logs and OTel attributes.
* **Acceptance:** text chat endpoints and tests are unchanged; the route refuses without a valid session or when disabled; limits and lease renewal are tested.
* **Tests:** WebSocket contract tests; component tests with the fake pipeline.

## V5 — Widget Microphone
* **Scope:** a microphone button in the Lit widget (getUserMedia with echo cancellation, 16 kHz capture, 24 kHz playback), barge-in by stopping playback on caller speech, the playback acknowledgement for readbacks, live captions from transcripts, busy and error states, and WCAG 2.2 AA for the new controls.
* **Acceptance:** text chat works unchanged; Vitest and Playwright cover the voice states with a fake audio stream.

## V6 — Config and Terraform
* **Scope:** voice settings in config and Terraform (`VOICE_ENABLED`, model and location per stage, limits), Cloud Run settings for WebSockets and concurrency; deploy with owner approval; measure latency from Cloud Run with the spike 5 harness.

## V7 — Voice Release
* **Scope:** the live voice eval (synthetic audio, Vertex, run manually) with results in `test-results/`; `transcripts/voice/` from scripted synthetic calls; `docs/VOICE.md` (architecture, provider choices, latency against the ≤ 2.5 s p50 / ≤ 4 s p95 target, known limitations, out of scope: telephony and non-English); the owner's 3–5 minute demo recording linked from the README; audio cost from billing.
* **Acceptance:** every Part 2 deliverable in the brief maps to a file; CI green on `main`.
