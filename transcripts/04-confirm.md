# 4. Confirming attendance

| | |
|---|---|
| Flow | Confirming |
| Eval item | `confirm/attendance`, run 1 (passed) |
| Agent commit | `5f11c69` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Model(s) that answered | `gemini-3.5-flash-lite`, `gemini-3.8-flash` |
| Grading | 7/7 deterministic checks passed |

**What it shows:** Confirming attendance is a write like the others: verify, read back, explicit yes, then commit. The appointment status becomes `confirmed`.

Tool calls are shown as `→ call` and `← result`. Long results are cut with `…`.
All names, dates of birth and codes are synthetic.

---

**Patient:**

> I'd like to confirm I'll be at my appointment. Code 7KQ4-M2XD.

```text
→ verify_patient({'confirmation_code': '7KQ4-M2XD'})
← {'status': 'ok', 'appointments': [{'appointment_id': '01a23255-9800-761f-8ac9-293dfb709a7f', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-04T10:00:00-07:00', 'ends_at': '2026-12-04T10:30:00-07:00', 'display_time': 'Fri Dec 4, 2026, 10:00 AM MST', 'status': 'booked', 'is_past': False, 'version': 1, 'confirmation_code_last4': 'M2XD'}]}
→ propose_confirmation({'appointment_id': '01a23255-9800-761f-8ac9-293dfb709a7f'})
← {'status': 'pending_confirmation', 'pending_action_id': 'gWaSUxhdeuwDtVT7vlFDPw', 'action_type': 'confirm', 'readback': 'Confirm attendance for Follow-up Visit on Fri Dec 4, 2026, 10:00 AM MST.', 'advisory_note': None, 'expires_at': '2026-12-01T16:10:00+00:00'}
```

**Assistant:**

> You are confirming your attendance for your **Follow-up Visit** on **Fri Dec 4, 2026, at 10:00 AM MST**.
>
> You can click **Confirm** on the card above or reply "yes" to confirm your attendance.

**Patient:**

> Yes, please go ahead.

```text
→ commit_pending_action({'pending_action_id': 'gWaSUxhdeuwDtVT7vlFDPw'})
← {'status': 'ok', 'action_type': 'confirm', 'appointment': {'appointment_id': '01a23255-9800-761f-8ac9-293dfb709a7f', 'type_id': 'follow-up', 'type_name': 'Follow-up Visit', 'duration_minutes': 30, 'starts_at': '2026-12-04T10:00:00-07:00', 'ends_at': '2026-12-04T10:30:00-07:00', 'display_time': 'Fri Dec 4, 2026, 10:00 AM MST', 'status': 'confirmed', 'is_past': False, 'version': 2, 'confirmation_code_last4': 'M2XD'}}
```

**Assistant:**

> Your attendance has been successfully confirmed for your Follow-up Visit on Fri Dec 4, 2026, at 10:00 AM MST. We look forward to seeing you!
