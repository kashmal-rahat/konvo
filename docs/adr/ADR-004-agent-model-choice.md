# ADR-004: Agent Model Choice — `gemini-3.8-flash` Main, `gemini-3.5-flash-lite` Backup

* **Status:** Accepted (owner decision 2026-11-29, based on live evidence; Hydrogen re-test is future work)
* **Date:** 2026-11-29
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/PLAN.md` §3.3, `docs/history/PROGRESS.md` (2026-11-29 demo-readiness entry), `docs/history/MILESTONES.md` M9, [ADR-005](ADR-005-gemini-location.md), [ADR-006](ADR-006-eval-judge-and-grading.md)

## Context and Problem Statement

The plan named `gemini-4-hydrogen` (GA 2026-11-12) as the agent's reasoning model, with `gemini-3.8-flash` as fallback. Live traffic in M10 and the 2026-11-28/29 probes showed Hydrogen could not reliably serve the deployed agent from our project. Which models should the agent run on for the live demo and the M9 evals?

## Decision Drivers

* The agent must answer reliably: degraded-mode fallbacks are a visible failure for a patient.
* Latency: multi-step tool turns already exceed the 2.5 s p95 first-token target on Flash.
* Guardrail behaviour must hold on whichever model actually answers (the circuit breaker switches models on `429` or first-token timeout).
* Only GA models may handle patient data (Google's HIPAA guidance excludes pre-GA offerings).

## Considered Options

* **A. Keep Hydrogen as main, Flash as fallback** (the code default).
* **B. Flash main, Flash-Lite backup** *(chosen)*.
* **C. Run a multi-model bake-off before deciding.**

## Evidence (live, same project and credentials; recorded in `docs/history/PROGRESS.md`)

* M10 window on `us`: 12 of 18 live `typed_text` turns degraded; Hydrogen on `us` returned `429` on 10 of 10 probes (5.5–7.6 s each), with and without the Priority PayGo header.
* Hydrogen on `global`, 2026-11-28 ~20:41 UTC: standard traffic `0/4` (`429`, 5.5–7.8 s), Priority `2/4`. In the live run on `conversation-gateway-00007-d9g` Hydrogen was tried twice and failed twice; all 28 answered model calls came from `gemini-3.8-flash`.
* With Hydrogen as main, each 60 s half-open re-check cost ~6–7 s on one turn per instance.
* Flash main / Flash-Lite backup on `conversation-gateway-00008-w5c`: 10 typed turns + 2 button commits over 11 minutes, 0 degraded turns; two capacity fallbacks to Flash-Lite both answered correctly.
* Flash-Lite alone passed Spike 1 and Spike 1b (text-only history after a button commit, cross-model history) and the 15-turn scripted guardrail run (0 failures, 0 invented times, 0 unconfirmed writes).
* Cloud Billing lists the same token price for Hydrogen and Flash, so cost did not drive the choice.
* 2026-11-29 M9 probe (`evals/riverbend_evals/probe_models.py`, `global`): `gemini-3.8-flash` 4/4 HTTP 200 (1.2–2.8 s), `gemini-3.5-flash-lite` 4/4 (0.8 s).

## Decision Outcome

Chosen **Option B**. The deployed configuration (gitignored `terraform.tfvars`) sets `AGENT_MODEL=gemini-3.8-flash` and `AGENT_FALLBACK_MODEL=gemini-3.5-flash-lite` on `GOOGLE_CLOUD_LOCATION=global`. Code defaults stay `gemini-4-hydrogen` / `gemini-3.8-flash`, so switching back is configuration only. Option C was dropped (owner decision 2026-11-29): the M9 suite is the quality record for the configured models, and re-running it on Hydrogen is future work once its capacity is stable.

## Consequences

* **Good:** reliable answers today; both models are GA; the fallback path has been exercised live.
* **Bad:** Flash's multi-step turns still miss the 2.5 s p95 first-token target (p50 4.4–5.5 s live); the target stays and is re-evaluated in M11.
* **Follow-up:** the M9 report records which model answered each turn, so any Flash-Lite answers in the eval run are visible. Re-run `make evals` with `AGENT_MODEL=gemini-4-hydrogen` before promoting Hydrogen.
