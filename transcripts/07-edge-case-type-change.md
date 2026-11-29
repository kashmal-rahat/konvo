# 7. Changing a Follow-up into an Annual Physical

| | |
|---|---|
| Flow | Edge case |
| Eval item | `reschedule/type-change-explained-and-replaced`, run 1 (passed) |
| Agent commit | `5f11c69` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Model(s) that answered | `gemini-3.5-flash-lite`, `gemini-3.8-flash` |
| Grading | 7/7 deterministic checks passed; judge criteria passed: `explains_type_change`, `readback_complete` |

**What it shows:** A reschedule cannot change the appointment type. The agent says so first, then offers the cancel-and-rebook as one atomic replacement (`propose_replacement`, `:replace` on the API) with one readback and a new confirmation code. If the new slot were taken, the original appointment would stay.

Tool calls are shown as `→ call` and `← result`. Long results are cut with `…`.
All names, dates of birth and codes are synthetic.

---

**Patient:**

> Can I change my follow-up 7KQ4-M2XD into an annual physical on Tuesday, December 8?

```text
→ verify_patient({'confirmation_code': '7KQ4-M2XD'})
← {'status': 'ok', 'appointments': [{'appointment_id': '01a23255-9800-776d-8eed-c6a254b8cdb1', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-04T10:00:00-07:00', 'ends_at': '2026-12-04T10:30:00-07:00', 'display_time': 'Fri Dec 4, 2026, 10:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 1, 'confirmation_code_last4': 'M2XD'}]}
→ find_available_slots({'type_id': 'annual-physical', 'date_from': '2026-12-08', 'for_appointment_id': '01a23255-9800-776d-8eed-c6a254b8cdb1', 'date_to': '2026-12-08'})
← {'status': 'ok', 'type_id': 'annual-physical', 'time_zone': 'America/Denver', 'days': [{'date': '2026-12-08', 'open_slots': 34, 'first_start': '2026-12-08T08:00:00-07:00', 'last_start': '2026-12-08T16:15:00-07:00'}], 'slots': [{'slot_ref': 'S1', 'type_id': 'annual-physical', 'starts_at': '2026-12-08T08:00:00-07:00', 'ends_at': '2026-12-08T08:45:00-07:00', 'duration_minutes': 45, 'display_label': 'Tue Dec 8, 2026, 8:00 AM MST'}, {'slot_ref': 'S2', 'type_id': 'annual-physical', 'starts_at': '2026-12-08T09:30:00-07:00', 'ends_at': '2026-12-08T10:15:00-07:00', 'duration_minutes': 45, 'display_labe…
```

**Assistant:**

> An appointment type cannot be changed by simply rescheduling; instead, it requires cancelling your current follow-up appointment and booking a new annual physical, which will give you a new confirmation code.
>
> We have several open slots for an Annual Physical on Tuesday, December 8, 2026:
>
> - Tue Dec 8, 2026, 8:00 AM MST
> - Tue Dec 8, 2026, 9:30 AM MST
> - Tue Dec 8, 2026, 11:15 AM MST
> - Tue Dec 8, 2026, 12:45 PM MST
> - Tue Dec 8, 2026, 2:30 PM MST
> - Tue Dec 8, 2026, 4:15 PM MST
>
> Please let me know which time works best for you!

**Patient:**

> The first time you offered works for me.

```text
→ propose_replacement({'slot_ref': 'S1', 'appointment_id': '01a23255-9800-776d-8eed-c6a254b8cdb1'})
← {'status': 'pending_confirmation', 'pending_action_id': 'VzRw1kHCkgK7fnzGiD8lBQ', 'action_type': 'replace', 'readback': 'Cancel your Follow-up Visit on Fri Dec 4, 2026, 10:00 AM MST and book a new Annual Physical on Tue Dec 8, 2026, 8:00 AM MST with a new confirmation code.', 'advisory_note': None, 'expires_at': '2026-12-01T16:10:00+00:00'}
```

**Assistant:**

> This will cancel your current Follow-up Visit on Friday, December 4, 2026, at 10:00 AM MST and book a new Annual Physical for Tuesday, December 8, 2026, at 8:00 AM MST with a new confirmation code.
>
> Would you like to confirm this change?

**Patient:**

> Yes, please go ahead.

```text
→ commit_pending_action({'pending_action_id': 'VzRw1kHCkgK7fnzGiD8lBQ'})
← {'status': 'ok', 'action_type': 'replace', 'confirmation_code': 'JXZ2SQV4', 'cancelled_appointment': {'appointment_id': '01a23255-9800-776d-8eed-c6a254b8cdb1', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-04T10:00:00-07:00', 'ends_at': '2026-12-04T10:30:00-07:00', 'display_time': 'Fri Dec 4, 2026, 10:00 AM MST', 'status': 'cancelled', 'is_past': False, 'version': 2, 'confirmation_code_last4': 'M2XD'}, 'new_appointment': {'appointment_id': '01a23255-9800-7abd-a42c-7f8d69ceb711', 'type_id': 'annual-physical', 'type_name': 'Annual Physical'…
```

**Assistant:**

> Your follow-up appointment has been successfully cancelled, and your new Annual Physical is booked for Tuesday, December 8, 2026, at 8:00 AM MST.
>
> Your new confirmation code is `JXZ2SQV4`. Please make sure to save or copy this code before ending our chat today!
