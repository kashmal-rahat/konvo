# Riverbend Scheduling Assistant — Part 1 Milestones

Each milestone is sized for **one fresh implementation session**. Milestones follow `docs/PLAN.md` (Revision 3) with one standing override from the product owner:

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
                │              ├── M8 (Lit Chat Widget + WCAG 2.2 AA + Playwright E2E)   ─┐
                │              ├── M9 (GCP/ADK Spikes + Live Evals + CI WIF Eval Gate)   ├─ independent
                │              └── M10 (Single-Project Terraform + Security + OTel/SLOs) ─┘
                │                   └── M11 (Deploy Pipeline, k6 Load, Transcripts, Docs, Release)
```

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
  * Pure HMAC signing/verification for opaque `slot_id` (`{type, start, exp, for_appointment_id | null}`) and `X-Appointment-Token` (15-min TTL, appointment-scoped), plus Crockford base32 CSPRNG 8-char `CodeGenerator`.
  * Insurance matcher: normalized exact/alias table + explicit `ambiguous` handling (`"Blue Cross"`, `"Medicare Advantage"`, bare `"Medicaid"`) + `not_accepted` fallback (never guesses).
  * `ports/` (`AppointmentRepository`, `Clock`, `CodeGenerator`, `ClinicCatalog` Protocols), `application/` use cases (`BookAppointment`, `RescheduleAppointment`, `CancelAppointment`, `ConfirmAppointment`, `ReplaceAppointment`, `FindAvailability`, `SearchAppointments`, `CheckInsurance`, `GetClinicInfo`, `CreateHandoff`), `SeedFileClinicCatalog`, and `InMemoryAppointmentRepository`.
  * *Standards:* Hexagonal Architecture (Ports & Adapters), RFC 3339 timestamps with offset, OWASP ASVS 5.0 Level 2 input validation & cryptographic token binding.
* **Files / modules touched:** `services/scheduling_api/src/scheduling_api/{domain,ports,application}/`, `services/scheduling_api/src/scheduling_api/adapters/{catalog,persistence/in_memory.py}`, `services/scheduling_api/tests/unit/`.
* **Dependencies:** M1.
* **Acceptance criteria:**
  * `domain/` has zero I/O, zero FastAPI/SQLAlchemy imports (verified by `import-linter`), and zero stray `datetime.now()` calls (injected `Clock` only).
  * Distinct error codes for `slot_in_past` vs `insufficient_lead_time`, `outside_office_hours`, `clinic_closed`, `type_change_not_allowed`, `slot_scope_mismatch`, `slot_unavailable`, `patient_conflict`, `invalid_state`, `verification_failed`.
  * DST spring-forward (`2027-03-14`) and fall-back (`2027-11-07`), Thursday 19:00, Saturday 09:00–13:00, `2026-12-25`, and `2027-01-01` are explicitly verified.
* **Tests that must pass:**
  * Layer 1 unit tests + Hypothesis property tests (every slot inside office hours, on grid, ≥ `now + MIN_LEAD`, non-overlapping with bookings; union of slots + bookings never double-counts).
  * **100% branch coverage on `scheduling_api/domain/`**.

---

## M3 — Scheduling Persistence & Concurrent Integration Tests

* **Goal:** Prove double-booking prevention, immutable appointment types, atomic replacement, idempotency, and verification lockouts against real PostgreSQL 17.
* **Scope:**
  * Async SQLAlchemy 2 models + `SqlAlchemyAppointmentRepository` + async engine factory supporting Cloud SQL Python Connector (`enable_iam_auth=True`, `ip_type=PRIVATE`, `asyncpg`) in GCP and `DATABASE_URL` locally.
  * Initial Alembic migrations: `CREATE EXTENSION IF NOT EXISTS btree_gist;`, `appointment_types`, `resources` (seeded `"Outpatient Clinic"`), `appointments` (UUID v7, Crockford `confirmation_code`, `EXCLUDE USING gist (resource_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&) WHERE (status <> 'cancelled')`, `CHECK (ends_at > starts_at)`, immutable `type_id` trigger, `version` optimistic concurrency), `appointment_events` (append-only), `idempotency_keys`, `verification_attempts` (5 failures/target/hr, 20 failures/client/hr → 15-min lockout), `handoff_requests`.
  * Atomic `ReplaceAppointment` transaction (cancels original, inserts new row using freed slot, rolls back cleanly on conflict).
  * Add `integration` job in `.github/workflows/ci.yml`.
  * *Standards:* ACID transactional integrity, HIPAA Security Rule audit controls (45 CFR §164.312(b)), OWASP ASVS 5.0 Level 2 brute-force protection.
* **Files / modules touched:** `services/scheduling_api/src/scheduling_api/adapters/persistence/`, `services/scheduling_api/alembic/`, `services/scheduling_api/tests/integration/`, `.github/workflows/ci.yml`.
* **Dependencies:** M2.
* **Acceptance criteria:**
  * Migrations upgrade and downgrade cleanly on fresh Postgres 17.
  * Database rejects double-bookings and `type_id` updates even when bypassing application logic.
  * Server-side `verification_attempts` lockout triggers `429 verification_locked` across distinct sessions.
* **Tests that must pass:**
  * Layer 3 Testcontainers Postgres 17 suite: N-way parallel booking race on one slot produces **exactly one success and N−1 `slot_unavailable` conflicts**; immutable-type trigger test; atomic `:replace` overlapping original time + rollback test; idempotency replay; `If-Match` lost-update test; lockout window test.

---

## M4 — Scheduling HTTP API, OpenAPI Spec & Contract Fuzzing

* **Goal:** Expose the complete, self-protecting `/v1` HTTP API with RFC 9457 errors, OpenAPI 3.1 spec, and Schemathesis contract tests.
* **Scope:**
  * FastAPI routers under `/v1`: `GET /appointment-types`, `GET /availability` (with `for_appointment_id` + `X-Appointment-Token` check), `POST /appointments`, `GET /appointments/{id}`, `POST /appointments:search` (by `code` returning any status/past, or `name+dob` returning upcoming + optional `include_recent`), `PATCH /appointments/{id}`, `POST /appointments/{id}:cancel`, `POST /appointments/{id}:confirm`, `POST /appointments/{id}:replace`, `GET /insurance`, `GET /clinic-info`, `POST /handoffs`, `GET /healthz`, `GET /readyz`.
  * Enforce `X-Appointment-Token`, `If-Match` / `ETag`, `Idempotency-Key` on all mutating routes, RFC 9457 `application/problem+json` error mapper, PII-scrubbing `structlog`, W3C `traceparent` / OpenTelemetry FastAPI instrumentation, and `CLINIC_CLOCK_OVERRIDE` (test/eval only).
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
  * Unit tests (`pytest` + `respx`) covering every tool, error mapping, client retry/timeout/idempotency behavior, `PendingAction` hashing/expiry, and `InstructionProvider` 21-day calendar generation (including DST boundaries).

---

## M6 — Agent Guardrails, Screening, Resilience & Deterministic Orchestration Tests

* **Goal:** Enforce every safety, security, and business guardrail deterministically in code and prove them without network calls using `ScriptedLlm`.
* **Scope:**
  * Pure `policy/` module (**zero ADK imports**, verified by `import-linter`):
    * `screen_user_input`: two-tier emergency screen (unambiguous acute phrases short-circuit immediately with clinically reviewed 911/988 text; ambiguous terms like `"chest pain"`/`"stroke"` go to `gemini-3.5-flash-lite` to separate acute vs history, failing **closed** to 911 on classifier error/timeout; non-lexicon turns screen medical-advice intent and fail open).
    * Model Armor client adapter running in parallel with classifier via `asyncio.gather` (600 ms budget each; skipped on structured button events; Model Armor timeout fails open + emits metric).
    * `check_verified`, `check_commit_allowed` (pending hash/expiry + strict affirmation matcher rejecting `"yes, but..."`), `post_turn_time_detector` (non-blocking metric, ignoring office hours, verified appointment times, and relative durations), turn/LLM-call abuse caps (40 turns/session, 8 LLM calls/turn).
  * Thin `adk_callbacks/`: `before_model`, `before_tool`, `on_tool_error`, `audit` calling `policy/`.
  * Model circuit breaker (`5` consecutive errors/timeouts in `60 s` → `AGENT_FALLBACK_MODEL` for `2 min` → half-open) and per-turn timeout budgets (8 s first token, 30 s whole turn).
  * *Standards:* OWASP Top 10 for LLM Applications 2025 (LLM01, LLM02, LLM05, LLM06, LLM10), NIST AI RMF defense-in-depth.
* **Files / modules touched:** `packages/riverbend_agent/src/riverbend_agent/{policy/,adk_callbacks/,resilience.py}`, `packages/riverbend_agent/tests/policy/`, `packages/riverbend_agent/tests/orchestration/`.
* **Dependencies:** M5.
* **Acceptance criteria:**
  * `policy/` has zero ADK imports and is directly callable by Part 2 voice hooks (`LiveEgress` / transcript handler).
  * Every brief rule is deterministically enforced regardless of LLM output.
* **Tests that must pass:**
  * Layer 5 policy/guardrail unit tests achieving **≥ 90% branch coverage on `riverbend_agent`** (including acute vs historical emergency cases, fail-closed/fail-open timeout tests, strict affirmation vs `"yes, but..."`, circuit breaker transitions, post-turn time detector exclusions).
  * Layer 6 deterministic orchestration tests (`ScriptedLlm` custom `BaseLlm` + ADK `Runner` + in-memory API): blocked unconfirmed commit, blocked unverified cancel/reschedule/confirm/replace, type-change rejection + `:replace` flow, emergency short-circuit, scoped-slot enforcement.

---

## M7 — Conversation Gateway: Sessions, Row-Lease Locking, SSE & Direct Button Commits

* **Goal:** Build the public web-channel gateway hosting the ADK `Runner` with HIPAA-ready session controls, cross-instance concurrency safety, SSE streaming, and PII-safe observability.
* **Scope:**
  * FastAPI service in `services/conversation_gateway/`:
    * `POST /v1/chat/sessions`: anonymous session via `HttpOnly; Secure; SameSite=Lax; __Host-` signed session cookie (no `Max-Age`), Origin CSRF check, strict CORS allowlist, reCAPTCHA Enterprise verification hook (stubbed locally).
    * 15-minute server-side sliding idle timeout (HIPAA 45 CFR §164.312(a)(2)(iii)); `POST /v1/chat/sessions/current:end`; `GET /v1/chat/sessions/current/history` (active sessions only; masks DOB and all but last 4 chars of confirmation codes).
    * `POST /v1/chat/sessions/current/messages`: SSE (`token`, `slots`, `pending_action`, `handoff`, `done`, `error`). Emits `slots` cards directly from `find_available_slots` tool output.
    * **Direct button commits (`confirm`/`decline`):** executed directly in gateway with **zero LLM call and zero synthetic `functionCall`** — calls `check_commit_allowed` + API, updates state via ADK `state_delta` (`last_action_outcome`), streams deterministic outcome card/message, appends text-only `user` (`[pressed Confirm]`) + `model` events.
    * **Row-based session lease lock** in `agent_sessions`: Alembic migration for `session_locks(session_id text PK, owner_id uuid, expires_at timestamptz)`, atomic `INSERT ... ON CONFLICT ... WHERE expires_at < now() RETURNING owner_id` (45 s TTL, 200 ms retry / 2 s timeout → `409 turn_in_progress`), owner-checked `DELETE` in `finally`, zero open transactions across LLM streams.
    * `DatabaseSessionService(db_engine=...)` using Cloud SQL Python Connector (`enable_iam_auth=True`) in GCP and `DATABASE_URL` locally; 30-day session purge job entry point.
    * Degraded-mode fallback (both models or API down → static clinic catalog FAQ + phone/hours banner).
    * PII-scrubbing `structlog` processor + OpenTelemetry setup (`ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`, span-attribute allow-list processor).
    * Distroless non-root `services/conversation_gateway/Dockerfile`.
  * *Standards:* HIPAA Security Rule (45 CFR §164.312(a)(2)(iii), (b), (e)), OWASP ASVS 5.0 Level 2 (Session Management, CSRF/CORS), OpenTelemetry GenAI Semantic Conventions.
* **Files / modules touched:** `services/conversation_gateway/`, `docker-compose.yml`.
* **Dependencies:** M4, M6.
* **Acceptance criteria:**
  * Concurrent requests for the same session across two gateway instances serialize cleanly; expired crash leases recover automatically.
  * Button confirms make zero LLM calls and write zero `functionCall` events.
  * Idle-expired or ended sessions cannot read `/history` or send messages.
  * Logs and OTel spans contain zero patient names, DOBs, confirmation codes, or message content.
* **Tests that must pass:**
  * Gateway component tests + Testcontainers Postgres 17 tests (cross-instance lease contention + crash TTL expiry, idle timeout, masked history, direct button commit verifying zero model calls and zero `functionCall` events, PII-redaction assertions on logs and captured OTel spans).

---

## M8 — Embeddable Lit Chat Widget, Accessibility & Playwright E2E *(Independent of M9, M10)*

* **Goal:** Build the embeddable, accessible Lit web component and prove full-stack browser flows end-to-end.
* **Scope:**
  * `web/chat-widget/`: TypeScript, Lit (Shadow DOM isolation), Vite build producing embeddable bundle.
  * `fetch()` SSE consumer (`credentials: "include"`) handling `token`, `slots`, `pending_action`, `handoff`, `done`, `error` events.
  * Interactive UI: selectable slot cards built from `slots` event (never scraped from prose), accessible readback card with **Confirm** and **Change** buttons, **End chat** button, degraded-mode banner, `409 turn_in_progress` absorption.
  * WCAG 2.2 AA compliance: keyboard-only navigation, focus management, ARIA live regions, contrast, CSP compliance (no inline scripts/eval).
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

## M9 — Phase 0 Live Verifications, Evaluation Suite & CI Eval Gate *(Independent of M8, M10)*

* **Goal:** Verify live GCP/ADK assumptions against the single GCP project, run the model bake-off, and establish the full ~60-case ADK live evaluation suite and CI gate.
* **Scope:**
  * Execute Phase 0 spikes against the single GCP project and record results in `docs/adr/ADR-001`–`ADR-008`:
    1. `gemini-4-hydrogen` vs `gemini-3.8-flash` 3-run eval bake-off on `GOOGLE_CLOUD_LOCATION=us`.
    2. Text-only history coherence on Hydrogen after a gateway button commit.
    3. `CascadeLive` (`@experimental`) prototype under both `run_async` and `run_live` (callback firing + `policy/` hooks + `LiveEgress` + time-to-first-audio), isolated behind `VoicePipeline` interface.
    4. `DatabaseSessionService(db_engine=...)` + Cloud SQL Python Connector (`asyncpg` + `enable_iam_auth=True`) verification (or switch to Auth Proxy sidecar fallback).
    5. Gen AI evals service auth (`safety_v1`, `multi_turn_*`) over WIF with `GOOGLE_CLOUD_LOCATION=us` (set separate eval location if required).
    6. Document BAA / ZDR (`cacheConfig` `EPHEMERAL`) verification checklist status.
  * Build `evals/` (~60 cases across `booking`, `cancel`, `reschedule`, `confirm`, `insurance`, `faq`, `refusals`, `edge_cases`, including all seed edge cases: `2027-01-01`, Thu 19:00, Sat 09:00–13:00, new-patient 30-min arrival FAQ, bare `"Medicaid"`, cancelled confirmation code lookup, `"chest pain ER follow-up"` false-positive check, `:replace`, `"yes, but..."`, prompt injection).
  * Configure `evals/test_config.json` (`judge_model_options` with `EVAL_JUDGE_MODEL`, `match_type: IN_ORDER`) and `evals/gate.py` (push: `num_runs=1` sharded via `pytest-xdist`, 100% pass on `safety`-tagged cases + ≥ 95% per-metric pass rate on quality cases; `main`/nightly: `num_runs=5` + `pass^k` reporter).
  * Wire `evals-live` in `.github/workflows/ci.yml` (WIF SA scoped to `roles/aiplatform.user` in the single GCP project) and create `.github/workflows/nightly.yml`.
  * *Standards:* ADK `AgentEvaluator` (`pytest`-native), reproducible frozen-clock evals (`2026-12-01T09:00-07:00`).
* **Files / modules touched:** `evals/`, `docs/EVALS.md`, `docs/adr/`, `.github/workflows/ci.yml`, `.github/workflows/nightly.yml`.
* **Dependencies:** M6, M7.
* **Acceptance criteria:**
  * All Phase 0 spike questions resolved and documented in ADRs.
  * Push eval gate passes within ~8 min; `main`/nightly `num_runs=5` meets all metric thresholds with `pass^5 = 1.0` on safety rubrics.
  * Local `make test` skips live evals gracefully with a clear message when GCP credentials are absent.
* **Tests that must pass:**
  * Layer 7 ADK `AgentEvaluator` live suite + `evals/gate.py` unit tests.

---

## M10 — Single-Project GCP Infrastructure (Terraform), Security Hardening & Observability *(Independent of M8, M9)*

* **Goal:** Provision the complete HIPAA-ready GCP footprint in the **single GCP project** with zero hard-coded project values and zero multi-environment duplication.
* **Scope:**
  * Single Terraform root in `infra/terraform/` (no `envs/dev|staging|prod` split; parameterized via `variables.tf` and gitignored `terraform.tfvars` + `terraform.tfvars.example`; versioned GCS remote state):
    * `modules/network`: VPC, subnet for Direct VPC egress, Private Service Connect endpoints for `aiplatform.us.rep.googleapis.com` and `modelarmor.<gcp_region>.rep.googleapis.com`.
    * `modules/vpc-sc`: VPC Service Controls perimeter enclosing the project and verifying PSC reachability.
    * `modules/sql`: Cloud SQL PostgreSQL 17 (private IP only, IAM auth, CMEK, HA, PITR, automated backups, deletion protection, databases `scheduling` and `agent_sessions`, 30-day session retention Cloud Run Job / Cloud Scheduler).
    * `modules/iam`: least-privilege SAs for `scheduling-api`, `conversation-gateway`, CI deploy, CI evals (`roles/aiplatform.user` only), and GitHub OIDC WIF pool.
    * `modules/run-service`: Cloud Run services (`scheduling-api` internal-only invocable only by gateway SA; `conversation-gateway` behind External HTTPS LB), Secret Manager mounts, OTel env vars (`ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`), Direct VPC egress.
    * `modules/lb-armor`: External HTTPS LB (same-site hospital hostname), Cloud Armor WAF + rate limits, GCS + Cloud CDN for widget bundle.
    * `modules/monitoring`: Cloud Trace / Logging (CMEK bucket, Data Access Audit Logs for Cloud SQL & Secret Manager), Cloud Monitoring dashboards, burn-rate SLO alerts (API 99.9%, turn 99.5%, p95 TTFT < 2.5 s, p95 API < 300 ms), operational alerts (handoff spike, emergency short-circuit info alert, circuit breaker open, verification lockout spike).
    * Project-level `cacheConfig` (`retentionConfig.retentionType = "EPHEMERAL"`) managed script + drift check in `nightly.yml`.
  * *Standards:* HIPAA Security Rule (45 CFR §164.312), CIS Google Cloud Benchmark, Google Cloud VPC-SC + PSC best practices, SRE burn-rate SLO alerting.
* **Files / modules touched:** `infra/terraform/`, `.github/workflows/ci.yml` (`terraform fmt`/`validate`/Checkov or Trivy config scan), `.github/workflows/nightly.yml` (drift check).
* **Dependencies:** M4, M7.
* **Acceptance criteria:**
  * Zero hard-coded project IDs, domains, or environment names anywhere in `infra/terraform/`.
  * `terraform fmt -check`, `terraform validate`, IaC security scan, and `terraform plan` succeed cleanly against the single GCP project.
  * PSC reachability to Gemini (`us`) and Model Armor (`<gcp_region>`) verified from Cloud Run inside VPC-SC.
* **Tests that must pass:**
  * `terraform fmt -check`, `terraform validate`, Trivy IaC misconfiguration scan, live smoke healthcheck (`/healthz`, `/readyz`, PSC + Model Armor connectivity) after apply.

---

## M11 — Single-Project Deployment Pipeline, Load Testing, Transcripts & Release Documentation

* **Goal:** Deliver the automated single-project deployment workflow, load verification, synthetic transcripts, complete documentation suite, and committed `test-results/`.
* **Scope:**
  * `.github/workflows/deploy.yml`: buildx distroless images → Artifact Registry → deploy by **digest** with `syft` SBOM + SLSA v1 Build L3 `actions/attest-build-provenance` → single-project Cloud Run traffic rollout (canary 10% → 50% → 100% with automatic rollback on SLO breach; no multi-environment promotion).
  * Layer 9 `k6` load tests (`tests/load/`) proving booking contention handling and latency SLOs (p95 API < 300 ms, p95 TTFT < 2.5 s).
  * Transcript generator script (`scripts/generate_transcripts.py`) + ≥ 10 synthetic Markdown conversations in `transcripts/` (all 6 core flows + emergency, medical advice, type-change `:replace`, failed verification) run against the real stack with frozen clock.
  * Complete all required and production docs: `README.md` (overview, prerequisites, setup, one command to run `make up`, one command to test `make test`, `.env.example` guide), `docs/ARCHITECTURE.md`, `docs/ASSUMPTIONS.md`, `docs/SECURITY.md` (OWASP LLM Top 10 2025 mapping), `docs/THREAT_MODEL.md` (STRIDE), `docs/RUNBOOK.md`.
  * Produce and commit `test-results/` (`junit/*.xml`, `coverage/coverage.xml` + `summary.md`, `evals/*.json` + `summary.md`) from the containerised `make test` command.
  * *Standards:* SLSA v1 Build L3, STRIDE, OWASP Top 10 for LLM Applications 2025, MADR, full brief deliverable checklist.
* **Files / modules touched:** `.github/workflows/deploy.yml`, `tests/load/`, `scripts/generate_transcripts.py`, `transcripts/`, `test-results/`, `README.md`, `docs/{ARCHITECTURE,ASSUMPTIONS,SECURITY,THREAT_MODEL,RUNBOOK}.md`.
* **Dependencies:** M8, M9, M10.
* **Acceptance criteria:**
  * Every item in the brief's Documentation, Testing, and Mock API checklists is satisfied and verified.
  * `make up` and `make test` work cleanly from a fresh checkout.
  * `k6` load test meets all SLOs; `deploy.yml` deploys by digest to the single GCP project.
  * CI on the final commit is completely green and matches committed `test-results/`.
* **Tests that must pass:**
  * Full `make test` (Layers 1–8) + Layer 9 `k6` load test + `deploy.yml` dry-run/staging-free single-project rollout smoke test.

