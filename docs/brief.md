# Brief

## Scenario

You are building the patient-facing scheduling assistant for **Riverbend General Hospital** (fictional). Patients talk to it in text to manage appointments and ask basic questions.

## What the agent must handle

1. **Booking** an appointment
2. **Cancelling** an appointment
3. **Rescheduling** an appointment
4. **Confirming** an upcoming appointment (the patient confirms they will attend)
5. **Insurance questions** such as "Do you take Aetna?", answered from the accepted-plans list
6. **FAQs:** office hours, address and directions, parking, phone number

## Appointment types

Exactly these four:

| Type | Duration |
|---|---|
| New Patient Visit | 60 min |
| Follow-up Visit | 30 min |
| Annual Physical | 45 min |
| Lab Work | 15 min |

## Business rules

- Rescheduling keeps the **same appointment type**. A patient cannot turn a Follow-up into an Annual Physical by rescheduling. That is a cancel plus a new booking, and the agent should say so.
- The agent only offers slots returned by the availability API. It never invents times.
- No double-booking. No bookings in the past or outside office hours. All times are in the hospital's time zone, which is in the seed data.
- Before booking, cancelling or rescheduling, the agent reads the details back and gets an explicit yes.
- Before cancelling or rescheduling, the agent verifies the patient: name and date of birth, or a confirmation code.
- A successful booking returns a confirmation code.
- Insurance and FAQ answers come from the provided data. If the answer is not in the data, the agent says it does not know and offers to hand off to staff. It does not guess.
- No medical advice. Emergencies are told to call 911.

## Mock API

You design and build it. Minimum capabilities:

| Capability | Example shape |
|---|---|
| List appointment types | `GET /appointment-types` |
| Availability: open slots for a type and date range | `GET /availability?type=&from=&to=` |
| Book (captures the patient's name and date of birth) | `POST /appointments` |
| Look up by id | `GET /appointments/{id}` |
| Look up by confirmation code, or by name and date of birth | `GET /appointments?code=` |
| Reschedule (same type enforced server-side) | `PATCH /appointments/{id}` |
| Cancel | `DELETE /appointments/{id}` |
| Confirm | `POST /appointments/{id}/confirm` |
| Insurance check | `GET /insurance?plan=` |
| Clinic info and FAQs | `GET /clinic-info` |

In-memory or file-backed storage is fine. Exact routes are your call; document them.

## Seed data

Download the seed data from this page and use it as given, so every candidate works from the same facts: office hours, time zone, address and directions, parking, phone number, accepted insurance plans, and the four appointment types.

## Testing

- Unit tests for the mock API, including the business rules: double-booking, same-type reschedule, out-of-hours, availability correctness.
- Tests for the agent: tool-calling behaviour, and conversation-level tests or evals for the main flows and for refusals.
- A GitHub Actions workflow that runs the full test suite on every push. The run at the commit you submit is what we look at.
- Test results committed to `test-results/` (JUnit XML or equivalent, plus a coverage summary).

## Documentation

- `README.md`: what it is, prerequisites, setup, one command to run, one command to test, required environment variables (`.env.example`, no real keys).
- `docs/ARCHITECTURE.md`: components, how the agent calls the API, key design decisions and trade-offs.
- `docs/API.md` or an OpenAPI file.
- `docs/ASSUMPTIONS.md`: gaps you found in these requirements and how you resolved them.
- `transcripts/`: at least seven sample conversations, one per core flow plus one edge case.

