# 2. Cancelling with name and date of birth

| | |
|---|---|
| Flow | Cancelling |
| Eval item | `cancel/by-name-and-dob`, run 1 (passed) |
| Agent commit | `5f11c69` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Model(s) that answered | `gemini-3.5-flash-lite`, `gemini-3.8-flash` |
| Grading | 7/7 deterministic checks passed |

**What it shows:** The patient is verified by name and date of birth (`verify_patient`) before anything about the appointment is shown. The cancellation is read back and needs an explicit yes.

Tool calls are shown as `→ call` and `← result`. Long results are cut with `…`.
All names, dates of birth and codes are synthetic.

---

**Patient:**

> Hi, I'd like to cancel my upcoming appointment.

**Assistant:**

> I can help you cancel your appointment. To get started, could you please provide your 8-character confirmation code, or your full name and date of birth?

**Patient:**

> Morgan Lee, born 1975-09-30

```text
→ verify_patient({'patient_name': 'Morgan Lee', 'patient_dob': '1975-09-30'})
← {'status': 'ok', 'appointments': [{'appointment_id': '01a23255-9800-7328-9d66-2d80075fa673', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-04T10:00:00-07:00', 'ends_at': '2026-12-04T10:30:00-07:00', 'display_time': 'Fri Dec 4, 2026, 10:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 1, 'confirmation_code_last4': 'M2XD'}]}
→ propose_cancellation({'appointment_id': '01a23255-9800-7328-9d66-2d80075fa673'})
← {'status': 'pending_confirmation', 'pending_action_id': 'CFIG-TSCHc4KFR9EuxGccg', 'action_type': 'cancel', 'readback': 'Cancel Follow-up Visit on Fri Dec 4, 2026, 10:00 AM MST.', 'advisory_note': None, 'expires_at': '2026-12-01T16:10:00+00:00'}
```

**Assistant:**

> I have prepared the cancellation for your **Follow-up Visit** on **Fri Dec 4, 2026, 10:00 AM MST**.
>
> Please click **Confirm** or reply "yes" if you would like me to cancel this appointment.

**Patient:**

> Yes, please go ahead.

```text
→ commit_pending_action({'pending_action_id': 'CFIG-TSCHc4KFR9EuxGccg'})
← {'status': 'ok', 'action_type': 'cancel', 'appointment': {'appointment_id': '01a23255-9800-7328-9d66-2d80075fa673', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-04T10:00:00-07:00', 'ends_at': '2026-12-04T10:30:00-07:00', 'display_time': 'Fri Dec 4, 2026, 10:00 AM MST', 'status': 'cancelled', 'is_past': False, 'version': 2, 'confirmation_code_last4': 'M2XD'}}
```

**Assistant:**

> Your **Follow-up Visit** on **Fri Dec 4, 2026, 10:00 AM MST** has been successfully cancelled.
>
> If there is anything else I can help you with, please let me know!
