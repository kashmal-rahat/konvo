# ADR-001: Text-Only Session Events After Direct Button Commits (No Synthetic `functionCall`)

* **Status:** Accepted (verified live on `gemini-4-hydrogen`, 2026-11-27)
* **Date:** 2026-11-27
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/PLAN.md` §5.3 & §13, `docs/MILESTONES.md` M7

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

