# AGENTS.md — Standing Build Instructions

## 1. Project Overview & Required Reading

**Riverbend Scheduling Assistant** is a production-grade, HIPAA-ready AI outpatient scheduling system for Riverbend General Hospital (an embeddable web chat, and browser voice through the same agent, design in [ADR-012](docs/adr/ADR-012-voice-cascade-spikes.md)) on GCP.

Before starting **any** milestone, read:
1. `docs/requirements/text-chat.md` (**source of truth** — if `docs/history/PLAN.md` and `docs/requirements/text-chat.md` ever disagree on requirements or business rules, `docs/requirements/text-chat.md` wins; stop and ask before changing the design) and `docs/requirements/voice.md` (**source of truth** for the voice requirements)
2. `config/seed/riverbend-seed-data.json` (immutable domain truth — never modify)
3. `docs/history/PLAN.md` (Revision 5, approved architecture and design)
4. `docs/history/MILESTONES.md` (ordered milestone definitions and acceptance criteria)
5. `docs/history/PROGRESS.md` (completed milestones, decisions, known issues, next step)
6. Any relevant `docs/adr/ADR-*.md` or `docs/openapi.yaml` already in the repo
7. `docs/history/voice-plan/` (`README.md` and the current milestone file) for any voice work

### Official Reference Documentation (verify ADK/GCP details here, never from memory)
* ADK Live & Cascade: `https://adk.dev/live/index.md`, `https://adk.dev/live/architectures/index.md`, `https://adk.dev/live/architectures/cascade/index.md`
* ADK Callbacks & Evaluation: `https://adk.dev/callbacks/types-of-callbacks/index.md`, `https://adk.dev/evaluate/index.md`
* Gemini Enterprise Agent Platform: `https://docs.cloud.google.com/gemini-enterprise-agent-platform/release-notes`, `https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/live-api`
* Gemini 4 Model Cards: `https://deepmind.google/models/model-cards/gemini-4-hydrogen/`, `https://deepmind.google/models/model-cards/gemini-4-neon/`

---

## 2. Single Environment & Single GCP Project Rule (Overrides `docs/history/PLAN.md`)

This project has **one environment and one GCP project**.
* All Terraform, config, CI/CD, live evals, and Cloud Run deployments target that **single GCP project**.
* **Do NOT** create `dev`/`staging`/`prod` directories, environment-specific resource name suffixes, multi-stage environment promotion pipelines, or a separate eval GCP project.
* **Never hard-code** project IDs, regions, domains, or service account emails. Pass them via config (`.env`, Cloud Run env vars, Secret Manager, `infra/terraform/variables.tf` + gitignored `terraform.tfvars`).
* Keep least-privilege IAM separation **within** the single project (distinct service accounts for `scheduling-api`, `conversation-gateway`, CI deploy, and CI evals scoped to `roles/aiplatform.user`).
* **Vertex AI only.** Every Gemini call, live voice included, goes through Vertex AI in that project. Never use a Gemini API key or the Gemini Developer API.

---

## 3. Tech Stack & Pinned Versions

