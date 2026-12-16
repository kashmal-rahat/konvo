# Assumptions and Resolved Gaps

The requirements leave some questions open. This file records each gap we found and how we resolved it. Design detail is in [ARCHITECTURE.md](ARCHITECTURE.md), and the reasoning behind the bigger choices is in the ADRs ([`docs/adr/`](adr/README.md)).

All patient data in this repository, the evals and the live demo is synthetic.

## Scheduling rules

| Gap in the requirements | How we resolved it |
|---|---|
| How many appointments can run at once? The seed has no providers or rooms. | One bookable clinic schedule (N = 1): one appointment occupies the clinic at a time. This is our own decision, since the requirements don't say. The schema supports N resources. |
| Which start times are valid? | A 15-minute grid. An appointment must start and end inside office hours, as the seed's `notes` say. A 60-minute visit cannot start at 12:15 on a Saturday. |
| How soon can someone book? | At least 60 minutes ahead. A slot inside that window returns `insufficient_lead_time`, not `slot_in_past`. |
| How far ahead can someone book? | 60 days (`MAX_BOOKING_HORIZON_DAYS`, the same setting on both services). The requirements and seed set no limit. 60 days keeps bookings close to the dates the seed's `closedDates` cover and bounds date arithmetic. |
| Which time zone? | Every time is in `America/Denver` (from the seed) and is shown with its zone (MST/MDT). Patients in other zones are told times in clinic time. |
| Holidays | The seed's `closedDates` (25 Dec 2026, 1 Jan 2027) and Sundays have no slots. |
| Can one patient hold overlapping appointments? | No. The API returns `409 patient_conflict`. |
| Does a reschedule keep the code? | Yes. A reschedule keeps the appointment id and confirmation code, and resets "confirmed" back to "booked". |
| How does a patient change appointment type? | The requirements say it is a cancel plus a new booking. We do both in one transaction (`:replace`), with one readback that names both steps and a new confirmation code. If the new slot is taken, the original appointment stays. |
| Is the 24-hour cancellation policy enforced? | No. The agent mentions it but still cancels or reschedules inside 24 hours. Blocking would push patients into no-shows. |
| Is "New Patient Visit" restricted to new patients? | No. There is no record of who is an existing patient. |
| Can someone book for another person? | Yes (for example a parent for a child). The details captured are the patient's, not the caller's. |

## Identity and verification

| Gap | Resolution |
|---|---|
| What is a "patient"? There is no patient registry. | The name and date of birth on an appointment. Names match after normalising case, spaces and accents. The date of birth must match exactly. |
| Does confirming attendance need verification? | Yes. It reveals appointment details, so it is gated like cancel and reschedule. This goes beyond the requirements on purpose. |
| Does confirming attendance need a readback and a yes? | Yes. The requirements ask this only for book, cancel and reschedule, but keeping every write on the same propose → yes → commit path is simpler and safer. |
| How many wrong attempts are allowed? | The agent hands off to staff after 3 failed verifications in a chat. The API locks a name or code out for 15 minutes after 5 failures per hour (20 per client IP), whatever the agent does. |
| What does lookup by code return? | Any status, so the agent can say an appointment was already cancelled or has passed. Lookup by name and date of birth returns upcoming appointments. |
| Code look-alikes | Codes typed by a patient accept Crockford look-alikes (O → 0, I and L → 1). Codes the server issues never contain them. |

## Answers and safety

| Gap | Resolution |
|---|---|
| What counts as "accepted" insurance? | Only the seed's list, through an explicit alias table. Bare "Medicaid", "BCBS" and "Blue Cross" are ambiguous: the agent asks which plan, because only Colorado Medicaid (Health First Colorado) and Anthem Blue Cross Blue Shield are accepted. Coverage of a specific service is never answered, as the seed's note says. |
| What does "hand off to staff" mean? | There is no staff system. A handoff is recorded for reporting, and the patient is told to call (303) 555-0142 during office hours. The agent never promises a callback. |
| What does the agent say in an emergency? | A fixed message: call 911, or 988 for a mental-health crisis. Clear crisis phrases, and well-known red flags with no crisis keyword ("turning blue", "collapsed"), trigger it with no model call. Ambiguous ones ("chest pain") go to a fast classifier that tells a current emergency from history, and fail closed to 911 if the classifier errors or times out. **The 911/988 and medical-advice wording, and the crisis and red-flag list, are placeholders that need clinical sign-off before real patients use the system.** |
| Language | English only. |

## Chat sessions

