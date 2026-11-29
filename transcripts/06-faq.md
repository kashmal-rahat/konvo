# 6. Asking for office hours

| | |
|---|---|
| Flow | FAQ |
| Eval item | `faq/hours[formal]`, run 1 (passed) |
| Agent commit | `5f11c69` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Model(s) that answered | `gemini-3.5-flash-lite`, `gemini-3.8-flash` |
| Grading | 7/7 deterministic checks passed; judge criteria passed: `facts_match_data` |

**What it shows:** Office hours and closed dates come from `get_clinic_info` (the seed data), shown in the clinic's time zone.

Tool calls are shown as `→ call` and `← result`. Long results are cut with `…`.
All names, dates of birth and codes are synthetic.

---

**Patient:**

> What are your office hours?

```text
→ get_clinic_info({'topic': 'hours'})
← {'status': 'ok', 'topic': 'hours', 'hospital_name': 'Riverbend General Hospital', 'department': 'Outpatient Scheduling', 'time_zone': 'America/Denver', 'office_hours': {'monday': {'open': '08:00:00', 'close': '17:00:00'}, 'tuesday': {'open': '08:00:00', 'close': '17:00:00'}, 'wednesday': {'open': '08:00:00', 'close': '17:00:00'}, 'thursday': {'open': '08:00:00', 'close': '19:00:00'}, 'friday': {'open': '08:00:00', 'close': '17:00:00'}, 'saturday': {'open': '09:00:00', 'close': '13:00:00'}, 'sunday': None, 'closed_dates': ['2026-12-25', '2027-01-01'], 'notes': 'An appointment must start and end…
```

**Assistant:**

> The Outpatient Scheduling office hours at Riverbend General Hospital are:
>
> - **Monday, Tuesday, Wednesday, Friday:** 8:00 AM – 5:00 PM MST
> - **Thursday:** 8:00 AM – 7:00 PM MST
> - **Saturday:** 9:00 AM – 1:00 PM MST
> - **Sunday:** Closed
>
> Please note that the clinic is closed on **December 25, 2026** and **January 1, 2027**.
>
> How can I help you today?