| Area | Choice & Version |
|---|---|
| Language & Workspace | Python **3.13**, `uv` workspaces, hash-locked `uv.lock` |
| Web / API | FastAPI, Pydantic v2, `pydantic-settings`, `httpx` |
| Database | Cloud SQL for PostgreSQL **17** (`edition = "ENTERPRISE"`, `btree_gist`), SQLAlchemy 2 (async), `asyncpg`, Alembic, Cloud SQL Python Connector (`enable_iam_auth=True`) |
| Agent Framework | Google ADK (Python) **`2.15.1`** (pinned exact in `uv.lock`; minimum `>= 2.13.0`) |
| Models (all via config) | Primary: `gemini-4-hydrogen` (`thinking_level=LOW`, never `MINIMAL`); Fallback: `gemini-3.8-flash`; Screen: `gemini-3.5-flash-lite`; Eval Judge: `gemini-3.5-flash-lite` (owner decision 2026-11-29; `gemini-4-carbon` returned `429` on every call); Security: Model Armor. Voice (ADR-012): text `gemini-3.5-flash-lite` with `gemini-3.5-flash-lite` retry fallback (owner decision 2026-12-11 after Spike 6), STT `gemini-3.5-transcribe-live` (`en-US`), TTS `gemini-3.8-flash-lite-tts` |
| Frontend | TypeScript, Lit (Shadow DOM), Vite, Vitest, `axe-core`, Playwright |
| Quality & Security | `ruff`, `mypy --strict`, `import-linter`, `pytest`, `hypothesis`, Testcontainers, Schemathesis, `gitleaks`, `pip-audit`, `npm audit`, Trivy, CodeQL, `actionlint` |
| Observability & Infra | `structlog`, OpenTelemetry (Cloud Trace / Monitoring / Logging), Terraform, GitHub Actions (pinned by commit SHA) |

---

## 4. Industry Standards to Follow

