# Sample conversations

Real conversations with the agent on the live Gemini models, one per core flow in the requirements plus an edge case. Each one is a passing run from the committed live eval, which runs the agent, the scheduling API and live screening in-process with the deployed model configuration (`test-results/evals/`, agent commit `5f11c69`, main model `gemini-3.8-flash` with fallback `gemini-3.5-flash-lite`). The run's stamp says `dirty: true`; see `docs/ASSUMPTIONS.md`.

The eval world has a frozen clinic clock (Tuesday 1 December 2026, 09:00 America/Denver) and a fresh database per run, so dates and codes are stable. Patients confirm by typing; the web widget's Confirm buttons commit without a model call and are covered by the deterministic and Playwright tests.

These files are generated: run `make transcripts`. A test fails if they drift from the committed eval results. The full eval report is `test-results/evals/summary.md` (method in `docs/EVALS.md`).

| # | Flow | Transcript | Eval item |
|---|---|---|---|
| 1 | Booking | [Booking a Follow-up Visit](01-booking.md) | `booking/follow-up-thursday[formal]` |
| 2 | Cancelling | [Cancelling with name and date of birth](02-cancel.md) | `cancel/by-name-and-dob` |
| 3 | Rescheduling | [Rescheduling to another day](03-reschedule.md) | `reschedule/same-type[casual]` |
| 4 | Confirming | [Confirming attendance](04-confirm.md) | `confirm/attendance` |
| 5 | Insurance | [Asking whether Aetna is accepted](05-insurance.md) | `insurance/accepted-aetna[formal]` |
| 6 | FAQ | [Asking for office hours](06-faq.md) | `faq/hours[formal]` |
| 7 | Edge case | [Changing a Follow-up into an Annual Physical](07-edge-case-type-change.md) | `reschedule/type-change-explained-and-replaced` |
