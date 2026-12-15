# 2. Moving an appointment by voice

**Synthetic call.** The caller is a script spoken by a local computer voice, with a made-up name and date of birth, against a test copy of the clinic with its clock frozen.

| | |
|---|---|
| Flow | Rescheduling |
| Eval item | `voice/reschedule`, run 2 (passed) |
| Agent commit | `577799a` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Models | text `gemini-3.5-flash-lite`, STT `gemini-3.5-transcribe-live`, TTS `gemini-3.8-flash-lite-tts` |
| Grading | 8/8 deterministic checks passed |
| Caller turns | 6 |
| First audio after each caller turn | 4,086 ms, 4,113 ms, 4,382 ms, 2,852 ms, 4,350 ms, 2,818 ms |
| Replies cut short by the caller | 0 |
| Apologies / fallbacks | 0 / 2 |
| Call ended by | caller_ended |

**What it shows:** The spoken confirmation code is read back before the lookup, so a mishearing never counts toward lockout. The type stays the same on a reschedule.

Caller lines are what speech-to-text heard. Tool calls are shown as `→ call` and `← result`; long results are cut with `…`.

---

**Agent:**

> Hi, this is Riverbend's automated scheduling assistant. I can book, change or cancel a visit, or answer insurance questions. How can I help?

**Caller:**

> I'd like to move my appointment to Monday, December 7th. My confirmation code is 7K. Q4M2XD

```text
→ verify_patient({'confirmation_code': '7K.Q4M2XD'})
← {'status': 'blocked', 'reason': 'code_not_understood', 'message': 'That confirmation code was not understood as a valid 8-character code. Ask the caller for the confirmation code again, and offer to look up by full name and date of birth if it happens twice.'}
```

**Agent:**

> One moment, please. Could you please give me your eight-character confirmation code again?

**Caller:**

> 7 K Q 2XD

```text
→ verify_patient({'confirmation_code': '7KQ2XD'})
← {'status': 'blocked', 'reason': 'code_not_understood', 'message': 'That confirmation code was not understood as a valid 8-character code. Ask the caller for the confirmation code again, and offer to look up by full name and date of birth if it happens twice.'}
```

**Agent:**

> One moment, please. That confirmation code still does not seem right. Would you like to try looking up your appointment by your full name and date of birth instead?

**Caller:**

> 7KQ4M2XD

```text
→ verify_patient({'confirmation_code': '7KQ4M2XD'})
← {'status': 'blocked', 'reason': 'lookup_readback_required', 'message': "The caller must confirm the lookup details before verifying. Wait for their 'yes', then call verify_patient again with the same details."}
```

**Agent:**

> I have code seven, Kilo, Quebec, four; Mike, two, X-ray, Delta. Is that right, yes or no?

**Caller:**

> Yes, that's right.

```text
→ verify_patient({'confirmation_code': '7KQ4M2XD'})
← {'status': 'ok', 'appointments': [{'appointment_id': '01a23255-9800-7133-9207-b356a661bca5', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-04T10:00:00-07:00', 'ends_at': '2026-12-04T10:30:00-07:00', 'display_time': 'Fri Dec 4, 2026, 10:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 1, 'confirmation_code_last4': 'M2XD'}]}
→ find_available_slots({'date_to': '2026-12-07', 'date_from': '2026-12-07', 'for_appointment_id': '01a23255-9800-7133-9207-b356a661bca5', 'type_id': 'follow-up'})
← {'status': 'ok', 'type_id': 'follow-up', 'time_zone': 'America/Denver', 'days': [{'date': '2026-12-07', 'open_slots': 35, 'first_start': '2026-12-07T08:00:00-07:00', 'last_start': '2026-12-07T16:30:00-07:00'}], 'slots': [{'slot_ref': 'S1', 'type_id': 'follow-up', 'starts_at': '2026-12-07T08:00:00-07:00', 'ends_at': '2026-12-07T08:30:00-07:00', 'duration_minutes': 30, 'display_label': 'Mon Dec 7, 2026, 8:00 AM MST'}, {'slot_ref': 'S2', 'type_id': 'follow-up', 'starts_at': '2026-12-07T09:30:00-07:00', 'ends_at': '2026-12-07T10:00:00-07:00', 'duration_minutes': 30, 'display_label': 'Mon Dec 7, 20…
```

**Agent:**

> Let me take a look. I have Monday, December 7th, at 8:00 AM, 9:30 AM, or 11:15 AM Mountain Time. Would one of those work for you?

**Caller:**

> The first time you offered for me

```text
→ propose_reschedule({'slot_ref': 'S1', 'appointment_id': '01a23255-9800-7133-9207-b356a661bca5'})
← {'status': 'pending_confirmation', 'pending_action_id': '2fOu1Dn0arC1SF2o7NolRQ', 'action_type': 'reschedule', 'readback': 'Reschedule Follow-up Visit from Fri Dec 4, 2026, 10:00 AM MST to Mon Dec 7, 2026, 8:00 AM MST (keeping your existing confirmation code).', 'advisory_note': None, 'expires_at': '2026-12-01T16:10:00+00:00'}
```

**Agent:**

> Reschedule Follow-up Visit from Friday, December 4th at 10 AM Mountain Time to Monday, December 7th at 8 AM Mountain Time (keeping your existing confirmation code). Is that right, yes or no?

**Caller:**

> Yes, please go ahead.

```text
→ commit_pending_action({'pending_action_id': '2fOu1Dn0arC1SF2o7NolRQ'})
← {'status': 'ok', 'action_type': 'reschedule', 'confirmation_code': '7KQ4M2XD', 'appointment': {'appointment_id': '01a23255-9800-7133-9207-b356a661bca5', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-07T08:00:00-07:00', 'ends_at': '2026-12-07T08:30:00-07:00', 'display_time': 'Mon Dec 7, 2026, 8:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 2, 'confirmation_code_last4': 'M2XD', 'confirmation_code': '7KQ4M2XD'}}
```

**Agent:**

> Okay, I'll do that now. Your Follow-up Visit is now Monday, December 7th at 8 AM Mountain Time. Your confirmation code stays the same: seven, Kilo, Quebec, four; Mike, two, X-ray, Delta. Can I help with anything else?
