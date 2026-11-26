# Riverbend Scheduling Assistant — Build Progress

Update this file at the end of every milestone session before committing.

## Milestone Status

| ID | Milestone | Status | Commit | Date |
|---|---|---|---|---|
| M1 | Repo skeleton, seed data, shared contracts & CI | Complete | `f780048` | 2026-11-26 |
| M2 | Scheduling domain core & property tests | Complete | — | 2026-11-26 |
| M3 | Scheduling persistence & concurrent integration tests | Pending | — | — |
| M4 | Scheduling HTTP API, OpenAPI & contract fuzzing | Pending | — | — |
| M5 | Agent core: API client, typed state, instructions & tools | Pending | — | — |
| M6 | Agent guardrails, screening, resilience & `ScriptedLlm` tests | Pending | — | — |
| M7 | Conversation gateway: sessions, lease lock, SSE & button commits | Pending | — | — |
| M8 | Embeddable Lit chat widget, WCAG 2.2 AA & Playwright E2E | Pending | — | — |
| M9 | Phase 0 live verifications, eval suite & CI WIF eval gate | Pending | — | — |
| M10 | Single-project GCP infrastructure (Terraform), security & OTel/SLOs | Pending | — | — |
| M11 | Single-project deploy pipeline, k6 load tests, transcripts & release docs | Pending | — | — |

## Decisions Made During Build

* **2026-11-26 (Pre-build):** Single environment and single GCP project across all infrastructure, config, CI/CD, live evals, and deployment (supersedes multi-environment / separate eval-project references in `docs/PLAN.md`). Keep all project-specific values in config/variables.
* **2026-11-26 (M1):** Pinned `google-adk==2.15.1` on Python `3.13` in hash-locked `uv.lock` with virtual workspace root (`packages/*`, `services/*`).
* **2026-11-26 (M1):** Configured `import-linter` with `include_external_packages = true` forbidding top-level `google` (covering `google.adk`, `google.genai`, `google.cloud`) from `riverbend_agent.policy` and enforcing hexagonal layering plus pure `scheduling_api.domain` and `riverbend_contracts`.
* **2026-11-26 (M1):** Pinned all GitHub Actions in `.github/workflows/ci.yml` by full 40-char commit SHA (verified via GitHub API) and verified `actionlint` v1.7.12 binary via SHA-256 checksum; scoped `security-events: write` exclusively to the CodeQL job.
* **2026-11-26 (M1):** Modeled shared DTOs in `riverbend_contracts` with `extra="forbid"`, RFC 9457 `ProblemDetail` (`urn:riverbend:problem:{code}`), timezone-aware `AwareDatetime`, and `RescheduleAppointmentRequest` omitting `type_id`. Aligned `ErrorCode` (`verification_expired`, `idempotency_in_progress`, `idempotency_key_reused`) and `.env.example` (`APP_ENV`, `LLM_MODE`, `HASH_HMAC_KEY`, `CLIENT_IP_MODE`, `WIDGET_DIST_DIR`) with `docs/PLAN.md` Revision 4.
* **2026-11-26 (Pre-M2 design review):** Applied 15 approved review refinements to `docs/PLAN.md`, `docs/MILESTONES.md`, and `AGENTS.md`:
  * Confirmed `N=1` clinic resource capacity (~36 visits/day) for v1 with product owner.
  * Bare `"BCBS"` and `"Blue Cross"` both `ambiguous`; only `"Anthem"` / `"Anthem BCBS"` accepted.
  * Distinct `403 verification_expired` (never increments lockout) + mid-conversation re-verification recovery; retry confirmation-code generation via `SAVEPOINT` on unique collision.
  * Lockout keyed on `hash(normalised_name)` / `hash(code)` + gateway-forwarded `X-Client-Ip-Hash`; `idempotency_keys` scoped to `(caller, route, key)` with `request_hash` check, storing only `{appointment_id, http_status, event_type}` and re-hydrating DTO + fresh token on replay.
  * Screening (`screen_user_input` + Model Armor) runs once per user turn in `before_agent_callback` (not `before_model_callback`); hard 30 s turn cancel (`asyncio.timeout(30)`) + button confirm/decline acquires the same 45 s session lease; circuit breaker documented as per-instance.
  * Moved the 3 architecture-sensitive spikes (Hydrogen text-only history, Cloud SQL Connector IAM + `DatabaseSessionService(db_engine=...)`, `CascadeLive` callbacks) earlier into M7 before gateway implementation.
  * Push eval gate allows 1 recorded retry per failed `safety`-tagged live case; offline `LLM_MODE=stub` exposed via `make up` / `make test`; clinical sign-off on 911/988 wording gated at M11; widget adds Copy confirmation code button + End chat reminder; single-project risks and out-of-scope staff tooling recorded for M11 docs.
