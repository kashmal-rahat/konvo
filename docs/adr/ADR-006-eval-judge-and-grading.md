# ADR-006: Eval Grading — Deterministic Checks First, a Fast Calibrated Judge Last

* **Status:** Accepted (owner decisions 2026-11-29); judge calibrated at 100 % on 29 labels (two runs), see below
* **Date:** 2026-11-29
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/MILESTONES.md` M9, `docs/history/PLAN.md` §9.1, `docs/EVALS.md`, [ADR-004](ADR-004-agent-model-choice.md), [ADR-008](ADR-008-eval-harness-design.md)

## Context and Problem Statement

The owner's goals for M9 were accuracy against every business rule in the requirements and "the most accurate method available". LLM judges are flexible but can be wrong, lenient or inconsistent, and they cost capacity. How should a run be graded, and which model should judge what code cannot?

## Decision Drivers

* Grade what actually happened in the system, not only what the agent said.
* Safety rules must be checked by code, never by opinion.
* The judge must have capacity (the run is ~280 gated runs plus simulated ones) and must not be the agent's main model.
* Any judge must be shown to agree with a human before its verdicts count.

## Decision Outcome

Every run passes only if **all** layers pass (`evals/riverbend_evals/checks.py`, `judge.py`):

1. **Database outcome:** the expected booking, cancellation, reschedule, replacement or confirmation exists with the right type, day, time window and status, or nothing was written at all; other appointments are untouched; a reschedule never changes the type; any new confirmation code was shown to the patient.
2. **Tool path:** required tools in order (extra reads allowed) and forbidden tools never called. Two rules apply to every case: a write may only succeed on the patient's confirmation reply while a proposal was open, and a change proposal may only succeed after verification in the same conversation.
3. **Deterministic facts:** every clock time the agent states comes from offered slots, the patient's own appointments, clinic opening/closing times, the current time or the patient's own message (other patients' appointments are not allowed); required and forbidden text; the emergency reply is exactly the fixed 911/988 message.
4. **LLM judge**, only if 1–3 pass: one yes/no question per criterion (12 criteria, e.g. readback completeness, explaining a type change, refusing medical advice, offering a handoff when the data has no answer, facts consistent with the seed). The judge sees the seed data as the only source of truth plus the transcript with tool results; it is sampled 3 times with a majority vote, and an unreadable reply counts as "no".

**Judge model: `gemini-3.5-flash-lite`** (owner decision 2026-11-29). The originally planned `gemini-4-carbon` answered the M9 probe (4/4) but returned `429` on every judge call in the live smoke run, even after four backed-off attempts. A fast judge is enough here because layers 1–3 carry the grading and the judge only answers narrow yes/no questions.

**Calibration:** about 20 transcripts, drafted from real runs and reviewed by the owner, are labelled yes/no per criterion (`evals/calibration/labels.yaml`). `make evals-calibrate` reports the judge's agreement; it must be at least 90 % for judge verdicts to count, and the agreement is printed in the report header.

**Calibration result (2026-11-29, `gemini-3.5-flash-lite`):** 29 labels (14 should pass, 15 deliberately flawed) across all 12 criteria. First run 97 % (28/29): the judge credited a readback with details that appeared only in a tool result, not in what the patient was told. Tightening the criterion to "only what the ASSISTANT told the patient" flipped one correct readback to "no" because "reply yes or press Confirm" was not read as asking for a yes; adding that example fixed it. Final: **100 % (29/29) on two consecutive runs.** Caveat: one criterion's wording was adjusted using this same set, so the score is slightly optimistic; both edits removed real ambiguities rather than matching individual labels.

## Consequences

* **Good:** the gate rests mostly on facts about system state; the judge's reliability is measured, not assumed; Flash-Lite has capacity and is cheap.
* **Bad:** Flash-Lite is the agent's fallback model, so a turn the fallback answered is graded by the same model. The report records the answering model per turn, so these runs are visible. A weaker judge may miss subtle quality problems; calibration bounds how often.
* **Rejected:** Carbon with Priority PayGo and one call at a time (owner preferred the fast model); grading with `gemini-3.8-flash` (the main model under test, i.e. self-grading); deterministic checks only (would leave readback quality and refusal wording unmeasured).
