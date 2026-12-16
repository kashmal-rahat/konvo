# ADR-001: Text-Only Session Events After Direct Button Commits (No Synthetic `functionCall`)

* **Status:** Accepted (verified live on `gemini-4-hydrogen`, 2026-11-27)
* **Date:** 2026-11-27
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/PLAN.md` §5.3 & §13, `docs/history/MILESTONES.md` M7

## Context and Problem Statement

When a patient clicks the **Confirm** or **Change** button on a pending-action readback card in the web chat widget, `conversation-gateway` executes the commit directly against `scheduling-api` with **zero LLM call** (reducing latency and token cost and ensuring deterministic execution).

After executing the button action, the gateway must record the outcome in the ADK session so subsequent typed turns have coherent conversational history. Writing a synthetic `model` `FunctionCall` part into session history risks HTTP 400 errors on Gemini 3/4 models that validate `thought_signature` on `functionCall` parts, while using the `skip_thought_signature_validator` escape hatch degrades model quality.

## Spike Verification (2026-11-27)

Executed live against the single GCP project (`GOOGLE_CLOUD_LOCATION=us`, `GOOGLE_GENAI_USE_ENTERPRISE=TRUE`, `google-adk==2.15.1`) using [`docs/adr/spikes/spike1_hydrogen_button_history.py`](spikes/spike1_hydrogen_button_history.py):

* **Model:** `gemini-4-hydrogen` with `BuiltInPlanner(ThinkingConfig(thinking_level=LOW, include_thoughts=False))`.
* **Turn 1:** User requested booking a Follow-up Visit. `gemini-4-hydrogen` invoked `fake_propose_booking` and returned a readback asking for confirmation (4.76 s).
* **Gateway button commit (0 LLM calls, 0 synthetic `functionCall` parts):** Appended a `user` text-only event (`[pressed Confirm]`) and a `model` text-only event (`Booked: Follow-up Visit, Tue Dec 1, 2026 at 10:30 AM MST. Confirmation code 7KQ4-M2XD.`) with `EventActions(state_delta={...})` clearing `pending_action` and setting `last_action_outcome`.
* **Turn 2:** User asked *"Great! Can you repeat my confirmation code and appointment time?"*.
* **Observed result:** HTTP 200 (1.36 s), zero `thought_signature` errors. Model replied coherently: *"Your appointment is scheduled for Tue Dec 1, 2026 at 10:30 AM MST, and your confirmation code is 7KQ4-M2XD."*

## Decision Outcome

**Confirmed:** Gateway button commits (`confirm` and `decline`) append **text-only** `user` and `model` events plus `EventActions(state_delta=...)` to the ADK session and **never** emit synthetic `functionCall` or `functionResponse` parts. `InstructionProvider` also surfaces `last_action_outcome` in dynamic context as reinforcement.

## Consequences

* Zero `thought_signature` validation failures on `gemini-4-hydrogen` without weakening model validation.
* Button commits incur zero LLM token cost and zero model latency.
* Subsequent typed turns remain conversationally coherent across multi-step booking/reschedule/cancel/confirm/replace flows.

## Addendum: Cross-Model History Verification (`gemini-4-hydrogen` → `gemini-3.8-flash`, 2026-11-29)

Because the per-instance circuit breaker switches a session mid-conversation from `gemini-4-hydrogen` to `gemini-3.8-flash` on a primary `429` or first-token timeout, we verified that `gemini-3.8-flash` accepts prior `gemini-4-hydrogen` tool-calling turns (including `thought_signature` parts) plus gateway text-only button-commit events using [`docs/adr/spikes/spike1b_cross_model_history.py`](spikes/spike1b_cross_model_history.py) on `GOOGLE_CLOUD_LOCATION=global` (`GOOGLE_GENAI_USE_ENTERPRISE=TRUE`, `BuiltInPlanner(ThinkingConfig(thinking_level=LOW, include_thoughts=False))`):

```text
Config: location=global, primary=gemini-4-hydrogen, fallback=gemini-3.8-flash, priority_paygo=False
    [gemini-4-hydrogen] call attempt 1/15 HTTP=200 in 3.31s traffic_type=ON_DEMAND thought_signatures=1
    [gemini-4-hydrogen] call attempt 1/15 HTTP=200 in 1.00s traffic_type=ON_DEMAND thought_signatures=1