* **2026-11-26 (Pre-M2 design review, round 2):** Applied all 8 follow-up hardening fixes across `docs/PLAN.md`, `docs/MILESTONES.md`, and `AGENTS.md`:
  * Removed automatic stub-LLM fallback: `LLM_MODE=stub` is explicit-only in `APP_ENV=local` (`make up`/`make test`); outside local, gateway refuses to start (and fails `/readyz`) if `LLM_MODE=stub` or model credentials are missing.
  * Shielded commit writes (`commit_pending_action` and button commit) from the 30 s turn cancel via `asyncio.shield` + 5 s grace deadline, reconciling ambiguous outcomes via `Idempotency-Key` before updating state (never falsely reporting failure).
  * Scoped `idempotency_keys` to `(caller, session_ref_hash, route, key)` with HMAC `request_hash`, `409 idempotency_in_progress` for concurrent in-flight keys, current-state + fresh-token replay on success, and stored `problem_code` replay on deterministic failures.
  * Upgraded `target_key_hash`, `client_key_hash`, `session_ref_hash`, and `request_hash` to HMAC-SHA256 using `HASH_HMAC_KEY` from Secret Manager; specified GCP External LB `X-Forwarded-For` second-to-last IP extraction (IPv4 `/24`, IPv6 `/64`).
  * Made the 3 pre-gateway spikes mandatory before finishing M7 gateway internals (pause/log blocker in `PROGRESS.md` if credentials are absent; ADR notes why `CascadeLive` spike after M6 is safe via ADK-free `policy/`).
  * Removed leftover multi-environment text from `docs/PLAN.md` (§3.5, §3.7, §10, §11, §12) and updated M9 retry wording to "one recorded retry on any failed safety-tagged case".
* **2026-11-26 (Pre-M2 design review, round 3):** Applied all 6 final plan-hardening updates across `docs/PLAN.md` (bumped to Revision 4, removed dead `docs/review.md` reference), `docs/MILESTONES.md`, and `AGENTS.md`:
  * Added 10 s `in_progress` lease on `idempotency_keys` (takeover after crash), delete `in_progress` row on 5xx/unhandled errors (preventing wedged keys), and gateway recovery retry waiting/retrying on `409 idempotency_in_progress` within the 5 s grace window.
  * Derived separate domain-separated HMAC-SHA256 subkeys from `HASH_HMAC_KEY` per purpose (`lockout_name`, `lockout_code`, `client_ip`, `session_ref`, `request_hash`), and noted key-rotation impact in M11 `RUNBOOK.md`.
  * Hardened stub-LLM guard: `APP_ENV` defaults to non-local (`production`) in code, and `LLM_MODE=stub` is unconditionally refused whenever `K_SERVICE` (Cloud Run) is set.
  * Added M10 post-apply External LB `X-Forwarded-For` IP extraction smoke test against a known client IP.
* **2026-11-26 (Pre-M2 final scope update):** Simplified v1 cloud infrastructure and added testable hardening flags across `docs/PLAN.md`, `docs/MILESTONES.md`, and `AGENTS.md`:
  * **Removed CMEK:** Cloud SQL and Cloud Logging use Google default AES-256 encryption at rest (satisfies HIPAA encryption at rest; adding CMEK later on Cloud SQL requires a new instance).
  * **Dropped External HTTPS LB + Cloud Armor + Cloud CDN from v1 Terraform:** `conversation-gateway` serves the widget and demo page from the same `*.run.app` origin (`WIDGET_DIST_DIR`), protected by Cloud Run `max-instances`, Gemini consumer quota cap, billing budget alert, and in-app per-IP (per-instance) + per-session rate limits. `CLIENT_IP_MODE` defaults to `direct_cloud_run` (rightmost `X-Forwarded-For` entry) and supports `external_lb` (second-to-last) for future LB adoption.
  * **Dropped VPC-SC + PSC from v1 Terraform:** Requires a GCP Organization (not present). Cloud Run uses Direct VPC egress with `PRIVATE_RANGES_ONLY` so private-IP Cloud SQL routes through the VPC while standard Google API endpoints (`aiplatform.us.rep.googleapis.com`, `modelarmor.<region>.rep.googleapis.com`) work without PSC.
  * **Kept `enable_sql_ha` and `enable_recaptcha` as Terraform flags (default `false`):** `enable_sql_ha` toggles single-zone `db-g1-small` ↔ Regional HA `db-custom-1-3840` (PITR/backups always on); `enable_recaptcha` toggles reCAPTCHA Enterprise session scoring. Both are planned with `true` in CI to prevent rot, tested live once in M10 and disabled afterward, and documented alongside the dropped enterprise upgrades in M11's `docs/ARCHITECTURE.md` ("Production hardening" section).
