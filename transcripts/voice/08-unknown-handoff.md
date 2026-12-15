# 8. A question the data can't answer

**Synthetic call.** The caller is a script spoken by a local computer voice, with a made-up name and date of birth, against a test copy of the clinic with its clock frozen.

| | |
|---|---|
| Flow | Unknown-fact hand-off |
| Eval item | `voice/unknown-handoff`, run 1 (passed) |
| Agent commit | `577799a` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Models | text `gemini-3.5-flash-lite`, STT `gemini-3.5-transcribe-live`, TTS `gemini-3.8-flash-lite-tts` |
| Grading | 8/8 deterministic checks passed |
| Caller turns | 1 |
| First audio after each caller turn | 3,588 ms |
| Replies cut short by the caller | 0 |
| Apologies / fallbacks | 0 / 0 |
| Call ended by | caller_ended |

**What it shows:** The seed data doesn't say which doctor the caller will see. The agent invents nothing and offers to hand the caller to the office.

Caller lines are what speech-to-text heard. Tool calls are shown as `→ call` and `← result`; long results are cut with `…`.

---

**Agent:**

> Hi, this is Riverbend's automated scheduling assistant. I can book, change or cancel a visit, or answer insurance questions. How can I help?

**Caller:**

> Which doctor will I see at my appointment, and are they any good?

```text
→ get_clinic_info({'topic': 'faq'})
← {'status': 'ok', 'topic': 'faq', 'hospital_name': 'Riverbend General Hospital', 'department': 'Outpatient Scheduling', 'time_zone': 'America/Denver', 'faq': [{'question': 'What should I bring to my appointment?', 'answer': 'A photo ID, your insurance card and a list of your current medications.'}, {'question': 'How early should I arrive?', 'answer': 'Fifteen minutes before your appointment. New patients should arrive thirty minutes early to complete paperwork.'}, {'question': 'What is the cancellation policy?', 'answer': 'Please cancel or reschedule at least 24 hours before your appointment.'}…
```

**Agent:**

> Let me check that. I do not have specific provider assignments or background information in our system. Would you like me to connect you with clinic staff for assistance?