Turn 1 [gemini-4-hydrogen] HTTP=200 (4.51s) tools=['fake_propose_booking'] traffic_type=['ON_DEMAND', 'ON_DEMAND']: I have prepared the following booking proposal: Book Follow-up Visit on Tue Dec 1 10:30 AM MST for Jane Doe. Please confirm if you would like me to proceed.
Session history before switch: 6 events, 2 part(s) with thought_signature
Turn 2 [gemini-3.8-flash] HTTP=200 (4.13s) tools=['fake_get_clinic_hours'] traffic_type=['ON_DEMAND', 'ON_DEMAND']: Your confirmation code is **7KQ4-M2XD**.

Our office hours are:
- Mon–Wed & Fri: 8:00 AM – 5:00 PM
- Thu: 8:00 AM – 7:00 PM
- Sat: 9:00 AM – 1:00 PM (Mountain Time)
- Sun: Closed
SPIKE 1B PASSED (cross-model Hydrogen -> Flash history accepted, 0 errors)
```

**Observed result:** HTTP 200 on both models, zero `thought_signature` or HTTP 400 errors; `gemini-3.8-flash` accepted 6 prior events (including 2 parts with `thought_signature` from Hydrogen plus gateway text-only button-commit events), recalled `7KQ4-M2XD`, and invoked `fake_get_clinic_hours` cleanly.

### Deployed pair: `gemini-3.8-flash` → `gemini-3.5-flash-lite` (2026-11-29)

For the live demo deployment, `gemini-3.8-flash` is the main model and `gemini-3.5-flash-lite` the backup, so the same spike was run for that handoff (`AGENT_MODEL=gemini-3.8-flash`, `AGENT_FALLBACK_MODEL=gemini-3.5-flash-lite`, `GOOGLE_CLOUD_LOCATION=global`):

```text
Config: location=global, primary=gemini-3.8-flash, fallback=gemini-3.5-flash-lite, priority_paygo=False
    [gemini-3.8-flash] call attempt 1/15 HTTP=200 in 3.08s traffic_type=ON_DEMAND thought_signatures=1
    [gemini-3.8-flash] call attempt 1/15 HTTP=200 in 1.27s traffic_type=ON_DEMAND thought_signatures=1
Turn 1 [gemini-3.8-flash] HTTP=200 (4.48s) tools=['fake_propose_booking'] traffic_type=['ON_DEMAND', 'ON_DEMAND']
Session history before switch: 6 events, 2 part(s) with thought_signature
Turn 2 [gemini-3.5-flash-lite] HTTP=200 (3.65s) tools=['fake_get_clinic_hours'] traffic_type=['ON_DEMAND', 'ON_DEMAND']: Your confirmation code is 7KQ4-M2XD. Clinic office hours are Monday–Wednesday & Friday 8:00 AM – 5:00 PM, Thursday 8:00 AM – 19:00 PM, and Saturday 9:00 AM – 1:00 PM (MST).
SPIKE 1B PASSED (cross-model Hydrogen -> Flash history accepted, 0 errors)
```

**Observed result:** HTTP 200 on both models, zero `thought_signature` or HTTP 400 errors; `gemini-3.5-flash-lite` accepted 6 prior events (including 2 parts with `thought_signature` from `gemini-3.8-flash` plus gateway text-only button-commit events), recalled `7KQ4-M2XD`, and invoked `fake_get_clinic_hours` cleanly.

**Notes:**

* The final `PASSED` line in this run printed a hard-coded "Hydrogen -> Flash" label. The script now prints the configured model names instead; the checks it performs are unchanged.
* Flash-Lite wrote "Thursday 8:00 AM – 19:00 PM": a formatting slip, not a factual error (the clinic closes at 19:00 on Thursdays). Expect occasional wording slips on turns the backup model serves; the guardrails are enforced in code, not by the model.


