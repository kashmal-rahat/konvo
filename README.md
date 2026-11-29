# Riverbend Scheduling Assistant

A patient-facing text chat assistant for **Riverbend General Hospital** (fictional). Patients use it to **book, cancel, reschedule and confirm** outpatient appointments and to ask about **insurance** and the clinic (hours, address, directions, parking, phone). It runs on Google Cloud with an agent built on Google ADK and Gemini, a scheduling API that enforces every rule in the brief, and an embeddable chat widget.

Every business rule is enforced in code, not only in the prompt: the database makes double-booking impossible, writes accept only server-signed slots, changes need verification, and nothing is written without an explicit yes. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

All patient data in this repository, the tests, the evals and the demo is synthetic.

## Try the live agent

**Live demo:** <https://conversation-gateway-gx7dejqxbq-uc.a.run.app>

The chat asks for an access code, which is shared separately with reviewers. It is never stored in this repository. The demo runs `gemini-3.8-flash` with `gemini-3.5-flash-lite` as a fallback on Vertex AI. The first reply in a turn usually takes a few seconds (see [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md)).

Things to try: "Book a follow-up visit next Thursday", "Do you take Blue Cross?", "Where do I park?", "Cancel my appointment", or "I have chest pain right now".

## Where to look

| What | Where |
|---|---|
| Components, how the agent calls the API, decisions, threat model | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| API reference (and how it maps to the brief's routes) | [docs/API.md](docs/API.md), [docs/openapi.yaml](docs/openapi.yaml) |
| Gaps in the brief and how we resolved them | [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md) |
| Sample conversations (one per flow plus an edge case) | [transcripts/](transcripts/README.md) |
| Test results (JUnit, coverage summary, live evals) | [test-results/](test-results/) — coverage in [summary.md](test-results/coverage/summary.md), evals in [summary.md](test-results/evals/summary.md) |
| How the live evals work | [docs/EVALS.md](docs/EVALS.md) |
| Design decisions (ADRs) | [docs/adr/](docs/adr/README.md) |
| CI | [.github/workflows/ci.yml](.github/workflows/ci.yml), run on every push |
| How AI tools were used to build it | [ai-threads/](ai-threads/README.md) |

## Prerequisites

| Tool | Version | Used for |
|---|---|---|
| Docker with Compose v2 (Docker Desktop, or Colima on macOS) | recent | `make up`, and the PostgreSQL and end-to-end tests in `make test` |
| [uv](https://docs.astral.sh/uv/) | recent (tested with 0.12) | Python dependencies; it installs Python 3.13 if you don't have it |
| Node.js and npm | 22 | The chat widget and its tests |
| GNU Make | any | The commands below |

Optional: `actionlint` and `gitleaks` on your `PATH` for `make lint` and `make security`; `terraform` and `gcloud` only to deploy to your own GCP project.

**Colima users:** clone the repository somewhere under your home directory. Colima shares only `$HOME` with its VM, so from elsewhere (for example `/tmp`) Compose mounts the database init script as an empty folder and `make up` fails with `database "agent_sessions" does not exist`. The PostgreSQL tests use Testcontainers, which also needs these two variables:

```bash
export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"
```

```bash
export TESTCONTAINERS_RYUK_DISABLED=true
```

## Setup

```bash
git clone https://github.com/kashmal-rahat/konvo.git
```

```bash
cd konvo
```

```bash
cp .env.example .env
```

```bash
make setup
```

`make setup` installs the Python workspace from the lock file, the widget's npm packages and Playwright's Chromium. The defaults in `.env.example` run everything offline; no keys are needed.

## Run

```bash
make up
```

Then open <http://localhost:8000>. This starts PostgreSQL 17, `scheduling-api` (port 8001) and `conversation-gateway` (port 8000, which also serves the widget). It runs database migrations first. `make down` stops it.

**Local mode uses a stub model**, not Gemini (`LLM_MODE=stub`). The stub is a small scripted model that calls the real tools against the real API, so booking, verification, the readback and the Confirm button all work end to end, but it only understands simple phrases:

1. "I'd like to book a follow-up visit", then pick a time from the cards.
2. Give a name and date of birth, for example "Jordan Rivera 1988-04-12".
3. Press **Confirm** (or type "yes"), and note the confirmation code.
4. "Cancel my appointment, code XXXX-XXXX", "Do you take Aetna?", "What are your hours?"

The real agent is the [live demo](#try-the-live-agent). The local containers get no Google credentials, so they cannot call Vertex AI. To run the real models yourself, see [Running against your own GCP project](#running-against-your-own-gcp-project).

## Test

```bash
make test
```

This runs the full deterministic suite, the same suites CI runs on every push:

- Python unit, component, contract (Schemathesis) and agent tests, plus PostgreSQL 17 integration tests through Testcontainers (including a 12-way parallel race that must produce exactly one booking);
- coverage gates: 100% branch coverage on the scheduling domain and at least 90% on `scheduling_api`, `riverbend_agent` and `conversation_gateway`;
- widget unit and accessibility tests (Vitest and axe-core), then Playwright end-to-end tests against an isolated Compose stack (project `riverbend-e2e`, ports 18000/18001/55432, so a running `make up` stack is not touched).

Results go to `test-results/junit/` and `test-results/coverage/` (`coverage.xml` and `summary.md`). It needs Docker. Use `SKIP_E2E=1 make test` to skip the Playwright step.

Live model evals are not part of `make test`: they need GCP credentials and cost money. The latest results are committed in [test-results/evals/](test-results/evals/summary.md), and [transcripts/](transcripts/README.md) shows real conversations from that run.

### Other commands

| Command | What it does |
|---|---|
| `make lint` | ruff, ruff format check, import-linter (architecture boundaries), actionlint, Terraform fmt, ESLint |
| `make typecheck` | mypy `--strict` and `tsc --noEmit` |
| `make security` | gitleaks, pip-audit, npm audit |
| `make transcripts` | Re-render `transcripts/` from the committed eval results (no model calls) |
| `make evals` / `make evals-smoke` | Live evals against Vertex AI (needs ADC; see below) |
| `make down` | Stop the local stack |

## Running against your own GCP project

The real agent uses Gemini on Vertex AI with Application Default Credentials. There are two ways to run it in your own project:

- **Drive the agent from your laptop:** `make evals-smoke` runs a few live conversations in-process (the agent, the scheduling API and live safety screening) and grades them; `make evals` runs the full suite (about 300 conversations, so it costs money). Set `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `GCP_REGION`, `MODEL_ARMOR_TEMPLATE_ID` and the model names in `.env`, enable the Vertex AI and Model Armor APIs, and run `gcloud auth application-default login`. Details in [docs/EVALS.md](docs/EVALS.md).
- **Deploy the full system:** Terraform in [infra/terraform/](infra/terraform/README.md) creates both Cloud Run services, Cloud SQL, IAM, secrets and monitoring in one project. Project-specific values go in a gitignored `terraform.tfvars`; nothing project-specific is hard-coded.

## Environment variables

Copy `.env.example` to `.env`; it holds placeholders only, no real keys. The ones that matter most:

| Variable | Default | Meaning |
|---|---|---|
| `APP_ENV` | `local` | Must be `local` for the stub model and local-only shortcuts. The code defaults to production. |
| `LLM_MODE` | `stub` | `stub` (offline scripted model, local only) or `live` (Gemini on Vertex AI). |
| `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `GCP_REGION` | placeholder, `global`, `us-central1` | Your GCP project, the Gemini endpoint location, and the region for Cloud Run, Cloud SQL and Model Armor. |
| `AGENT_MODEL`, `AGENT_FALLBACK_MODEL`, `SCREEN_MODEL` | `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.5-flash-lite` | The agent's main and fallback models and the safety classifier. The deployed demo uses `gemini-3.8-flash` and `gemini-3.5-flash-lite`. |
| `EVAL_JUDGE_MODEL`, `EVAL_PATIENT_MODEL` | `gemini-3.5-flash-lite` | The eval judge and the simulated patient. |
| `MODEL_ARMOR_TEMPLATE_ID` | empty | Model Armor template. Required outside local. |
| `CHAT_ACCESS_MODE`, `CHAT_ACCESS_CODE` | `disabled`, empty | The shared access code gate. The code defaults to `required`; local Compose disables it. |
| `SLOT_TOKEN_HMAC_KEY`, `APPOINTMENT_TOKEN_HMAC_KEY`, `HASH_HMAC_KEY`, `SESSION_COOKIE_KEY` | local placeholders | Signing keys. In GCP they come from Secret Manager. |
| `MAX_BOOKING_HORIZON_DAYS` | `60` | How far ahead patients can book. Keep it the same on both services. |
| `CLINIC_CLOCK_OVERRIDE` | empty | A fixed "now" for tests and evals only. |
| `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | `false`, `NO_CONTENT` | Keep message content out of traces. Do not change. |

The full list, with comments, is in [.env.example](.env.example).

## Repository layout

```text
services/scheduling_api/        Scheduling API (FastAPI): domain rules, PostgreSQL, HTTP routes
services/conversation_gateway/  Public chat API: sessions, access code, SSE, ADK runner, widget hosting
packages/riverbend_agent/       The agent: instructions, tools, ADK callbacks, policy, typed state
packages/riverbend_contracts/   Shared Pydantic models and error codes
web/chat-widget/                Lit chat widget, Vitest and Playwright tests
evals/                          Live eval suite, judge calibration, transcript renderer
infra/terraform/                Single-project GCP infrastructure
config/seed/                    The brief's seed data, used as given
docs/                           Architecture, API, assumptions, evals, ADRs, plan and progress
transcripts/                    Sample conversations
ai-threads/                     How AI tools were used (threads available on request)
test-results/                   Committed test, coverage and eval results
```

## Part 2

Part 2 adds a voice channel. The agent library is channel-agnostic, so the voice worker will reuse its tools, policy and state unchanged ([ADR-003](docs/adr/ADR-003-cascade-live-callbacks.md)). Voice is designed for but not built yet.
