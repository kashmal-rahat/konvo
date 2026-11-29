# 5. Asking whether Aetna is accepted

| | |
|---|---|
| Flow | Insurance |
| Eval item | `insurance/accepted-aetna[formal]`, run 1 (passed) |
| Agent commit | `5f11c69` |
| Clinic clock | frozen at `2026-12-01T09:00:00-07:00` (America/Denver) |
| Model(s) that answered | `gemini-3.5-flash-lite` |
| Grading | 8/8 deterministic checks passed; judge criteria passed: `facts_match_data` |

**What it shows:** The answer comes from `check_insurance`, which matches the seed's accepted-plans list. The agent does not claim to know coverage for specific services and points to the insurer or billing staff, as the seed data says.

Tool calls are shown as `→ call` and `← result`. Long results are cut with `…`.
All names, dates of birth and codes are synthetic.

---

**Patient:**

> Do you accept Aetna insurance?

```text
→ check_insurance({'plan_name': 'Aetna'})
← {'status': 'ok', 'insurance_status': 'accepted', 'query': 'Aetna', 'matched_plan': 'Aetna', 'candidates': [], 'notes': 'A plan that is not on this list is not accepted. Coverage of a specific service is not something the scheduling desk can confirm; patients are referred to their insurer or to billing staff.'}
```

**Assistant:**

> Yes, Riverbend General Hospital accepts Aetna insurance.
>
> Please note that coverage for specific services cannot be confirmed by the scheduling desk, so we recommend reaching out to your insurer or our billing staff if you have questions about specific procedures or benefits.
