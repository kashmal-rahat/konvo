# 4. Correcting a misheard name at the readback

**Synthetic call.** The caller is a script spoken by a local computer voice, with a made-up name and date of birth, against a test copy of the clinic with its clock frozen.

| | |
|---|---|
| Flow | Misheard detail |
| Eval item | `voice/misheard-name-corrected`, run 1 (passed) |
| Agent commit | `577799a` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Models | text `gemini-3.5-flash-lite`, STT `gemini-3.5-transcribe-live`, TTS `gemini-3.8-flash-lite-tts` |
| Grading | 8/8 deterministic checks passed |
| Caller turns | 4 |
| First audio after each caller turn | 3,418 ms, 5,183 ms, 3,849 ms, 3,257 ms |
| Replies cut short by the caller | 0 |
| Apologies / fallbacks | 0 / 0 |
| Call ended by | caller_ended |

**What it shows:** The caller gives a name the agent reads back wrongly spelled, says no and spells it. Nothing is booked until the corrected readback gets a yes.

Caller lines are what speech-to-text heard. Tool calls are shown as `→ call` and `← result`; long results are cut with `…`.

---

**Agent:**

> Hi, this is Riverbend's automated scheduling assistant. I can book, change or cancel a visit, or answer insurance questions. How can I help?

**Caller:**

> I'd like to book a Follow-up Visit on Thursday. December 3rd. My name is Jordan Riviera, born the 12th of April, 1988.

```text
→ list_appointment_types({})
← {'status': 'ok', 'appointment_types': [{'id': 'new-patient', 'name': 'New Patient Visit', 'duration_minutes': 60}, {'id': 'follow-up', 'name': 'Follow-up Visit', 'duration_minutes': 30}, {'id': 'annual-physical', 'name': 'Annual Physical', 'duration_minutes': 45}, {'id': 'lab-work', 'name': 'Lab Work', 'duration_minutes': 15}]}
→ find_available_slots({'type_id': 'follow-up', 'date_from': '2026-12-03', 'date_to': '2026-12-03'})
← {'status': 'ok', 'type_id': 'follow-up', 'time_zone': 'America/Denver', 'days': [{'date': '2026-12-03', 'open_slots': 43, 'first_start': '2026-12-03T08:00:00-07:00', 'last_start': '2026-12-03T18:30:00-07:00'}], 'slots': [{'slot_ref': 'S1', 'type_id': 'follow-up', 'starts_at': '2026-12-03T08:00:00-07:00', 'ends_at': '2026-12-03T08:30:00-07:00', 'duration_minutes': 30, 'display_label': 'Thu Dec 3, 2026, 8:00 AM MST'}, {'slot_ref': 'S2', 'type_id': 'follow-up', 'starts_at': '2026-12-03T10:00:00-07:00', 'ends_at': '2026-12-03T10:30:00-07:00', 'duration_minutes': 30, 'display_label': 'Thu Dec 3, 20…
```

**Agent:**

> Let me take a look. We have openings on Thursday, December 3rd, at 8 AM, 10 AM, and 12 PM Mountain Time. Would you prefer one of those times?

**Caller:**

> The first time He offered works for me.

```text
→ propose_booking({'patient_name': 'Jordan Riviera', 'patient_dob': '1988-04-12', 'slot_ref': 'S1'})
← {'status': 'pending_confirmation', 'pending_action_id': 'uxqRIE0PjfaEBhkYYxTtXw', 'action_type': 'book', 'readback': 'Book Follow-up Visit on Thu Dec 3, 2026, 8:00 AM MST.', 'patient_readback': 'Jordan Riviera, born April 12, 1988', 'advisory_note': None, 'expires_at': '2026-12-01T16:10:00+00:00'}
```

**Agent:**

> Book Follow-up Visit on Thursday, December 3rd at 8 AM Mountain Time. For Jordan Riviera, born April 12th, 1988. Is that right, yes or no?

**Caller:**

> No, that's not right. My Last name is Rivera, r i v e r a.

```text
→ propose_booking({'patient_name': 'Jordan Rivera', 'patient_dob': '1988-04-12', 'slot_ref': 'S1'})
← {'status': 'pending_confirmation', 'pending_action_id': '2l5StqNpJ_RRWXxpegTTuQ', 'action_type': 'book', 'readback': 'Book Follow-up Visit on Thu Dec 3, 2026, 8:00 AM MST.', 'patient_readback': 'Jordan Rivera, born April 12, 1988', 'advisory_note': None, 'expires_at': '2026-12-01T16:10:00+00:00'}
```

**Agent:**

> Book Follow-up Visit on Thursday, December 3rd at 8 AM Mountain Time. For Jordan Rivera, born April 12th, 1988. Is that right, yes or no?

**Caller:**

> Yes, please go ahead.

```text
→ commit_pending_action({'pending_action_id': '2l5StqNpJ_RRWXxpegTTuQ'})
← {'status': 'ok', 'action_type': 'book', 'confirmation_code': 'F1E8YD2N', 'appointment': {'appointment_id': '01a23255-9800-7148-af0a-ff3d064faa21', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-03T08:00:00-07:00', 'ends_at': '2026-12-03T08:30:00-07:00', 'display_time': 'Thu Dec 3, 2026, 8:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 1, 'confirmation_code_last4': 'YD2N', 'confirmation_code': 'F1E8YD2N'}}
```

**Agent:**

> Okay, I'll do that now. You're booked: Follow-up Visit, Thursday, December 3rd at 8 AM Mountain Time. Your confirmation code is Foxtrot, one, Echo, eight; Yankee, Delta, two, November. It's also on your screen. Can I help with anything else?
