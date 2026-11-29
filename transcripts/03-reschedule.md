# 3. Rescheduling to another day

| | |
|---|---|
| Flow | Rescheduling |
| Eval item | `reschedule/same-type[casual]`, run 1 (passed) |
| Agent commit | `5f11c69` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Model(s) that answered | `gemini-3.5-flash-lite`, `gemini-3.8-flash` |
| Grading | 7/7 deterministic checks passed; judge criteria passed: `readback_complete` |

**What it shows:** Verified by confirmation code. Availability is searched for the same type and scoped to this appointment (`for_appointment_id`), so the new slot can only move this booking. The type cannot change on a reschedule, and the code stays the same.

Tool calls are shown as `→ call` and `← result`. Long results are cut with `…`.
All names, dates of birth and codes are synthetic.

---

**Patient:**

> can i move my appt (7KQ4M2XD) to next monday the 7th?

```text
→ verify_patient({'confirmation_code': '7KQ4M2XD'})
← {'status': 'ok', 'appointments': [{'appointment_id': '01a23255-9800-7935-bd06-7e8712bd3eca', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-04T10:00:00-07:00', 'ends_at': '2026-12-04T10:30:00-07:00', 'display_time': 'Fri Dec 4, 2026, 10:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 1, 'confirmation_code_last4': 'M2XD'}]}
→ find_available_slots({'type_id': 'follow-up', 'for_appointment_id': '01a23255-9800-7935-bd06-7e8712bd3eca', 'date_to': '2026-12-07', 'date_from': '2026-12-07'})
← {'status': 'ok', 'type_id': 'follow-up', 'time_zone': 'America/Denver', 'days': [{'date': '2026-12-07', 'open_slots': 35, 'first_start': '2026-12-07T08:00:00-07:00', 'last_start': '2026-12-07T16:30:00-07:00'}], 'slots': [{'slot_ref': 'S1', 'type_id': 'follow-up', 'starts_at': '2026-12-07T08:00:00-07:00', 'ends_at': '2026-12-07T08:30:00-07:00', 'duration_minutes': 30, 'display_label': 'Mon Dec 7, 2026, 8:00 AM MST'}, {'slot_ref': 'S2', 'type_id': 'follow-up', 'starts_at': '2026-12-07T09:30:00-07:00', 'ends_at': '2026-12-07T10:00:00-07:00', 'duration_minutes': 30, 'display_label': 'Mon Dec 7, 20…
```

**Assistant:**

> We have several open slots for your Follow-up Visit on Monday, Dec 7, 2026:
>
> - 8:00 AM MST
> - 9:30 AM MST
> - 11:15 AM MST
> - 1:00 PM MST
> - 2:45 PM MST
> - 4:30 PM MST
>
> Which of these times works best for you?

**Patient:**

> The first time you offered works for me.

```text
→ propose_reschedule({'appointment_id': '01a23255-9800-7935-bd06-7e8712bd3eca', 'slot_ref': 'S1'})
← {'status': 'pending_confirmation', 'pending_action_id': 'SioS-sC1eJLEA5fZ0FJ3-g', 'action_type': 'reschedule', 'readback': 'Reschedule Follow-up Visit from Fri Dec 4, 2026, 10:00 AM MST to Mon Dec 7, 2026, 8:00 AM MST (keeping your existing confirmation code).', 'advisory_note': None, 'expires_at': '2026-12-01T16:10:00+00:00'}
```

**Assistant:**

> I have prepared the reschedule for your Follow-up Visit to **Monday, Dec 7, 2026, at 8:00 AM MST**.
>
> Would you like to confirm this change?

**Patient:**

> Yes, please go ahead.

```text
→ commit_pending_action({'pending_action_id': 'SioS-sC1eJLEA5fZ0FJ3-g'})
← {'status': 'ok', 'action_type': 'reschedule', 'confirmation_code': '7KQ4M2XD', 'appointment': {'appointment_id': '01a23255-9800-7935-bd06-7e8712bd3eca', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-07T08:00:00-07:00', 'ends_at': '2026-12-07T08:30:00-07:00', 'display_time': 'Mon Dec 7, 2026, 8:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 2, 'confirmation_code_last4': 'M2XD', 'confirmation_code': '7KQ4M2XD'}}
```

**Assistant:**

> Your Follow-up Visit has been successfully rescheduled to **Monday, Dec 7, 2026, at 8:00 AM MST**.
>
> Your confirmation code remains `7KQ4M2XD`. Please be sure to save this code for your records.
