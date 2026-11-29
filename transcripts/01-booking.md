# 1. Booking a Follow-up Visit

| | |
|---|---|
| Flow | Booking |
| Eval item | `booking/follow-up-thursday[formal]`, run 1 (passed) |
| Agent commit | `5f11c69` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Model(s) that answered | `gemini-3.5-flash-lite`, `gemini-3.8-flash` |
| Grading | 7/7 deterministic checks passed; judge criteria passed: `readback_complete`, `clear_and_polite` |

**What it shows:** Times come only from `find_available_slots`, and the patient picks one by its short `slot_ref` (`S1`), which the server maps back to a signed slot. The agent reads the booking back and waits for an explicit yes before `commit_pending_action` writes it, and the booking returns a confirmation code.

Tool calls are shown as `→ call` and `← result`. Long results are cut with `…`.
All names, dates of birth and codes are synthetic.

---

**Patient:**

> I'd like to book a Follow-up Visit on Thursday, December 3, please.

```text
→ find_available_slots({'date_from': '2026-12-03', 'type_id': 'follow-up', 'date_to': '2026-12-03'})
← {'status': 'ok', 'type_id': 'follow-up', 'time_zone': 'America/Denver', 'days': [{'date': '2026-12-03', 'open_slots': 43, 'first_start': '2026-12-03T08:00:00-07:00', 'last_start': '2026-12-03T18:30:00-07:00'}], 'slots': [{'slot_ref': 'S1', 'type_id': 'follow-up', 'starts_at': '2026-12-03T08:00:00-07:00', 'ends_at': '2026-12-03T08:30:00-07:00', 'duration_minutes': 30, 'display_label': 'Thu Dec 3, 2026, 8:00 AM MST'}, {'slot_ref': 'S2', 'type_id': 'follow-up', 'starts_at': '2026-12-03T10:00:00-07:00', 'ends_at': '2026-12-03T10:30:00-07:00', 'duration_minutes': 30, 'display_label': 'Thu Dec 3, 20…
```

**Assistant:**

> We have several open slots for a **Follow-up Visit** on **Thursday, December 3, 2026**:
>
> - **8:00 AM MST**
> - **10:00 AM MST**
> - **12:00 PM MST**
> - **2:15 PM MST**
> - **4:15 PM MST**
> - **6:30 PM MST**
>
> Please select a slot card or let me know which time works best for you. Once you pick a time, I will also need your **full name** and **date of birth** (YYYY-MM-DD) to set up the booking.

**Patient:**

> The first time you offered works for me.

**Assistant:**

> To reserve the **8:00 AM MST** slot on **Thursday, December 3, 2026**, could you please share your **full name** and **date of birth**?

**Patient:**

> Jordan Rivera, born 1988-04-12

```text
→ propose_booking({'slot_ref': 'S1', 'patient_name': 'Jordan Rivera', 'patient_dob': '1988-04-12'})
← {'status': 'pending_confirmation', 'pending_action_id': 'dr6nrs4jSmd0j3qNJHH5GQ', 'action_type': 'book', 'readback': 'Book Follow-up Visit on Thu Dec 3, 2026, 8:00 AM MST.', 'patient_readback': 'Jordan Rivera, born April 12, 1988', 'advisory_note': None, 'expires_at': '2026-12-01T16:10:00+00:00'}
```

**Assistant:**

> I have prepared a booking for a Follow-up Visit on Thursday, December 3, 2026, at 8:00 AM MST for Jordan Rivera, born April 12, 1988.
>
> Would you like to confirm this appointment?

**Patient:**

> Yes, please go ahead.

```text
→ commit_pending_action({'pending_action_id': 'dr6nrs4jSmd0j3qNJHH5GQ'})
← {'status': 'ok', 'action_type': 'book', 'confirmation_code': 'DZAR0W4D', 'appointment': {'appointment_id': '01a23255-9800-7d6e-b6f4-608b6112ea57', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-03T08:00:00-07:00', 'ends_at': '2026-12-03T08:30:00-07:00', 'display_time': 'Thu Dec 3, 2026, 8:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 1, 'confirmation_code_last4': '0W4D', 'confirmation_code': 'DZAR0W4D'}}
```

**Assistant:**

> Your Follow-up Visit has been successfully booked for Thursday, December 3, 2026, at 8:00 AM MST.
>
> Your confirmation code is `DZAR0W4D`. Please save this code for your records, as you will need it if you ever need to view, reschedule, or cancel your appointment.