Apply and document compliance with:
* **HIPAA Security Rule** (45 CFR §164.312): access control, 15-min automatic logoff, audit controls, integrity, transmission security, no Gemini prompt caching at rest (`cacheConfig` `EPHEMERAL`; Google's in-memory cache, deleted within 24 h, stays on by owner decision 2026-11-29, `disableCache: false`; this is not full zero data retention, ADR-007), BAA-covered GA services only (synthetic data only until BAA is executed).
* **OWASP ASVS 5.0 Level 2** for `scheduling-api` and `conversation-gateway`.
* **OWASP Top 10 for LLM Applications (2025)**: LLM01, LLM02, LLM05, LLM06, LLM10.
* **NIST SSDF (SP 800-218)**; digest-pinned deploys and keyless OIDC WIF in v1. SLSA v1 Build L3 provenance and SBOM are the documented production path (`docs/ARCHITECTURE.md`), not built in v1.
* **STRIDE** threat modeling (the "Security and threat model" section of `docs/ARCHITECTURE.md`).
* **API & Protocol Standards:** OpenAPI 3.1, Google AIP-136 (`:search`, `:cancel`, `:confirm`, `:replace`), RFC 9457 (`application/problem+json`), RFC 3339 timestamps, IETF `Idempotency-Key` draft, W3C Trace Context, OpenTelemetry GenAI Semantic Conventions.
* **Accessibility & Docs:** WCAG 2.2 AA (widget), MADR (`docs/adr/`), Conventional Commits.

---

## 5. Standard Commands

```bash
# Setup
uv sync --frozen
cd web/chat-widget && npm ci

# Run local stack (Postgres 17 + scheduling-api + conversation-gateway + widget)
make up

# Lint, format, architecture boundaries, type check
make lint         # ruff check, ruff format --check, lint-imports, eslint, actionlint
make typecheck    # mypy --strict, tsc --noEmit

# Full test suite (writes test-results/junit, coverage, evals)
make test

# Targeted checks
uv run pytest services/scheduling_api/tests/unit
uv run pytest services/scheduling_api/tests/integration
uv run pytest packages/riverbend_agent/tests
uv run pytest evals/ -n auto --num-runs=1   # requires GCP WIF/ADC credentials

# Fast checks while working (only what you touched)
uv run pytest <path/to/changed/tests_or_package>
cd web/chat-widget && npx vitest related <changed files> --run

# Commit check (unit level, once)
uv run pytest -m "not integration and not eval"
cd web/chat-widget && npx vitest run
make typecheck && make lint
```

### Test levels

Match the depth of checking to the stage of the work. CI (`.github/workflows/ci.yml`) runs the full suite with its coverage gates on every push, so local runs don't need to repeat it.

| Level | When | What to run |
|---|---|---|
| **1. Working** | After each edit | Only the tests for the files you changed (fast checks above). |
| **2. Commit** | Before each commit | The commit check above, once. Skip suites the change can't affect: widget-only changes skip the Python suites and Postgres; Python-only changes skip Vitest and Playwright. Run Playwright only if the change touches widget behaviour, the SSE contract or the gateway's chat endpoints. |
| **3. Full** | Before any deploy, and for the V7 release | `make test` (unit + integration against Postgres + widget Vitest and Playwright), `make security`, the run-twice and coverage-audit rules in §9, then `make lint` last. |

**A voice milestone is done** when Level 2 passes locally and the full CI run on its pull request is green. It doesn't need a local Level 3 run unless it deploys or is the V7 release.

**Safety-critical paths** follow the same rule: they may be pushed to a feature branch after Level 2, but are never merged without green CI. These paths are the commit gate and pending actions (`policy/guards.py`, `pending.py`, the button-commit path), the voice turn gate and turn source (`riverbend_agent/voice/turn_gate.py`, `adk_callbacks/turn_source.py`), redaction (`policy/redaction.py` and its callers), emergency and medical-advice screening, verification and lockout, idempotency, session locking, the access-code gate, and anything that changes an invariant in §7.

Batch related small changes and run one Level 3 check before deploying them together, rather than a full check per commit.

---

## 6. Coding Standards & Conventions

* **Hexagonal layering (`scheduling_api`):** `domain/` has **zero** I/O, FastAPI, or SQLAlchemy imports (`import-linter` enforced). Inject `Clock` everywhere — never call `datetime.now()`.
* **Channel-agnostic agent (`riverbend_agent`):** `policy/` contains pure Python functions with **zero** ADK imports (`import-linter` enforced). `adk_callbacks/` are thin adapters over `policy/`.
* **Shared contracts:** `packages/riverbend_contracts/` holds hand-written Pydantic DTOs imported by both services; FastAPI generates `docs/openapi.yaml` from them (checked for drift in CI).
* **Typed state only:** Access ADK session state exclusively via `riverbend_agent/state.py` accessors. Use `temp:` prefix for per-turn ephemeral data.
* **Structured tool outputs:** Tools return typed `{status, ...}` dicts, never prose or stack traces.
* **Zero PII leakage:** Never put patient name, DOB, or confirmation codes in URLs, query strings, logs, OTel span attributes, or metric labels.
* **Finished as written:** Bring code to a maintainable standard within its own milestone; never plan a refactor for later. Functions do one job, names are clear, logic isn't duplicated, and existing helpers are reused. Put new voice code in focused modules instead of growing large files such as `http/app.py`, `chat/service.py` and `riverbend-chat-widget.ts`. Split code where it makes it easier to read, not just to meet a number. Ruff and ESLint cap each function at complexity 12 and 50 statements (tests, evals and spikes are exempt); the existing exemptions are for text-chat functions, so don't add new ones.
* **Git hygiene:** Small, atomic Conventional Commits (`feat:`, `fix:`, `test:`, `infra:`, `docs:`). Never commit secrets or `.env`.

---

## 7. Non-Negotiable Invariants (Never Break These)

1. **No double-booking:** Enforced in Postgres via `EXCLUDE USING gist` (requires `btree_gist`) and re-checked inside the write transaction.
2. **Immutable appointment type on reschedule:** `PATCH` schema omits `type_id`, `slot_id` encodes `type_id`, and a Postgres trigger blocks `type_id` updates. Changing type uses atomic `POST /v1/appointments/{id}:replace`.
3. **Never invent times:** Writes accept only HMAC-signed `slot_id` (`{type, start, exp, for_appointment_id | null}`). `POST /appointments` rejects scoped slots (`422 slot_scope_mismatch`); `:replace`/`PATCH` require matching `for_appointment_id` (obtained with `X-Appointment-Token`) or unscoped slots. Offered slots render in UI from `find_available_slots` tool output.
4. **Explicit yes before writes (and no synthetic `functionCall`):** Two-phase commit (`propose_*` → `PendingAction`). Typed text requires strict affirmation matcher; web **Confirm/Decline** buttons execute directly in the gateway with **no LLM call** and append **text-only** `user`/`model` events (never a synthetic `model` `FunctionCall`, avoiding Gemini 4 `thought_signature` 400s). A **spoken yes** (voice) must match the voice affirmation rule and be the next turn after a readback that finished uninterrupted and that the widget acknowledged as played (ADR-012), with one exception (D10): a yes repeated after the trouble apology still counts if the first answer was a yes to that fully played readback and only the apology (and "One moment, please.") was spoken since.
5. **Server-side verification, lockout & safe idempotency:** Reads/mutations require opaque `X-Appointment-Token` (15-min fixed HMAC token; `verification_expired` is distinct from `verification_failed` and never increments lockout; never store raw name/DOB in state or headers). Brute-force lockout (`verification_attempts` → `429`) lives in `scheduling-api`, using **domain-separated HMAC-SHA256 subkeys** derived from `HASH_HMAC_KEY` (Secret Manager) per purpose (`lockout_name`, `lockout_code`, `client_ip`, `session_ref`, `request_hash`), with gateway-forwarded `X-Client-Ip-Hash` (extracted via configurable `CLIENT_IP_MODE`: rightmost `X-Forwarded-For` entry on direct Cloud Run in v1, or second-to-last behind an External LB, truncated to IPv4 `/24` or IPv6 `/64`). `idempotency_keys` is scoped to `(caller, session_ref_hash, route, key)` with HMAC `request_hash` check (`422` on mismatch), a 10 s `in_progress` lease (`409` while active; deleted on 5xx so keys never wedge), current-state DTO + fresh token on success replay (no raw PII or tokens stored), and stored `problem_code` on deterministic 4xx replay.
6. **Row-lease session locking, shielded commits & fail-safe stub guard:** Serialize concurrent turns (both typed messages and button `confirm`/`decline`) per session via `session_locks` autocommitted upsert/delete (45 s TTL, owner-checked release) with a hard 30 s turn cancel (`asyncio.timeout(30)`). Shield commit writes (`commit_pending_action` and button commit) via `asyncio.shield` + 5 s grace deadline, reconcile ambiguous outcomes with the same `Idempotency-Key` (waiting/retrying on `409 idempotency_in_progress` within the grace window) before updating state, and never claim a write failed when it may have succeeded. In code, `APP_ENV` defaults to non-local; never auto-enable `LLM_MODE=stub`, allow it only with explicit `APP_ENV=local`, refuse it whenever `K_SERVICE` is set, and refuse to start (and fail `/health/ready`) if model credentials are missing outside local. Never use `hash()` or hold a DB transaction open during an LLM stream.
7. **Once-per-turn two-tier emergency & medical-advice safety:** Run `screen_user_input` + Model Armor **once per user turn in `before_agent_callback`** (never in `before_model_callback`). Unambiguous acute crisis phrases short-circuit immediately to placeholder-approved 911/988 text (clinical sign-off gated at M11); ambiguous terms (e.g., `"chest pain"`, `"stroke"`) go to `gemini-3.5-flash-lite` and **fail closed to 911** on timeout/error. **Voice** (`run_live` fires `before_agent_callback` once per call, ADR-003): screening runs once per spoken turn in `VoiceTurnGate`; the crisis-phrase match runs before any model call, and the classifier and Model Armor may run alongside the model only while all model output is held until they pass (ADR-012). Caller turns finished while a tool runs are held for conversation ordering but screened immediately so emergencies interrupt everything, while any write in progress still finishes (D8).
8. **Two GCP location settings:** Gemini uses `GOOGLE_CLOUD_LOCATION=global` by default; switch to `us` (`aiplatform.us.rep.googleapis.com`) with a model that has `us` capacity when US ML processing is required (Google's docs: multi-region endpoints keep ML processing in that jurisdiction; no endpoint guarantees data residency, ADR-005). `GCP_REGION` (e.g. `us-central1`) for Cloud Run, Cloud SQL, Model Armor, and any speech-to-speech Live model stays a US region. The voice cascade's STT, text and TTS models each take their own location setting, `global` by default (ADR-012).
9. **OTel content capture off:** Always set `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false` and `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`, plus span-attribute allow-listing.
10. **Immutable seed data & no guessing:** Never modify `config/seed/riverbend-seed-data.json`; treat bare `"Medicaid"`, bare `"BCBS"`, and bare `"Blue Cross"` as `ambiguous` (only Colorado Medicaid / Health First Colorado and Anthem / Anthem BCBS are accepted). Clinic capacity is confirmed at `N=1` resource for v1.
11. **Identity-gated access, never open by default:** `scheduling-api` accepts only the gateway service account: an authoritative Terraform invoker policy (never `allUsers`/`allAuthenticatedUsers`) plus the in-service ID-token check, with no service-account keys anywhere ([ADR-010](docs/adr/ADR-010-scheduling-api-iam-only-ingress.md)). The public chat requires the shared access code at session creation: `CHAT_ACCESS_MODE` defaults to `required` in code, `disabled` must be explicit, and outside `APP_ENV=local` the gateway refuses to start if the code secret is missing. The code never appears in URLs, logs, spans, metric labels, error payloads or browser storage, a missing code returns `access_code_required` (never counted toward lockout) and a wrong one `access_code_invalid`, never a `verification_*` code ([ADR-011](docs/adr/ADR-011-shared-chat-access-code.md)).

---

## 8. Session Workflow & Definition of Done

### Workflow (Every Session)
1. Read `docs/requirements/text-chat.md`, `docs/requirements/voice.md` (source of truth for voice requirements), `config/seed/riverbend-seed-data.json`, `docs/history/PLAN.md`, `docs/history/MILESTONES.md`, `docs/history/PROGRESS.md`, and `docs/history/voice-plan/` for voice milestones.
2. Work on **exactly one milestone** per session.
3. **Tests first:** write failing unit/integration/contract tests for the milestone's rules and acceptance criteria before implementing production code.
4. Keep changes strictly inside the milestone's scope.
5. **Never silently change the plan.** If something in `docs/history/PLAN.md` or `docs/history/MILESTONES.md` looks wrong, infeasible, or contradictory against current GCP/ADK docs, **stop and ask the user** before proceeding.
6. Run the checks for the current test level (§5 "Test levels") until green: Level 1 while working, Level 2 before each commit, a green full CI run on the pull request before it is merged, and Level 3 only before a deploy and for the V7 release.
7. Update `docs/history/PROGRESS.md` (completed milestone, decisions made, known issues, exact next step). Say which test level, or which CI run, each claim was verified at. A pull request may mark its own milestone complete, because it must not be merged until CI is green.
8. Commit with a clean Conventional Commit message when that level's checks are green. Put no AI or tool attribution in commits, pull requests, code or docs (no `Co-Authored-By` or "Generated with" lines).
9. **Owner approval first:** never push, deploy, or create, change or call anything in GCP without the owner's explicit approval. Commit locally until the owner approves.
10. **Away mode:** when the owner says they are away and not to wait, don't stop where this file or a plan says to ask. Choose the safest reasonable option, keep going, and log each choice in `docs/history/PROGRESS.md` under "Decisions for owner review", with the question, the options, what you chose and why, and how to undo it. Never decide these alone; log them as open and work around them: anything step 9 covers, unless the owner approved it for this session; weakening a §7 invariant, a safety rule or a test; changing the confirmation rules, models or targets; accepting a failed safety result; and clinical sign-off.

Small fixes and UI work outside a milestone follow the same levels: Level 2 per commit, Level 3 before deploy.

### Definition of Done (Per Milestone)
The items below are checked once, when the milestone is finished, not after every commit: locally at Level 2, and by the full CI run on its pull request, which covers the integration and end-to-end tests, coverage gates and security scans.
* All acceptance criteria in `docs/history/MILESTONES.md` for that milestone are met.
* Every test listed for that milestone (and all prior milestones' regression tests) passes with required coverage (`100%` branch on `scheduling_api/domain/`, `≥ 90%` branch on `scheduling_api` and `riverbend_agent`, and `≥ 80%` branch on `conversation_gateway`, rising to `≥ 90%` in M10).
* `make lint` and `make typecheck` pass with zero warnings/errors; `import-linter` passes; `gitleaks` finds zero secrets.
* No hard-coded GCP project IDs, regions, or multi-environment artifacts.
* `docs/history/PROGRESS.md` is updated and the milestone is committed cleanly.

---

## 9. Common review findings to avoid

* Check and bound every user-supplied date or range before any datetime arithmetic; no schema-valid input may produce a 5xx.
* In a Level 3 run (§5), run the exact CI commands (including `ruff format --check` and each job's `-m` filter) more than once before claiming Level 3 in `PROGRESS.md`. At Levels 1 and 2 one run is enough. Always keep Hypothesis and Schemathesis tests derandomized.
* Never reuse patient-verification error codes (`verification_*`) for service-to-service authentication failures.
* Route all server and framework logs, including uvicorn tracebacks, through the PII scrubber, or log only the exception type.
* Run `make lint` after the final code edit, before committing (Level 2), and as the last command of a Level 3 run.
* Enforce every stated time budget with `asyncio.timeout`, not per-phase httpx timeouts, and prove it with a slow-drip test.
* Once a mutation request has been sent, treat any later exception (including a response that won't parse) as `unknown`, never `failed`.
* Never hash PII with unkeyed SHA-256; use a domain-separated HMAC subkey or hash the ciphertext.
* Never silently fall back to a no-op security control (Model Armor, classifier, circuit breaker) outside `APP_ENV=local`. Refuse to start instead.
* Commit gates must bind the affirmation to the user turn immediately after the proposal, and to the same action. Never accept polite words like "thanks" as a yes.
* The default production factory must wire every resilience wrapper. Test the default path, not only the injected one.
* Never apply negation or context demotion to suicide, self-harm or overdose phrases. Those short-circuit to 988/911 unconditionally.
* Leases and TTLs shared across instances must compare against the database's `now()`, never the injected (possibly frozen) `Clock`.
* Every `BaseSettings` that holds secrets sets `hide_input_in_errors=True`, and startup errors log field names only.
* If a turn fails after a write tool returned, show the write's deterministic outcome before any degraded or error message.
* Test regex masking against realistic assistant messages (dates, weekdays, all-letter codes), not just the target pattern.
* Record spike results by pasting the committed script's actual output, and mark anything the script doesn't show as unverified.
* Any masking or redaction that relies on known values must collect them from every write path, typed and button, and be tested through the real endpoint.
* Test and E2E targets use an isolated compose project (`-p`) and never stop or `down -v` the developer's `make up` stack.
* Never say in `PROGRESS.md` that a path works unless a test runs it. At Level 3, check the coverage "Missing" lines for every changed hunk.
* At Level 3, before writing "0 Missing lines in changed hunks", map every Missing range from both CI jobs to `git diff -U0` hunk lines (or use `diff-cover` against the coverage XML once it is added to the dev dependencies, which does this mapping automatically). A rewritten condition counts as changed. At Level 2 this audit is not required.
* Every privilege a deploy relies on, IAM or database, comes from Terraform. Never grant it by hand, and prove it with a clean apply.
* An invoker-only policy also needs a check that no project-level role grants `run.routes.invoke`.
* Base each SLO on a metric that measures exactly what its name says. Never use request-level Cloud Run metrics for streamed or mixed routes.
* Don't count a cost or quota cap until you confirm that live traffic uses the quota it limits.
* Start every telemetry outcome as `error` and set `ok` only on the success path. Keep client disconnects out of SLO totals.

