# ADR-012: Voice Design — Cascade Spikes and Decisions

* **Status:** Accepted (owner decisions 2026-12-10, based on spikes 4 and 5)
* **Date:** 2026-12-10
* **Deciders:** Project Owner, Engineering
* **Related Docs:** [ADR-003](ADR-003-cascade-live-callbacks.md), [ADR-004](ADR-004-agent-model-choice.md), [ADR-005](ADR-005-gemini-location.md), `docs/history/PLAN.md` §5.6, [ADK Cascade](https://adk.dev/live/architectures/cascade/index.md)

## Context and Problem Statement

This ADR covers the voice channel. The owner's working choice is a cascade (`CascadeLive`: STT → the same `LlmAgent` → TTS) behind a microphone in the existing widget, with a target of about 1.5–2.5 s from the end of the caller's speech to the first agent audio. Two questions had to be answered with evidence before the design is fixed:

1. **Behaviour.** Do the text-chat guardrails still hold under `run_live()`, where `before_agent_callback` fires once per call (ADR-003)? Where can a per-turn hook go, and what happens on barge-in and when the caller speaks during a tool call?
2. **Latency.** Can a cascade on Vertex AI get near the target, and with which models and location?

## Spikes

The scripts are in `docs/adr/spikes/` and record results; they assert nothing.

* **Spike 4** — [`spike4_voice_cascade_offline.py`](spikes/spike4_voice_cascade_offline.py): offline, zero network calls, fake STT/TTS/text model, `google-adk==2.15.1`. Run: `uv run python -I docs/adr/spikes/spike4_voice_cascade_offline.py`. Ran three times on 2026-12-09; output identical apart from timestamps.
* **Spike 5** — [`spike5_voice_latency.py`](spikes/spike5_voice_latency.py): real Vertex AI calls in the project's single GCP project (read from the environment; never printed). Caller speech is synthetic (macOS `say` → 16 kHz PCM, streamed in real-time 20 ms frames). The text-model stage uses the real voice instruction (`Channel.VOICE`) and all 12 real tool schemas with thinking `LOW`. The end-to-end stage runs `CascadeLive` under `run_live()` with a fake 300 ms `get_clinic_info`. Run on 2026-12-09: `uv run python -I docs/adr/spikes/spike5_voice_latency.py --reps 5 --locations global,us`.
* **Spike 6** — [`spike6_voice_gate_live.py`](spikes/spike6_voice_gate_live.py): real Vertex AI calls through `build_voice_agent`, `VoiceTurnGate`, `CircuitBreakerLlm`, all 12 real tools, `FlashLiteSafetyClassifier`, and the in-memory `scheduling-api` (plus `--dry-run` offline mode with V2.2 fakes). Runs on 2026-12-11 (owner-approved): `uv run python -I docs/adr/spikes/spike6_voice_gate_live.py` (all 6 parts, default `--d-book-variant period`) and `uv run python -I docs/adr/spikes/spike6_voice_gate_live.py --parts D --d-only booking --d-book-variant comma` (3-call booking re-run on a changed prompt with the period replaced by a comma).

The full output of each spike is in [ADR-012 evidence](evidence/ADR-012-spikes.md): [Spike 4](evidence/ADR-012-spikes.md#spike-4-findings-offline-behaviour), [Spike 5](evidence/ADR-012-spikes.md#spike-5-findings-real-latency-vertex-ai) and [Spike 6](evidence/ADR-012-spikes.md#spike-6-findings-real-gate-circuitbreakerllm-and-models-vertex-ai-2026-12-11).

## Decision Outcome (owner decisions 2026-12-10)

### Architecture and models

1. **Channel:** a microphone button in the existing widget, streaming 16 kHz PCM up and 24 kHz PCM down over a WebSocket route in `conversation-gateway`, behind `VOICE_ENABLED` (off by default). Same origin, so the session cookie, access code, Origin check and rate limits apply unchanged.
2. **Cascade** (`CascadeLive`: STT → the same `LlmAgent` built with `Channel.VOICE` → TTS), isolated behind a small `VoicePipeline` interface.
3. **Voice text model:** `gemini-3.5-flash-lite` as main, with the circuit breaker falling back to `gemini-3.8-flash` on `429` or first-token timeout. Text chat is unchanged (ADR-004). Voice gets its own eval run on Flash-Lite. *(Extended by D1 below; updated 2026-12-11 after Spike 6 Part B measured 0/10 Flash replies within 6 s: `voice_fallback_model` changed to `gemini-3.5-flash-lite` so a 3 s primary timeout or `429` retries Flash-Lite with its 6 s fallback timeout inside the 9 s reply deadline. Because `resilience.py` opens the breaker for 15 s on primary timeout or `429`, during those 15 s each turn gets one 6 s attempt with no retry, a `429` is retried immediately against the same quota, and the log records `model_capacity_fallback` from Flash-Lite to Flash-Lite; owner decided 2026-12-11 to keep the 15 s open period as-is. Unverified live.)*
4. **STT:** `gemini-3.5-transcribe-live` with `language_codes=["en-US"]` and the default 500 ms end-of-speech silence. **TTS:** `gemini-3.8-flash-lite-tts`.
5. **Locations:** all three voice models on `global` by default, each with its own location setting so `us` can be chosen when US ML processing is required (ADR-005). AGENTS invariant 8 is reworded: `GCP_REGION` applies to speech-to-speech Live models, not the cascade.
6. **ADK stays on 2.15.1** for voice v1; an upgrade is a separate PR that re-runs spikes 4 and 5.
7. **Latency target:** end of caller speech → first agent audio (a filler counts on tool turns) **≤ 2.5 s p50 and ≤ 4 s p95**, measured server-side per turn from the STT final transcript and client-side in the widget, reported from the voice eval run and the deployed service. *(Note: the server figure starts at the STT final, so only figures that start at the end of speech are compared with the target; see `docs/history/voice-plan/V3.2.md` §5.)*

### Per-turn safety hook

8. **`VoiceTurnGate`** wraps the circuit-breaker model inside `CascadeLive` and is the per-turn hook. A per-call **`VoiceTurnState`** holds the caller's last words, the turn count and the per-turn LLM-call count; the commit gate reads it through the `ConfirmationSignal` port (PLAN §5.6). The LLM-call cap moves out of `before_model_callback` for voice (spike 4, C).
9. **Screening order:** the instant crisis-phrase match runs **before** the model, so the 911/988 path never makes a model call. The Flash-Lite classifier and Model Armor run alongside the model, and all model output (text and tool calls) is held until they pass. Invariant 7 is reworded to cover the voice path.
10. **Caller turns during a tool call are held** by a thin wrapper around STT until the reply to the tool result has finished playing or was interrupted (spike 4, F2). *(Changed by D8 below: held turns are screened at once, and emergencies interrupt everything while a write in progress still finishes.)*
11. **The commit gate stays in `before_tool_callback`** (spike 4, A).

### Confirmation and mishearing

12. **Spoken yes:** a yes word (yes, yeah, yep, sure, correct, okay) optionally followed by a short polite tail (thank you, please, go ahead, that's right). Anything containing no, wait, but, actually, change or a date is rejected. "Uh-huh" / "mm-hmm" get one re-ask ("Please say yes or no."). A bare "thanks" is never a yes. *(Changed by D9 below: a yes word where everything else said also agrees, with action verbs matching the proposal, and any agreement without a yes word gets one re-ask.)*
13. **Readback:** a yes counts only as the next turn after a readback that finished without interruption **and** whose audio the widget reports as fully played. An interrupted readback keeps the pending action but must be read back again before a yes can commit. *(Extended by D10 below: a yes repeated after the trouble apology counts if the first answer was a yes to a fully played readback and only the apology and "One moment, please." were spoken since.)*
14. **Identity:** before `verify_patient`, the agent reads back the name (spelled if the caller spelled it) and the date of birth in full and gets a yes, so a mishearing is caught before it can count toward lockout. After one failed verification it asks the caller to spell the last name. *(Extended by D4 below: confirmation codes are also read back before lookup.)*

### Turn-taking, limits and data

15. **Tool filler:** a small pool of phrases per kind of tool (lookups, insurance, writes), synthesised once at startup and cached; our code picks one at random when a tool call starts, never repeating the last one. The model is not involved.
16. **Silence:** 8 s after the agent's turn: "Are you still there?". After a further 8 s: a closing line, then the call ends. Silence while a tool runs does not count. The 15-minute idle logoff is unchanged.
17. **Sessions:** a call reuses the browser's access-code-gated chat session for auth, rate limits and lockout identity, but runs in its **own ADK session**; history and verification do not carry over from text chat.
18. **Limits:** 10 minutes per call with a spoken warning at 9; at most 4 concurrent calls per Cloud Run instance (over that, the widget suggests typing); per browser session, 3 calls and 20 audio minutes a day. The call holds the session lock and renews its lease while open; each spoken turn keeps the 30 s cap. *(Extended by D6 below: a total daily cap on voice minutes across all sessions, 300 by default.)*
19. **Audio storage:** none. Caller and agent audio are never stored (`save_live_model_audio_to_session` off); transcripts are text in the ADK session with the same log redaction as text chat.

### Testing, delivery and scope

20. **Tests:** push CI runs deterministic tests through the real `CascadeLive` and `run_live` with fake STT/TTS and the scripted LLM, plus a WebSocket contract test. A live voice eval with synthetic audio on Vertex runs manually (like `make evals`) and writes to `test-results/`.
21. **Transcripts and demo:** `transcripts/voice/` comes from scripted synthetic-audio calls; the 3–5 minute demo is the owner's screen recording against the deployed widget, from a script, linked from the README.
22. **Workflow:** seven pull requests in order — (1) spikes, ADR-012 and plan docs; (2) agent core: `VoiceTurnGate`, `VoiceTurnState`, `ConfirmationSignal`, spoken-yes matcher; (3) voice pipeline: held turns, filler pool, silence, limits, fake-audio tests; (4) gateway WebSocket route behind `VOICE_ENABLED`; (5) widget microphone, playback and playback acknowledgement; (6) config and Terraform; (7) voice evals, `transcripts/voice/`, `docs/VOICE.md`, demo and `test-results/`.  *(Changed by D7 below: V2, V3, V4 and V5 are each split in two; see `docs/history/voice-plan/README.md`.)*
23. **Remaining unknowns spiked before PR 3 (Spike 6, 2026-12-11):** Spike 6 exercised `CircuitBreakerLlm` and all 12 tools under `run_live`, settled the Flash fallback (dropped in favour of Flash-Lite retry), code/name/date TTS→STT forms, and `us` TTS `429`s. Still unverified: the cause of Spike 5's Flash-Lite timeouts (not reproduced in 60 Part A turns), Part C's 4/10 follow-up STT silence, live Model Armor latency, same-model failover live, Cloud Run latency in `GCP_REGION` (V6), and audio cost from billing (V7).
24. **Out of scope for v1** (listed in `docs/VOICE.md`): telephony (Twilio or LiveKit SIP, with a separate voice service as the scale-out path) and languages other than English.

## Owner decisions for the build plan (2026-12-10)

Refinements approved with the voice build plan (`docs/history/voice-plan/README.md` §2). Where these change or extend decisions 1–24 above, these apply.

| # | Decision |
|---|---|
| D1 | **Slow replies.** Keep the Flash fallback, but wait 3 s for Flash-Lite's first output, not 8 s. The caller then hears "One moment, please." With no reply about 10 s after they spoke: "Sorry, I'm having trouble. Could you say that again?" *(Extends decision 3. Updated 2026-12-11 after Spike 6 Part B returned 0/10 Flash replies within 6 s: drop `gemini-3.8-flash` fallback and retry `gemini-3.5-flash-lite` instead via `voice_fallback_model = "gemini-3.5-flash-lite"`. Owner also decided 2026-12-11 to keep the 15 s breaker open period as-is: while open, each turn gets one 6 s attempt with no retry, a `429` retries immediately against the same quota, and logs show `model_capacity_fallback` Flash-Lite → Flash-Lite; unverified live.)* |
| D2 | **Emergency wording.** Voice uses a shorter message than text (exact text in `docs/history/voice-plan/V2.1.md`). The call stays open. Still a placeholder until clinical sign-off. |
| D3 | **Greeting.** "Hi, this is Riverbend's automated scheduling assistant. I can book, change or cancel a visit, or answer insurance questions. How can I help?" |
| D4 | **Confirmation codes are read back before lookup**, as names and dates of birth already are. *(Extends decision 14.)* |
| D5 | **During a call the screen shows captions, proposals and results only.** Typing, slot buttons and Confirm are off. A spoken yes is the only way to confirm. The result card stays after the call. |
| D6 | **A total daily cap** on voice minutes across all sessions, 300 by default, on top of the per-session limits. *(Extends decision 18.)* |
| D7 | **V2, V3, V4 and V5 are each split in two.** *(Changes decision 22.)* |
| D8 | **Emergencies interrupt everything**: a running tool, a readback, the turn limit and a goodbye line. A write in progress still finishes. Its result is shown at once and spoken with the next reply. *(Changes decision 10.)* |
| D9 | **Spoken yes:** a yes word where everything else said also agrees ("yes, please book it"). An action verb must match the proposal. Agreement with no yes word gets one re-ask. *(Changes decision 12.)* |
| D10 | **A yes repeated after the apology counts**, if the first answer was a yes to a fully played readback and only the apology (and "One moment, please.") was spoken since. *(Exception to decision 13 and `AGENTS.md` invariant 4.)* |

## Not Covered

* Latency from Cloud Run in `GCP_REGION` (V6), real Model Armor latency during voice turns (V6), real (non-synthetic) voices and accents, noisy rooms, and echo from speakers (V5.2/V7).
* The cause of Spike 5's Flash-Lite end-to-end timeouts (not reproduced in Spike 6's 60 Part A turns; still unverified).
* The cause of Part C's 4/10 follow-up STT silence (unexplained; open item for V3.1).
* Live behaviour of `gemini-3.5-flash-lite` retrying itself as fallback under `CircuitBreakerLlm`.
* Cost: Vertex pricing for the audio models could not be read (V7 billing).
* Speech-to-speech (`gemini-3.8-live`) latency.

## Consequences

* **Good:** the cascade keeps every text-chat guardrail in tested code through `VoiceTurnGate` and all 12 real tools under `run_live`, with 0/60 apologies on `global` Flash-Lite in Spike 6; tool turns mask latency with cached fillers.
* **Bad:** with the screening hold enabled, Spike 6 direct replies from a laptop measured `3.43 s` p50 / `3.78 s` p95 (above the `2.5 s` p50 target, adding ~0.8 s over Spike 5 even with Model Armor off); voice and text run on different main models so voice needs its own eval record; tool turns depend on a filler phrase to feel responsive; `us` TTS quota remains limited (`4/10` 429s); STT mid-utterance turn splitting and Part C's 4/10 follow-up silence need follow-up in V3.1.

## Later measurements

The V6 measurements taken before and after the Cloud Run deploy are in the evidence file: the [pre-deploy quota check](evidence/ADR-012-spikes.md#v6-pre-deploy-quota-check-vertex-ai-2026-12-13), the [idle close investigation](evidence/ADR-012-spikes.md#v6-02-idle-0-caller-turn-cascadelive-close-investigation-2026-12-13) and the [Cloud Run live measurements](evidence/ADR-012-spikes.md#v6-cloud-run-live-measurements-2026-12-13--2026-12-14).