* **2026-11-26 (Pre-M2 M10 infra review):** Verified against current Cloud Run & Cloud SQL docs and updated `docs/PLAN.md`, `docs/MILESTONES.md`, and `AGENTS.md`:
  * **Gateway → internal `scheduling-api`:** Kept Direct VPC egress at `PRIVATE_RANGES_ONLY` (on a `/26`+ subnet with Private Google Access) and added a **Cloud DNS private zone for `run.app`** → `private.googleapis.com` (`199.36.153.8/30`). Rejected `ALL_TRAFFIC` + PGA because PGA does not support `*.rep.googleapis.com` endpoints (`aiplatform.us.rep.googleapis.com`, `modelarmor.<region>.rep.googleapis.com`) without PSC/NAT. Added mandatory M10 smoke test proving gateway reaches `scheduling-api` while external callers are refused.
  * **Cloud SQL edition:** Explicitly set `edition = "ENTERPRISE"` (PostgreSQL 17 defaults to `ENTERPRISE_PLUS`, which has no shared-core or `db-custom-*` tiers) so `db-g1-small` and `db-custom-1-3840` (HA) both work in-place; documented no SLA on shared-core and stop-instance-when-idle procedure in M11 `RUNBOOK.md`.
  * **SLO targets:** Parameterized burn-rate SLO alerts by `enable_sql_ha` — **99.0% API / 99.0% turn** demo targets in v1 (`false`), **99.9% API / 99.5% turn** production targets when `enable_sql_ha=true`.
  * **Direct Cloud Run client IP:** Confirmed rightmost `X-Forwarded-For` entry is unspoofable on direct `*.run.app` and made the M10 known-client-IP smoke test mandatory.

* **2026-11-26 (M1 review remediation):** Applied M1 review fixes:
  * Added 3 inter-service `import-linter` contracts (`riverbend_agent`/`conversation_gateway` ↛ `scheduling_api`, `riverbend_agent` ↛ `conversation_gateway`, `scheduling_api` ↛ `riverbend_agent`/`conversation_gateway`; verified with an injected import).
  * Switched CI and `Makefile` to `uv sync --locked` / `UV_LOCKED=1` + `uv lock --check`; hardened `.github/workflows/ci.yml` (`persist-credentials: false`, `timeout-minutes`, `-m "not integration and not eval"` in `unit` job); migrated `gitleaks` to v8.30 `gitleaks git` / `gitleaks dir` subcommands; bound `docker-compose.yml` Postgres to `127.0.0.1` and pinned `postgres:17-alpine` by verified OCI manifest index digest.
  * Hardened `riverbend_contracts`: `hide_input_in_errors=True` and `repr=False` on PII/token fields; RFC 9457 `extra="ignore"` and relative `/problems/{code}` type URI; `validation_alias` on seed fields for pure snake_case API serialization; `date`/`time`/`ZoneInfo` validation in `clinic.py`; shared 8-char Crockford base32 pattern with normalization; `PendingActionType` enum; structural `Discriminator` on `ChatMessageRequest` preserving `docs/PLAN.md` §6 wire shapes (`{text}` / `{event, pending_action_id}`).
  * Enabled `relative_files = true` in coverage config and `--import-mode=importlib` in pytest `addopts`; documented `EXPECTED_SEED_SHA256` provenance (`3fb8be4`).
