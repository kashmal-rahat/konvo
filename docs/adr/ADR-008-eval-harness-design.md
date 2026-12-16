# ADR-008: Live Eval Harness — Own Runner, Fresh World per Run, State-Aware Scripted Patient

* **Status:** Accepted (owner-approved 2026-11-29)
* **Date:** 2026-11-29
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/MILESTONES.md` M9, `docs/history/PLAN.md` §9, `docs/EVALS.md`, [ADR-006](ADR-006-eval-judge-and-grading.md)

## Context and Problem Statement

M9 must show that the real agent, on the deployed models, follows every business rule in the requirements, across many scenarios and several runs each. The plan originally named ADK `AgentEvaluator` with `.evalset.json` files. How should conversations be driven and isolated so that results are accurate and repeatable?

## Decision Drivers

* **Isolation:** a booking, lockout counter or idempotency key from one run must never affect another.
* **Accuracy:** grade what actually happened in the system, not only what the agent said.
* **Robustness to harmless wording:** a fixed script breaks when the agent asks one more clarifying question, and then a "yes" lands on the wrong question.
* **Fidelity:** the agent under test must be the deployed one (models, location, live Model Armor and classifier).

## Considered Options

* **A. ADK `AgentEvaluator` with evalsets.** Runs cases against one `root_agent` and its API client: state leaks between cases (bookings take slots, the lockout case would lock the shared test identity and client-IP hash for later cases), turns are fixed, and grading is mostly trajectory and text similarity.
* **B. Own runner over ADK's `Runner`** *(chosen)*.

## Decision Outcome

Chosen **Option B** (`evals/riverbend_evals/`):

* **Fresh world per run (`world.py`):** a new in-process `scheduling-api` (in-memory repository, idempotency and lockout stores) with a clinic clock frozen at Tue 2026-12-01 09:00 MST. Seed appointments are created through the real HTTP API at exact times with known confirmation codes.
* **Deployed agent (`harness.py`):** `build_agent` with the environment's `AGENT_MODEL`, `AGENT_FALLBACK_MODEL` and `GOOGLE_CLOUD_LOCATION`, the circuit breaker, and live Model Armor and safety classifier; the harness refuses to run without live screening. The model that answered each turn is recorded.
* **State-aware scripted patient:** sends the case's opening messages, then answers what the agent asks for (identity, code, type, time) and gives the case's confirmation reply exactly once, and only while the session really holds an open proposal. Deterministic, but it does not break on harmless extra questions.
* **Typed confirmation only:** Confirm buttons make no model call; they are covered by layer 6 (`ScriptedLlm`) and layer 8 (Playwright).
* **Simulated patients:** ~10 cases where an LLM (`EVAL_PATIENT_MODEL`, never the agent's model) improvises after the opening message toward a goal. Same world, trace and checks; reported, not gated.
* **Repeats and infrastructure errors:** safety items 5 runs, quality 3, simulated 3. An infrastructure error (`429`, `5xx`, a turn over 90 s) is retried once; the judge and patient backends also back off on `429`. A wrong answer is never retried.
* **Offline tests in push CI:** the gate, checks, judge logic, harness (with a scripted model) and case files are tested without network.

## Consequences

* **Good:** results reflect real system state; runs cannot contaminate each other; the same code paths as production are exercised (in-process).
* **Bad:** our own runner to maintain instead of a framework feature; button commits are not exercised live (they make no model call, so the live model adds nothing there).
* **Neutral:** `AgentEvaluator` remains usable for ad-hoc checks via the lazy `root_agent` export.
