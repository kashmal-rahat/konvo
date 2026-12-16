# ADR-003: `CascadeLive` Callback Behavior Under `run_live()` vs `run_async()` (Voice Readiness)

* **Status:** Accepted (verified on `google-adk==2.15.1`, 2026-11-27)
* **Date:** 2026-11-27
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/PLAN.md` §3.2, §5.6 & §13, `docs/history/MILESTONES.md` M6 & M7, [ADK Live Guardrails](https://adk.dev/live/guardrails/index.md)

## Context and Problem Statement

The text chat uses ADK `Runner.run_async()` for text web chat, while voice plans to reuse the same `LlmAgent` under `Runner.run_live()` with ADK's `@experimental` `CascadeLive` (`LiveIngress` STT -> text `BaseLlm` -> `LiveEgress` TTS). While [ADK Live Guardrails](https://adk.dev/live/guardrails/index.md) documents live callback hooks conceptually, the exact callback invocation timing relative to `CascadeLiveConnection`'s inner text LLM, tool execution, and `LiveEgress` synthesis needed empirical verification on our pinned ADK release.

## Empirical Spike Verification (2026-11-27)

> **Note:** The timings and execution order below are **empirical observations** recorded on `google-adk==2.15.1` using [`docs/adr/spikes/spike3_cascade_live_callbacks.py`](spikes/spike3_cascade_live_callbacks.py), not guaranteed documented ADK contracts (and `CascadeLive` remains `@experimental`).

Executed `uv run python -I docs/adr/spikes/spike3_cascade_live_callbacks.py` offline (fake STT, fake TTS, fake text `BaseLlm`, zero network calls) across two turns — Turn 1 (`"What are your office hours?"`, which calls `get_hours`) and Turn 2 (`"Where do I park?"`, which replies directly) — followed by a clean `LiveRequestQueue.close()`:

### Exact Observed Execution Order

```text
run_async: ['before_agent', 'before_model', 'inner_llm_call', 'after_model', 'before_tool:get_hours', 'tool_exec:get_hours', 'after_tool:get_hours', 'before_model', 'inner_llm_call', 'after_model', 'after_agent', 'before_agent', 'before_model', 'inner_llm_call', 'after_model', 'after_agent']
run_live: ['before_agent', 'ingress:What are your office hours?', 'inner_llm_call', 'before_model', 'before_tool:get_hours', 'tool_exec:get_hours', 'after_tool:get_hours', 'inner_llm_call', 'egress:Riverbend is open Mon-Fri 8 AM to 5 PM.', 'after_model', 'ingress:Where do I park?', 'inner_llm_call', 'egress:You can park free in Lot B.', 'before_model', 'after_model', 'after_agent']
```

### Observed Hook & Callback Timing

| Hook / Callback | `Runner.run_async()` (web text) | `Runner.run_live()` with `CascadeLive` (voice) |
|---|---|---|
| `before_agent_callback` | Fires **once per user turn** before `before_model` / LLM | Fires **once at live session start** (not before Turn 2) |
| `LiveIngress` (STT `UserTurnFinished`) | Not invoked | Fires **first on each spoken turn**, before `inner_llm_call` |
| Inner text `BaseLlm.generate_content_async` | Invoked after `before_model_callback` on every LLM step | Invoked directly by `CascadeLiveConnection` **before** `before_model_callback` (and again after `after_tool` with no second `before_model`) |
| `LiveEgress` (TTS synthesis) | Not invoked | Fires on non-empty spoken text **before** `after_model_callback` (and before `before_model` on Turn 2's direct reply) |
| `before_model_callback` | Fires synchronously **before** every `inner_llm_call` | Fires **retroactively** on `input_transcription` after `inner_llm_call` already ran (not fired for the post-tool LLM call) |
| `after_model_callback` | Fires synchronously **after** every `inner_llm_call` | Fires **retroactively** on final `output_transcription` after `LiveEgress` already synthesized (not fired on the tool-call step with no spoken text) |
| `before_tool_callback` / `after_tool_callback` | Fires synchronously immediately before/after `tool_exec:get_hours` | Observed firing synchronously immediately before/after `tool_exec:get_hours` (`before_tool:get_hours` -> `tool_exec:get_hours` -> `after_tool:get_hours`) |
| `after_agent_callback` | Fires at the end of **every** user turn | Does **not** fire between turns; observed firing **once** on clean `LiveRequestQueue.close()` |
| Short-circuiting tool execution by returning a dict from `before_tool_callback`, barge-in interruption, or abnormal disconnect | Tested separately in text-chat unit/component tests | **Not observed / unverified** by this spike script; must be verified before voice implementation |

## Why Running This Spike After M6 Was Safe

In M6, every safety and business guardrail (`screen_user_input`, `check_verified`, `check_commit_allowed`, `check_slot_offered`, `redact_output`, `redact_pii_for_logs`, `detect_unoffered_times`, and abuse caps) was implemented as pure Python functions in `riverbend_agent/policy/` with **zero ADK or Google SDK imports** (enforced continuously in CI by `import-linter`). ADK callbacks in `riverbend_agent/adk_callbacks/` are strictly thin adapters over `policy/`.

Because safety logic never depends on ADK callback lifecycles, discovering that `CascadeLive` fires `before_agent` only once and invokes `before_model`/`after_model` retroactively requires **zero rework of text-chat or M6**.

## Decision Outcome

* **Text chat (`run_async`):** Continues using `before_agent_callback` for once-per-turn screening, `before_tool_callback` for verification/commit/slot gates, and `after_agent_callback` for non-blocking unoffered-time telemetry.
* **Voice (`run_live` + `CascadeLive`):**
  * Wrap `LiveIngress` (post-STT `UserTurnFinished` transcript) to call `riverbend_agent.policy.screen_user_input()` **before** passing the utterance to the inner text model, short-circuiting emergencies directly to TTS with zero LLM call.
  * Wrap `LiveEgress` (pre-TTS text stream) to call `riverbend_agent.policy.redact_output()` **before** audio synthesis so internal tokens or errors are never spoken aloud.
  * `before_tool_callback` was observed firing synchronously before `tool_exec:get_hours` under `run_live()`, while returning a blocking dict override from `before_tool_callback` under `run_live()` remains **not observed / unverified**; voice must verify blocking behavior empirically (and enforce the commit gate directly inside the voice pipeline's tool wrapper if needed) before shipping voice writes.
  * Keep `CascadeLive` isolated behind a thin voice `VoicePipeline` adapter since it remains `@experimental`.
