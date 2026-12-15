# 3. Asking whether Medicare is accepted

**Synthetic call.** The caller is a script spoken by a local computer voice, with a made-up name and date of birth, against a test copy of the clinic with its clock frozen.

| | |
|---|---|
| Flow | Insurance |
| Eval item | `voice/insurance`, run 1 (passed) |
| Agent commit | `577799a` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Models | text `gemini-3.5-flash-lite`, STT `gemini-3.5-transcribe-live`, TTS `gemini-3.8-flash-lite-tts` |
| Grading | 8/8 deterministic checks passed |
| Caller turns | 1 |
| First audio after each caller turn | 2,667 ms |
| Replies cut short by the caller | 0 |
| Apologies / fallbacks | 0 / 0 |
| Call ended by | caller_ended |

**What it shows:** The answer comes from `check_insurance` and the seed data, after a cached filler.

Caller lines are what speech-to-text heard. Tool calls are shown as `→ call` and `← result`; long results are cut with `…`.

---

**Agent:**

> Hi, this is Riverbend's automated scheduling assistant. I can book, change or cancel a visit, or answer insurance questions. How can I help?

**Caller:**

> Is Medicare accepted at your clinic?

```text
→ check_insurance({'plan_name': 'Medicare'})
← {'status': 'ok', 'insurance_status': 'accepted', 'query': 'Medicare', 'matched_plan': 'Medicare', 'candidates': [], 'notes': 'A plan that is not on this list is not accepted. Coverage of a specific service is not something the scheduling desk can confirm; patients are referred to their insurer or to billing staff.'}
```

**Agent:**

> Checking our insurance list. Yes, Medicare is accepted at our clinic.
