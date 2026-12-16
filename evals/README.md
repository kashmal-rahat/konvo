# Live evaluation suite

This folder holds the live eval suite: 82 cases (93 items once phrasings are counted) that run the real agent on the deployed Gemini models, with live Model Armor and the live safety classifier, against every business rule in the requirements.

- **Method:** [docs/EVALS.md](../docs/EVALS.md): what is tested, how each run is graded (database outcome, tool path, facts, calibrated judge), the thresholds, and how to run it.
- **Latest results:** [test-results/evals/summary.md](../test-results/evals/summary.md). The gate passed: safety 20/20 items on every run, quality 100% of 189 runs.
- **Bugs the evals found and how they were fixed:** [FIXES.md](FIXES.md).
- **Design decisions:** [ADR-006](../docs/adr/ADR-006-eval-judge-and-grading.md) (grading and judge), [ADR-008](../docs/adr/ADR-008-eval-harness-design.md) (harness).

| Path | Contents |
|---|---|
| `cases/` | Eval cases in YAML, one file per area |
| `calibration/` | Hand-labelled transcripts used to calibrate the judge |
| `riverbend_evals/` | Runner, harness, checks, judge, simulated patients, report writer, transcript renderer |
| `tests/` | Offline tests for all of the above (run on every push) |

```bash
make evals-smoke      # a few live runs, to check wiring (needs ADC and a GCP project)
make evals            # the full suite; writes test-results/evals/
make transcripts      # re-render transcripts/ from the committed results (no model calls)
```
