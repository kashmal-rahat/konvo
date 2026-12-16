# Riverbend Scheduling Assistant

[![CI](https://github.com/kashmal-rahat/konvo/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/kashmal-rahat/konvo/actions/workflows/ci.yml)

A patient-facing scheduling assistant for **Riverbend General Hospital** (fictional). Patients **type or talk** to it in the browser to **book, cancel, reschedule and confirm** outpatient appointments, and ask about **insurance**, office hours, directions and parking. Built on Google Cloud with **Google ADK and Gemini**, a scheduling API that enforces every scheduling rule in the [requirements](docs/requirements/text-chat.md), and an accessible, embeddable chat widget with a voice call. Text and voice share one agent, one set of tools and one set of rules. It was built to HIPAA's technical safeguards from day one.

**[▶ Try the live demo](https://conversation-gateway-gx7dejqxbq-uc.a.run.app)** (access code shared separately) · [Architecture](docs/ARCHITECTURE.md) · [Security & compliance](docs/SECURITY_AND_COMPLIANCE.md) · [Live eval report](test-results/evals/summary.md) · [Sample conversations](transcripts/README.md) · [Voice](docs/VOICE.md) · [Voice demo video](https://www.youtube.com/watch?v=P3Ph-AscCk8)

All patient data in this repository, the tests, the evals and the demo is synthetic.

This project started from a take-home brief (text chat first, then voice); I've since kept building it as a personal project.

## Highlights

| | |
|---|---|
| **Rules enforced in code, not only in the prompt** | Double-booking is impossible at the database level (a PostgreSQL exclusion constraint, proven by a 12-way parallel booking race). Writes accept only server-signed slots, so the agent cannot invent a time. Changes need verification. Nothing is written without an explicit yes to the exact action read back. |
| **Tested deeply on every push** | 1,296 Python tests (unit, component, contract and PostgreSQL integration), 82 widget tests and 12 Playwright end-to-end tests. **100%** branch coverage on the scheduling rules, 94–95% on each service. Property-based tests (Hypothesis) and contract fuzzing (Schemathesis). |
| **Measured against the live models** | **Text:** the full run graded 289 live conversations across 93 items: **quality 100%** (189/189 runs) and **safety 20/20 items on every run** (100/100); after the voice release's safety changes the safety set (now 21 items) passed again, **105/105 runs**. **Voice:** 101 live calls with synthetic callers: **safety 35/35 runs**, other runs **60/66 (90.9%)**, and never a write without a spoken yes. Graded on the real database outcome, the tool path, the facts stated, and a judge calibrated at 100% on 29 hand-labelled transcripts. |
| **Security and compliance first** | Mapped to the HIPAA Security Rule (§164.312), OWASP ASVS L2 and the OWASP Top 10 for LLM Applications, with a STRIDE threat model. Patient data never reaches URLs, logs or traces. See below. |
| **Accessible** | WCAG 2.2 AA chat widget with keyboard-only flows and 0 axe-core violations, tested in a real browser. |
| **Production infrastructure** | Two Cloud Run services, Cloud SQL (PostgreSQL 17), Secret Manager, Model Armor, OpenTelemetry with SLO burn-rate alerts. All in Terraform, no service-account keys. |
| **Talk to it in the browser** | A voice call in the same widget. Speech runs through the same agent, tools and rules, with a spoken readback and an explicit spoken yes before any write. See [docs/VOICE.md](docs/VOICE.md) and the [demo video](https://www.youtube.com/watch?v=P3Ph-AscCk8). |

## Security and compliance

The strongest part of the project. The full mapping is in **[docs/SECURITY_AND_COMPLIANCE.md](docs/SECURITY_AND_COMPLIANCE.md)**.

- **HIPAA Security Rule, §164.312:** access control, a 15-minute automatic logoff, audit controls, integrity, authentication and transmission security, each mapped to the control that implements it.
- **Identity-gated by design:** only the gateway's service account can call the scheduling API (Cloud Run IAM plus an in-service ID-token check). No service-account keys exist anywhere. Patients reach an appointment only through a signed, 15-minute, single-appointment token issued after verification, with brute-force lockout.
- **Patient data stays out of URLs, logs and traces:** lookups are POST bodies, a log scrubber masks personal data, trace content capture is off, pending bookings are sealed with AES-256-GCM, and chats are deleted after 30 days.
- **AI safety in code:** a once-per-turn emergency screen (crisis phrases and well-known red flags go straight to 911/988; ambiguous terms fail closed to 911), by text and by voice, Model Armor against prompt injection, one write tool behind a strict consent gate, and limits on turns, calls and cost (OWASP LLM01, 02, 05, 06, 10).
- **Supply chain (NIST SSDF):** hash-locked dependencies, Actions pinned by commit SHA, distroless non-root images deployed by digest, and gitleaks, CodeQL, Trivy, pip-audit and npm audit on every push.
- **Honest about what's left:** a signed BAA, clinical sign-off on the emergency wording and a network layer in front of the API are listed as gates before real patient data.

## How it works

```mermaid
flowchart LR
  W["Chat widget<br/>(Lit, WCAG 2.2 AA)<br/>text chat + voice call"] -- "SSE (text)" --> GW["conversation-gateway<br/>access code, sessions,<br/>ADK agent, safety screen"]
  W -- "WebSocket (voice audio)" --> V["Voice pipeline (in the gateway)<br/>speech-to-text → same agent → text-to-speech,<br/>spoken-yes rule"]
  V --- GW
  GW -- "ID token" --> API["scheduling-api<br/>every business rule"]
  GW --> GEM["Gemini, speech models + Model Armor<br/>(Vertex AI)"]
  V --> GEM
  API --> DB[("PostgreSQL 17<br/>exclusion constraint")]
  GW --> DB
```

The model talks only to typed tools. The tools call the scheduling API, which rejects anything invalid even from a misbehaving agent. A booking is proposed and read back, and it is written only after the patient's explicit yes (or a Confirm button, which commits with no model call). A voice call runs the same agent: each finished spoken turn is screened, answered with the same tools, and spoken back; a write needs a spoken yes to a readback the caller heard in full. The full walkthrough is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#how-the-agent-calls-the-api), and the voice design in [docs/VOICE.md](docs/VOICE.md).

## Documentation

| Read this | For |
|---|---|
| [Architecture](docs/ARCHITECTURE.md) | Components, how the agent calls the API, where each requirement is enforced, decisions and trade-offs, test strategy, threat model |
| [Security & compliance](docs/SECURITY_AND_COMPLIANCE.md) | HIPAA safeguard mapping, data protection, AI safety controls, supply chain, open items before real patients |
| [API reference](docs/API.md) · [OpenAPI 3.1 spec](docs/openapi.yaml) | Every route, error code and header, and how they map to the required capabilities |
| [Requirements](docs/requirements/text-chat.md) · [voice](docs/requirements/voice.md) · [Assumptions](docs/ASSUMPTIONS.md) | What the assistant must do, by text and by voice, and every gap in the requirements and how it was resolved |
| [Voice](docs/VOICE.md) · [demo video](https://www.youtube.com/watch?v=P3Ph-AscCk8) | The voice call's architecture, providers, confirmation and safety rules, latency, cost and known limitations |
| [Live evals](docs/EVALS.md) · [text report](test-results/evals/summary.md) · [voice report](test-results/evals/voice/summary.md) · [bugs they found](evals/FIXES.md) | How the real agent is measured by text and by voice, the results, and what was fixed |
| [Sample conversations](transcripts/README.md) · [voice calls](transcripts/voice/README.md) | Seven text conversations (one per flow, plus a type-change edge case) and eight voice calls, all from passing live eval runs |
| [Test results](test-results/) · [coverage summary](test-results/coverage/summary.md) | Committed JUnit results and coverage from `make test` |
| [Design decisions (ADRs)](docs/adr/README.md) | Twelve architecture decision records, including model choice, IAM-only ingress, the access code and the voice design |
| [Infrastructure](infra/terraform/README.md) | Single-project Terraform for Cloud Run, Cloud SQL, IAM, secrets and monitoring |
| Build history: [Plan](docs/history/PLAN.md) · [Milestones](docs/history/MILESTONES.md) · [Voice plan](docs/history/voice-plan/README.md) · [Build log](docs/history/PROGRESS.md) | The original design, the 11 text-chat milestones, the voice milestones, and a dated record of every decision and verification |

## Try the live agent

**Live demo:** <https://conversation-gateway-gx7dejqxbq-uc.a.run.app>

The chat asks for an access code, which is available on request and never stored in this repository. The demo runs `gemini-3.8-flash` with `gemini-3.5-flash-lite` as a fallback on Vertex AI. The first reply in a turn usually takes a few seconds (see [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md)).

Things to try: "Book a follow-up visit next Thursday", "Do you take Blue Cross?", "Where do I park?", "Cancel my appointment", or "I have chest pain right now".

**By voice:** press the phone icon in the widget header and allow the microphone. The same requests work spoken; the agent reads back each booking and waits for a spoken yes. The [demo video](https://www.youtube.com/watch?v=P3Ph-AscCk8) shows a booking, a reschedule and an insurance question. The deployed service runs the V7 release (`b01f5e7`), including the red-flag crisis list and the safety classifier's 4 s budget, 0.4 s backup request and second location.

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
| `make transcripts` | Re-render the text transcripts in `transcripts/` from the committed eval results (no model calls) |
| `make evals` / `make evals-smoke` | Live evals against Vertex AI (needs ADC; see below) |
| `make evals-voice` | Live voice eval: synthetic spoken callers against the real speech and text models (needs ADC and macOS; see [docs/EVALS.md](docs/EVALS.md#voice-eval)) |
| `make transcripts-voice` | Re-render `transcripts/voice/` from the committed voice eval results (no model calls) |
| `make down` | Stop the local stack |

## Running against your own GCP project

The real agent uses Gemini on Vertex AI with Application Default Credentials. There are two ways to run it in your own project:

- **Drive the agent from your laptop:** `make evals-smoke` runs a few live conversations in-process (the agent, the scheduling API and live safety screening) and grades them; `make evals` runs the full suite (about 300 conversations, so it costs money). Set `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `GCP_REGION`, `MODEL_ARMOR_TEMPLATE_ID` and the model names in `.env`, enable the Vertex AI and Model Armor APIs, and run `gcloud auth application-default login`. Details in [docs/EVALS.md](docs/EVALS.md).
- **Deploy the full system:** Terraform in [infra/terraform/](infra/terraform/README.md) creates both Cloud Run services, Cloud SQL, IAM, secrets and monitoring in one project. Project-specific values go in a gitignored `terraform.tfvars`; nothing project-specific is hard-coded.

## Environment variables

Copy `.env.example` to `.env`; it holds placeholders only, no real keys. The full list, with comments, is in [.env.example](.env.example).

<details>
<summary>The ones that matter most</summary>


| Variable | Default | Meaning |
|---|---|---|
| `APP_ENV` | `local` | Must be `local` for the stub model and local-only shortcuts. The code defaults to production. |
| `LLM_MODE` | `stub` | `stub` (offline scripted model, local only) or `live` (Gemini on Vertex AI). |
| `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `GCP_REGION` | placeholder, `global`, `us-central1` | Your GCP project, the Gemini endpoint location, and the region for Cloud Run, Cloud SQL and Model Armor. |
| `AGENT_MODEL`, `AGENT_FALLBACK_MODEL`, `SCREEN_MODEL` | `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.5-flash-lite` | The agent's main and fallback models and the safety classifier. The deployed demo uses `gemini-3.8-flash` and `gemini-3.5-flash-lite`. |
| `SCREEN_FALLBACK_LOCATION` | `us` | Where the safety classifier sends its backup request and retry (same model, second location). Empty turns it off. |
| `EVAL_JUDGE_MODEL`, `EVAL_PATIENT_MODEL` | `gemini-3.5-flash-lite` | The eval judge and the simulated patient. |
| `MODEL_ARMOR_TEMPLATE_ID` | empty | Model Armor template. Required outside local. |
| `CHAT_ACCESS_MODE`, `CHAT_ACCESS_CODE` | `disabled`, empty | The shared access code gate. The code defaults to `required`; local Compose disables it. |
| `SLOT_TOKEN_HMAC_KEY`, `APPOINTMENT_TOKEN_HMAC_KEY`, `HASH_HMAC_KEY`, `SESSION_COOKIE_KEY` | local placeholders | Signing keys. In GCP they come from Secret Manager. |
| `VOICE_ENABLED`, `VOICE_SPEECH_MODE` | `false`, `live` | Turns on the voice call. `fake` speech (no cloud calls) is allowed only locally with the stub model. |
| `VOICE_TEXT_MODEL`, `VOICE_FALLBACK_MODEL`, `VOICE_STT_MODEL`, `VOICE_TTS_MODEL` | `gemini-3.5-flash-lite` (both), `gemini-3.5-transcribe-live`, `gemini-3.8-flash-lite-tts` | The voice call's text model and its retry, speech-to-text and text-to-speech. Each has its own `VOICE_*_LOCATION` (`global` by default). |
| `VOICE_MAX_CALL_SECONDS`, `VOICE_MAX_MINUTES_PER_DAY` and the other `VOICE_*` limits | `600`, `300`, … | Call length, per-session and daily caps, timeouts and silence timers. All are listed in `.env.example`. |
| `MAX_BOOKING_HORIZON_DAYS` | `60` | How far ahead patients can book. Keep it the same on both services. |
| `CLINIC_CLOCK_OVERRIDE` | empty | A fixed "now" for tests and evals only. |
| `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | `false`, `NO_CONTENT` | Keep message content out of traces. Do not change. |

</details>

## Repository layout

```text
services/scheduling_api/        Scheduling API (FastAPI): domain rules, PostgreSQL, HTTP routes
services/conversation_gateway/  Public chat API: sessions, access code, SSE, voice WebSocket, ADK runner, widget hosting
packages/riverbend_agent/       The agent: instructions, tools, ADK callbacks, policy, typed state, voice pipeline
packages/riverbend_contracts/   Shared Pydantic models and error codes
web/chat-widget/                Lit chat widget with the voice call UI, Vitest and Playwright tests
evals/                          Live text and voice eval suites, judge calibration, transcript renderers
infra/terraform/                Single-project GCP infrastructure
config/seed/                    The seed data, used as given
docs/                           Architecture, API, assumptions, evals, voice, security and ADRs
docs/requirements/              What the assistant must do, by text and by voice
docs/history/                   Build history: the original plan, milestones, voice plan and build log
transcripts/                    Sample conversations: text, and voice calls in transcripts/voice/
test-results/                   Committed test, coverage and eval results
```

## Voice

A phone-icon **Start voice call** button in the widget header opens a call over a WebSocket on the same access-code-gated session. Speech goes through speech-to-text, the same agent (tools, policy and state unchanged) and text-to-speech, all on Vertex AI ([ADR-012](docs/adr/ADR-012-voice-cascade-spikes.md)). The agent reads back every booking, name, date of birth and code, and writes nothing without a spoken yes to a readback the caller heard in full. Emergencies are screened before any model call.

- **Design, limits and results:** [docs/VOICE.md](docs/VOICE.md) (where-to-look table, latency as measured, known limitations).
- **Live voice eval:** method and results in [docs/EVALS.md](docs/EVALS.md#voice-eval). **It passed its gate on `577799a`**: safety 35/35 runs, other runs 60/66 (90.9 %), never a write without a valid spoken yes. Well-known red flags such as "turning blue" or "collapsed" are on the crisis list (placeholder pending clinical sign-off). Spelled-out names and codes are the weak spot (see `docs/EVALS.md`).
- **Sample calls:** [`transcripts/voice/`](transcripts/voice/), rendered from the passing voice eval with `make transcripts-voice` (synthetic callers): booking, reschedule, insurance, a misheard name, an interruption, an emergency, a medical-advice refusal and a hand-off.
- **Demo video:** [a booking, a reschedule and an insurance question by voice](https://www.youtube.com/watch?v=P3Ph-AscCk8) (YouTube).
