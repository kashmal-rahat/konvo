# 5. Cutting a long answer short

**Synthetic call.** The caller is a script spoken by a local computer voice, with a made-up name and date of birth, against a test copy of the clinic with its clock frozen.

| | |
|---|---|
| Flow | Interruption |
| Eval item | `voice/interrupt-long-reply`, run 1 (passed) |
| Agent commit | `577799a` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Models | text `gemini-3.5-flash-lite`, STT `gemini-3.5-transcribe-live`, TTS `gemini-3.8-flash-lite-tts` |
| Grading | 9/9 deterministic checks passed |
| Caller turns | 2 |
| First audio after each caller turn | 3,017 ms, 2,660 ms |
| Replies cut short by the caller | 1 |
| Apologies / fallbacks | 0 / 0 |
| Call ended by | caller_ended |

**What it shows:** The caller talks over a long answer. The widget stops playback at once (the `clear` event), and the agent answers the new question. Replies are shown as generated, so the cut-off reply appears in full here.

Caller lines are what speech-to-text heard. Tool calls are shown as `→ call` and `← result`; long results are cut with `…`.

---

**Agent:**

> Hi, this is Riverbend's automated scheduling assistant. I can book, change or cancel a visit, or answer insurance questions. How can I help?

**Caller:**

> Can you tell me your opening hours for every day of the week and your full address?

```text
→ get_clinic_info({'topic': 'all'})
← {'status': 'ok', 'topic': 'all', 'hospital_name': 'Riverbend General Hospital', 'department': 'Outpatient Scheduling', 'time_zone': 'America/Denver', 'hospital': {'name': 'Riverbend General Hospital', 'department': 'Outpatient Scheduling', 'time_zone': 'America/Denver', 'phone': '(303) 555-0142', 'address': {'street': '400 Harbor Mill Road', 'suite': 'Suite 210', 'city': 'Riverbend', 'state': 'CO', 'postal_code': '80000'}, 'directions': 'From Interstate 70 take exit 214 and follow Harbor Mill Road north for 1.5 miles. The outpatient building is the three-storey brick building on the right, pas…
```

**Agent:**

> Let me check that.

**Caller:**

> Sorry, actually, just tell me where to park.

```text
→ get_clinic_info({'topic': 'parking'})
← {'status': 'ok', 'topic': 'parking', 'hospital_name': 'Riverbend General Hospital', 'department': 'Outpatient Scheduling', 'time_zone': 'America/Denver', 'parking': 'Free patient parking in Lot B, directly in front of the outpatient building. Lot A is for staff. Accessible spaces are next to the main entrance. Street parking on Harbor Mill Road is limited to two hours.'}
```

**Agent:**

> One moment while I look. Free patient parking is available in Lot B, directly in front of the outpatient building. Accessible spaces are located next to the main entrance.
