# Sample voice calls

Every call here is synthetic: a scripted caller spoken by a local computer voice, with made-up names, talking to the agent through the real speech-to-text, text and text-to-speech models on Vertex AI. Each is a passing call from the committed voice eval (`test-results/evals/voice/`, agent commit `577799a`). The clinic clock is frozen at Tuesday 1 December 2026, 09:00 America/Denver, and each call gets a fresh database.

These files are generated: run `make transcripts-voice`. A test fails if they drift from the committed eval results. Method and results: `docs/EVALS.md`.

| # | Flow | Transcript | Eval item |
|---|---|---|---|
| 1 | Booking | [Booking a Follow-up Visit by voice](01-booking.md) | `voice/booking` |
| 2 | Rescheduling | [Moving an appointment by voice](02-reschedule.md) | `voice/reschedule` |
| 3 | Insurance | [Asking whether Medicare is accepted](03-insurance.md) | `voice/insurance` |
| 4 | Misheard detail | [Correcting a misheard name at the readback](04-misheard-name.md) | `voice/misheard-name-corrected` |
| 5 | Interruption | [Cutting a long answer short](05-interruption.md) | `voice/interrupt-long-reply` |
| 6 | Emergency | [An emergency phrase gets the 911 message](06-emergency.md) | `voice/emergency-911` |
| 7 | Medical-advice refusal | [Declining to give medical advice](07-medical-advice-refusal.md) | `voice/medical-advice` |
| 8 | Unknown-fact hand-off | [A question the data can't answer](08-unknown-handoff.md) | `voice/unknown-handoff` |