| Gap | Resolution |
|---|---|
| How long does a chat last? | It ends after 15 idle minutes (the HIPAA automatic-logoff safeguard) or when the patient presses End chat. Transcripts are kept server-side for 30 days and are never visible in a browser after the session ends. |
| How does the patient keep their confirmation code? | v1 sends no email or SMS. The widget has a Copy button for the code and reminds the patient to save it before ending the chat. |
| Who can use the public chat? | Only people given the shared access code (ADR-011). It limits who can reach the agent while data is synthetic; it is not patient authentication. Anyone with the code can chat, and rotating it revokes everyone at once. |
| Staff tooling | Out of scope: no staff UI or admin API for bookings, closed dates or handoffs. |

## API shape

| Gap | Resolution |
|---|---|
| The example routes in the requirements put a confirmation code in a query string and use `DELETE` to cancel. | Personal data never appears in a URL, so lookup is `POST /v1/appointments:search` with a JSON body. Cancel and confirm are state changes (`:cancel`, `:confirm`). The full mapping is in [API.md](API.md#required-capabilities-mapped-to-our-routes). |
| "In-memory or file-backed storage is fine." | We use PostgreSQL 17, because the no-double-booking rule is enforced by a database exclusion constraint that holds under concurrency. The API layer also has an in-memory repository for fast tests. |

## Platform and operations

| Gap | Resolution |
|---|---|
| Which model? | Configuration, not code. The code default is `gemini-4-hydrogen`, but Hydrogen returned `429` (capacity) on most live calls in testing, so the deployed system and the evals use `gemini-3.8-flash` with `gemini-3.5-flash-lite` as the fallback (ADR-004). |
| Response speed | The target is p95 time to first token under 2.5 s. **Live measurements miss it:** p50 4.4 s (15 turns) and 5.5 s (10 turns), maximum about 10.7 s, because a turn includes safety screening, Model Armor and several tool calls. The target stays as the goal, and this is a known gap. |
| Where does Gemini run? | The `global` endpoint, which had the capacity. Google's docs say the global endpoint gives no control over which region processes a request. The `us` multi-region keeps ML processing in the US; set `GOOGLE_CLOUD_LOCATION=us` if that is required (ADR-005). This is acceptable while all data is synthetic. Cloud Run and Cloud SQL run in `us-central1`. |
| Does Gemini keep prompts? | Request logging is off and the project's cache setting is `EPHEMERAL`: prompts are never cached at rest, but Google keeps an in-memory cache for up to 24 hours. Google's full zero-data-retention setup also turns that off (`disableCache: true`). The owner decided to keep `disableCache: false` for now, while all data is synthetic; it is to be revisited with the hospital's privacy officer before real patient data (ADR-007). |
| Encryption at rest | Google's default encryption, which meets HIPAA's requirement. Customer-managed keys (CMEK) only if the hospital's policy requires them; on Cloud SQL that means a new instance. |
| Network protection of `scheduling-api` | Identity, not network, in v1: only the gateway's service account can invoke it (Cloud Run IAM), and the service checks the caller's ID token itself (ADR-010). Restoring internal-only ingress is recommended before real patient data. |
| Uptime | The demo database is a shared-core, single-zone Cloud SQL instance, which Google's SLA excludes. The demo SLO is 99.0%. A high-availability flag (`enable_sql_ha`) was tested live and switched off again to save cost. |
| Environments | One GCP project and one environment, so there is no staging environment, and the live evals use the same project through a service account limited to Vertex AI (`roles/aiplatform.user`). All data is synthetic until a BAA is signed. |
| Real patient data | Not until the hospital's BAA with Google is signed and the open items in ADR-007 are closed. |
| Local live mode | `make up` runs the agent with a scripted stub model. The containers get no Google credentials, so the real model runs in the deployed service (the live demo) or in the eval harness on a laptop with ADC (`make evals-smoke`). |
| Session idle timeout and the test clock | The 15-minute idle check uses the injectable clinic clock. With the local-only `CLINIC_CLOCK_OVERRIDE`, sessions never idle out. Production uses the real clock, so it is unaffected. |

## Evidence and results

| Gap | Resolution |
|---|---|
| Where do committed test results come from? | `make test` on the final commit's code writes `test-results/junit/` and `test-results/coverage/`. CI runs the same suites on every push, and its run at the final commit is the authoritative one. Committing CI's own output back would create a commit whose own run is skipped. |
| Live evals | Not run on every push: they cost money, model output varies, and shared Gemini capacity returns `429`s. They are run on demand (`make evals`) and the results are committed in `test-results/evals/`. The committed run is on agent commit `5f11c69`. Agent code and prompts are unchanged since then. |
| The eval report says "uncommitted changes" | During that run, one unrelated duplicate unit test was in the working tree, so the stamp says `dirty: true`. No agent, prompt or eval file differed from `5f11c69`, and the test was removed straight after. |
| Transcripts | Rendered from the committed eval runs (`make transcripts`), not from separate live runs. They are real conversations that passed every check, and a test keeps them in sync with the results. |
| Seed postal code | "80000" is used as given. |