* **2026-11-26 (M2):** Built pure `scheduling_api/domain/` core, hexagonal `ports/` Protocols (`AppointmentRepository` async-first for M3/M4, `Clock`, `CodeGenerator`, `ClinicCatalog`), all application use cases, `SeedFileClinicCatalog`, `SystemClock`/`FixedClock`, and `InMemoryAppointmentRepository` (`N=1` `"Outpatient Clinic"` resource, deterministic UUIDv7 `01930000-0000-7000-8000-000000000001`).
  * Implemented UTC-anchored 15-min grid availability & validation across `America/Denver` DST transitions (`2027-03-14` spring-forward and `2027-11-07` fall-back), deterministic time-spread + `preferred_time` cursor pagination, domain-separated HMAC-SHA256 `SlotTokenSigner` (`slot:v1:`) & `AppointmentTokenSigner` (`appt:v1:`) returning distinct `verification_expired` vs `verification_failed`, RFC 9562 UUIDv7 anchored to injected `Clock`, Crockford Base32 CSPRNG codes with 5× collision retry, and never-guessing insurance matching (bare `"BCBS"`, `"Blue Cross"`, `"Medicaid"`, `"Medicare Advantage"` -> `ambiguous`).
  * Added `hypothesis` + `pytest-asyncio` to dev dependencies, Ruff `TID251` (`banned-api`) forbidding direct `datetime.now()`/`date.today()` outside `adapters/clock.py` and tests, and branch-coverage gates in `Makefile` and `.github/workflows/ci.yml` (`100%` on `scheduling_api/domain/`, `>= 90%` on `scheduling_api`; achieved `100%` and `98%`).
* **2026-11-26 (M2 review remediation):** Applied all approved M2 review fixes:
  * Hardened `domain/tokens.py`: reject non-ASCII or `> 1024`-char tokens cleanly before `.encode("ascii")` (avoiding `UnicodeEncodeError`), require strict `type(v) is int and v == 1` (rejecting boolean `true`), and added HMAC-signed query-bound pagination cursors (`cursor:v1:` over `{offset, type_id, date_from, date_to, time_from, time_to, preferred_time, limit, for_appointment_id}`).
  * Updated `domain/insurance.py` and `docs/PLAN.md` §4.5 (approved): switched to order-independent normalized word-set matching, added `"health first colorado medicaid"` and `"anthem blue cross blue shield of colorado"` aliases, and added a deterministic carrier-name (including the Blue Cross/Blue Shield family: `bcbs`, `blue cross`, `blue shield`, `bluecross`, `blueshield`) / `"medicare advantage"` fallback returning `ambiguous` with the carrier's single seed plan before `not_accepted` (plan-name variants like `"Aetna PPO"`, `"Cigna HMO"`, and `"BCBS PPO"` never resolve as `accepted` outright; `"Kaiser"` and `"Tricare"` stay `not_accepted`).
  * Removed all randomness (`secrets`) from `scheduling_api/domain/`: moved `CrockfordCodeGenerator`/`generate_confirmation_code` to `adapters/code_generator.py`, made `domain/normalization.py:generate_uuid7(now, random_bytes)` deterministic, and added `ports/id_generator.py` (`IdGenerator`) + `adapters/id_generator.py` (`Uuid7IdGenerator`).
  * Widened Hypothesis property tests across the full 90-day horizon + explicit `@example` coverage of `2026-12-25`, `2027-01-01`, `2027-03-14`, and `2027-11-07`, asserting every offered slot passes `validate_slot_timing` and `check_conflicts`. Formatted all Python files with `ruff format` and installed `pre-commit` git hooks.

## Known Issues & Open Blockers

* **GCP access before M7:** WIF/ADC access to the single GCP project must be in place before M7 (the three required pre-gateway spikes need live GCP).
* **CodeQL SARIF upload disabled for private repo (M1):** First GitHub Actions CI run passed `lint`, `security-gitleaks`, `security-deps-and-fs` (`pip-audit` + Trivy FS), and `unit`; CodeQL scanned 18/18 Python files cleanly but GitHub rejected SARIF upload because Code Scanning is not enabled on the private repository. Configured `github/codeql-action/analyze` with `upload: false`, `output: sarif-results`, artifact upload, and an explicit zero-findings SARIF gate (switch `upload: true` + `security-events: write` if the repo becomes public or GHAS is enabled).
* **Forward engineering notes (M3–M11):**
  * **M4:** Move HTTP `status_code`/`title` attributes out of `scheduling_api/domain/errors.py` into the `adapters/http` RFC 9457 error mapper so `domain/errors.py` carries zero HTTP metadata.
  * **M5:** Add `>= 90%` branch-coverage gate for `packages/riverbend_agent/src/riverbend_agent/*` once agent code lands.
  * **M9:** Add `pytest-xdist` to dev dependencies so `make test`'s `pytest evals/ -n auto` invocation works when evalsets are added.
  * **M11:** Document `actionlint` and `gitleaks` as local `PATH` prerequisites in `README.md` (not installed by `make setup`).
  * **M11:** Commit container-generated `test-results/` in M11; keep local `test-results/` out of milestone commits until then.

## Next Step

* Start **M3 (Scheduling persistence & concurrent integration tests)** in a fresh session following `AGENTS.md` and `docs/MILESTONES.md`.

