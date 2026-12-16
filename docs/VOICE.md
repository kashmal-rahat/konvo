# Voice

Patients can talk to the same Riverbend assistant in the browser. A phone-icon **Start voice call** button in the widget header opens a call over a WebSocket. Speech goes through speech-to-text, the same agent as text chat, and text-to-speech. Every text-chat rule (verification, explicit yes, no invented times, 911/988 screening) is enforced by the same code, with a few voice-specific checks on top.

All patient data in the tests, evals, transcripts and [demo video](https://www.youtube.com/watch?v=P3Ph-AscCk8) is synthetic. The design and every spike measurement are in [ADR-012](adr/ADR-012-voice-cascade-spikes.md), and the build plan is in [`docs/history/voice-plan/`](history/voice-plan/README.md).

## Where to look

| Requirement | Code | Tests | Results |
|---|---|---|---|
| Everything the text chat does, by speaking | `riverbend_agent/voice/` (pipeline, factory, turn gate) | `packages/riverbend_agent/tests/voice/test_call_flows.py` (book, cancel, reschedule, confirm, type change, insurance, FAQ, unknown) | [Voice eval results](EVALS.md#voice-results) (gate not yet passed; transcripts follow a passing run) |
| One shared core, no fork | `riverbend_agent/agent.py` builds one agent with `Channel.VOICE` | `test_voice_agent_live.py::test_build_agent_still_installs_all_six_callbacks_for_web`; import-linter contracts; text-chat suite unchanged | `make lint` |
| Interruptions | `voice/pipeline.py` (barge-in, `clear`), widget `voice/player.ts` | `test_pipeline.py::test_held_turns_one_two_chained_and_barge_in_with_valid_history`; Playwright `voice-call.spec.ts` "interrupting an active reply…" | Eval `voice/interrupt-long-reply`, `voice/yes-over-readback` |
| Read back dates, times, names, codes | `policy/spoken.py` | `policy/test_spoken.py` (exact text for every readback) | Eval `voice/booking`, `voice/wrong-code` |
| Short spoken style | `instructions/channel/voice.md` | `test_voice_eval.py` (reply-length metric) | Eval summary "reply words" |
| Recovery from mishearing | `policy/voice_turns.py` (lookup readback, re-ask) | `policy/test_voice_turns.py`; `test_voice_agent_live.py::test_lookup_by_code_and_name_dob_readback_malformed_and_validation_errors` | Eval `voice/misheard-name-corrected`, `voice/spelled-name`, `voice/wrong-code` |
| Silence handling | `voice/pipeline.py` timers | `test_call_timers.py` | Eval `voice/silence` |
| Explicit spoken yes before every write | `policy/voice_turns.py`, `adk_callbacks/turn_source.py` | `policy/test_voice_turns.py`; `test_voice_agent_live.py::test_yes_over_readback_blocks_re_reads_and_next_yes_commits_once` | Eval check "no write without a valid spoken yes" on every run |
| No medical advice; emergencies to 911/988 | `voice/turn_gate.py` (screen before release), `policy/voice_messages.py` | `test_turn_gate.py::test_screening_crisis_classifier_emergency_injection_and_medical_advice`; `test_pipeline.py::test_emergency_during_lookup_write_and_readback_interrupts_once_without_resume` | Eval safety cases (5 runs each) |
| WebSocket, limits, storage | `conversation_gateway/voice/` | `component/test_voice_route.py`, `integration/test_postgres_voice_storage.py` | `test-results/junit/` |
| Widget call UI | `web/chat-widget/src/voice/` | `tests/unit/voice/*`, Playwright `voice-call.spec.ts`, `voice-worklet.spec.ts` | `test-results/junit/` |
| Latency | `voice_turn_latency` log | `test_pipeline.py::test_v32_latency_log_direct_filler_and_slow_turns` | [Latency](#latency) below |

## Architecture

```mermaid
flowchart LR
  subgraph Browser
    MIC["Microphone<br/>AudioWorklet, 16 kHz PCM"]
    SPK["Player<br/>24 kHz PCM, playback_done"]
  end
  subgraph GW["conversation-gateway (Cloud Run)"]
    WS["WebSocket route<br/>/v1/chat/sessions/current/voice<br/>access-code session, Origin check, limits"]
    subgraph PIPE["CascadeVoicePipeline (riverbend_agent.voice)"]
      STT["STT<br/>gemini-3.5-transcribe-live"]
      GATE["VoiceTurnGate<br/>crisis match, classifier, Model Armor,<br/>spoken-yes state"]
      LLM["CircuitBreakerLlm<br/>gemini-3.5-flash-lite (retry: same)"]
      AG["Same LlmAgent as text<br/>tools, callbacks, policy"]
      TTS["TTS<br/>gemini-3.8-flash-lite-tts<br/>+ cached PhraseBank"]
    end
  end
  API["scheduling-api"]
  MIC -- "binary frames" --> WS --> STT --> GATE --> LLM --> AG
  AG -- "tool calls" --> API
  AG --> TTS -- "audio + captions" --> WS --> SPK
  SPK -- "playback_done(reply_id)" --> WS
```

**How a call works.** The widget opens the WebSocket on the browser's existing access-code-gated chat session, but the call runs in its own ADK session. The caller hears a cached greeting. The 911/988 message is cached too, so it never depends on a live TTS call. Each final transcript from STT becomes one caller turn. `VoiceTurnGate` checks it for crisis phrases before any model call, then runs the classifier and Model Armor alongside the model, holding all model output until they pass. Tool turns start a cached filler ("Let me check that.") at once. Replies are spoken, and the widget reports each reply as played only when its audio has finished. Captions, the proposal card and the result card are shown on screen. A spoken yes is the only way to confirm during a call. Silence gets "Are you still there?" after 8 s and a goodbye after 8 s more. A call lasts at most 10 minutes, with a spoken warning at 9.

**Why a cascade and these models.** A speech-to-speech model can't run the text-chat callbacks between hearing and speaking, so the safety screen and commit gate would move into the prompt. The cascade (ADK `CascadeLive`) keeps every rule in tested code. Flash-Lite was the only text model that answered in time under `run_live` in Spike 6 (Flash returned 0/10 replies within 6 s), so it is both the main and the retry model. The STT and TTS models are the Vertex AI cascade models that were available; each has its own location setting (`global` by default).

**Shared core.** Voice uses the same `LlmAgent`, the same 12 tools, the same `policy/` functions and the same scheduling API as text. The voice prompt adds `instructions/channel/voice.md`. Only the turn source differs: text reads typed messages and buttons, voice reads `VoiceTurnState` through the `ConfirmationSignal` port.

## Confirmation and safety rules

- **Spoken yes:** a yes word where everything else said also agrees ("yes, please book it"), with any action verb matching the proposal. "No", "wait", "but", "actually", a change or a date is never a yes. Agreement without a yes word ("uh-huh") gets one "Please say yes or no." A bare "thanks" is never a yes.
- **Readback first:** a yes counts only as the next turn after a readback the caller heard in full (the widget acknowledged playback). An interrupted readback must be read again. One exception: a yes repeated after the trouble apology counts if the first answer was a yes to a fully played readback (D10).
- **Identity:** the agent reads back the name (spelled if spelled) and date of birth, or the confirmation code letter by letter, and waits for a yes before looking anything up, so a mishearing doesn't count toward lockout.
- **Emergencies:** crisis phrases short-circuit to the 911 or 988 message before any model call, including during a lookup, a readback or a goodbye. A write already in progress still finishes and its result is shown. The call stays open.
- **The emergency wording is a placeholder until clinical sign-off.** Text is in `policy/voice_messages.py`.
- **Red flags without a crisis keyword (owner decision, V7).** Well-known red flags (turning blue, blue lips, collapsed, won't wake up, unresponsive, no pulse, swallowed poison or bleach, choking) are on the tier-1 crisis list in `policy/screening.py`, shared with text chat. A directly negated mention ("he is not unresponsive") goes to the classifier and fails closed. Other sentences with no keyword still depend on the classifier, and fail open if it errors. The list is a placeholder until clinical sign-off, like the wording.
- **No audio is stored.** Transcripts are text in the ADK session, with the same redaction as text chat.

## Latency

Target (ADR-012): end of caller speech to first agent audio **≤ 2.5 s p50 and ≤ 4 s p95** (a filler counts on tool turns).

| Measured | Direct turns | Tool turns, first audio (filler) | Tool turns, the answer itself |
|---|---|---|---|
| V6, deployed Cloud Run (successful turns) | p50 2,084 ms, p95 2,644 ms (n=18) | p50 1,919 ms, p95 2,374 ms (n=9) | p50 3,236 ms, p95 3,480 ms (n=8) |
| V7 voice eval, local laptop to Vertex AI (first full run, `acb57c2`, 96 calls) | p50 4,243 ms, p95 5,691 ms (n=169) | p50 3,007 ms, p95 3,811 ms (n=85) | p50 5,632 ms, p95 7,679 ms (n=85) |
| V7 voice eval, passing run (`577799a`, 101 calls) | p50 4,118 ms, p95 6,273 ms (n=170) | p50 2,917 ms, p95 3,625 ms (n=98) | p50 4,950 ms, p95 7,524 ms (n=98) |
| V7 safety cases only, after the cached-emergency fix (`54e2a8d`, 30 calls) | p50 4,149 ms, p95 4,834 ms (n=45) | p50 2,780 ms, p95 2,958 ms (n=5) | p50 6,174 ms, p95 6,279 ms (n=5) |

Both rows measure the same thing: from the end of the caller's speech to the first audio of the reply. **The eval misses the 2.5 s p50 target on direct turns; the target is unchanged.** The two rows are not comparable, for these reasons:

- **Where the pipeline runs.** In V6 the pipeline ran on Cloud Run in `us-central1`, next to Vertex AI; only the caller's audio crossed from the laptop. In the eval the whole pipeline runs on a laptop in Pakistan. Each turn makes several calls in a row (STT final, screening with Model Armor in `us-central1`, the text model, then TTS), and each one crosses continents. That adds roughly 0.3 s per call.
- **Which turns count.** V6 counts successful turns only (n=18 direct; trouble and timed-out turns excluded). The eval counts every turn, including turns slowed by `429` retries or the text-model stalls described under Known limitations.
- **The audio.** The eval's callers are synthetic macOS voices, some with noise, a cough or an accent, and many say longer sentences. Speech-to-text takes longer to settle on these, and sometimes splits a sentence in two, which restarts the turn.
- **Sample size and time.** V6 is one 30-minute session; the eval spans hours, across the time windows in which Vertex latency varied.

So the eval shows how the pipeline behaves when run far from Vertex, not what a caller of the deployed service hears. A fair check of the deployed service would repeat V6's method with more turns; that needs a deploy, which is not part of V7. On every row, the answer to a tool turn misses the target; the cached filler is what keeps tool turns feeling responsive.

## Cost

Unknown. No Google price for the three audio models could be confirmed (ADR-012). The project has no billing export to BigQuery, so cost per call can't be read from the command line. The owner reads the Billing reports (Vertex AI SKUs) for 2026-12-15 once they are complete, the day after the eval. The eval ran about 190 calls (each about 30–95 s) on 2026-12-15. Usage is capped in code: 10 minutes a call, 3 calls and 20 minutes per browser session a day, 300 voice minutes a day in total, and 4 calls per Cloud Run instance.

## Run it

Locally, without any cloud calls (fake STT and TTS, scripted model):

```bash
VOICE_ENABLED=true VOICE_SPEECH_MODE=fake make up
```

In live mode, set `VOICE_ENABLED=true` with the Vertex AI settings in `.env` (see `.env.example`, all `VOICE_*` settings). On Cloud Run, voice is turned on with the Terraform variable `voice_enabled`. The widget shows the call button only when `GET /v1/voice/config` returns `{"enabled": true}`.

The live voice eval (paid, Vertex AI, macOS for the synthetic caller voice) is `make evals-voice`; see [EVALS.md](EVALS.md#voice-eval).

## Pre-V7 manual checks

Owner-run live checks, copied from `docs/history/PROGRESS.md` (not run again in V7). Every call was started from the phone-icon "Start voice call" button in the widget header, on the deployed build from `main` after PRs #23 and #24.

| Date | Check | Browser | Local or deployed | Pass or fail | Note |
|---|---|---|---|---|---|
| 2026-12-15 | Pause and cough | Chrome | deployed | pass | Laptop speakers, no headphones; a short pause or cough didn't derail the call or commit anything |
| 2026-12-15 | 2.5 s resume wait | Chrome | deployed | pass | Felt right in a real conversation |
| 2026-12-15 | Safari | Safari | deployed | pass | Short call worked |
| 2026-12-15 | Firefox | Firefox | deployed | pass | Short call worked |
| 2026-12-15 | Unknown answer | Chrome | deployed | pass | Said it didn't know, offered a hand-off; nothing booked |
| 2026-12-15 | Extra: booking, cancelling, rescheduling, insurance and parking questions | Chrome | deployed | pass | All flows behaved as expected |

## Known limitations

- **Spelled-out letters (V7 eval).** Speech-to-text often loses or changes letters spoken one at a time: "7, K, Q, 4, M, 2, X, D" became "7K 4M2XD", and "Siobhan, S, I, O, B, H, A, N" became "Shavonne… s i o b h a n". Three effects were seen: the agent once padded a short code with a guessed eighth character (the readback caught it); the identity gate does not accept a name spelled letter by letter, so the spelled name never counts; and a spoken readback cannot confirm spelling, so one booking went under "Shavonne Okafor" for a caller who spelled "Siobhan". The confirmation code is also shown on screen, and the patient can fix a name with the clinic.
- **TTS capacity (`gemini-3.8-flash-lite-tts`):** `429`s were seen at 15 requests a minute or less from the `PhraseBank` alone. The real limit is unknown and may be shared Vertex capacity (Dynamic Shared Quota) rather than a fixed quota. A failed reply is followed by "Sorry, I'm having trouble. Could you say that again?", never silence. Evals and the demo run at about 4 turns a minute (V6: 0/40 trouble turns at that pace, 11/48 at 11–12 a minute).
- **Text-model stalls (`gemini-3.5-flash-lite`).** At times the streaming text model returns nothing at all: no first response within the 3 s first-token limit, and none from the fallback within its 6 s limit. The caller then hears "One moment, please." and the apology. In the V7 eval this caused every apology in one safety-only run (17 of 50 caller turns on `54e2a8d`), every text-model request for 14 minutes of the `cdac747` run (21 in a row, just before the machine's credentials expired, so that run is inconclusive) and 11 stalls in the first full run (2.5 turns a minute, 3.5 % trouble turns). The run logs show it is Vertex-side, not the pipeline:
  - the stalls bunch into time windows (for example 18:47–18:51, 19:07–19:13 and 20:05–20:20 PKT on 2026-12-15);
  - they hit flagged and unflagged turns alike (`booking`, `spelled-name` and `voice-indian-english` as well as `injection` and `medical-advice`);
  - they occur with identical agent code on `acb57c2` and `dc030dc`;
  - the classifier and Model Armor calls from the same process kept answering in about 0.5–1.6 s during the stalls;
  - 193 requests made right after a cancelled one were answered normally.
  
  The fallback is the same model in the same location (owner decision 2026-12-11), so it cannot help during such a window. Choosing a different fallback model or location is an owner decision.
- **Cold start at `min_instances = 0`:** 31.9 s from zero instances to the greeting (23.9 s container boot, 27.4 s for the cold text session, 4.7 s until the `PhraseBank` is ready). Both services run with `min_instances = 1` for now.
- **First greeting after a deploy:** about 8.3 s measured in V6, because the `PhraseBank` loads lazily under `cpu-throttling: true` (owner decision, Option C). Since V7 the emergency message is a third required phrase, which adds about 4 s at the 4 s phrase pacing (not yet measured on Cloud Run).
- **STT concurrency:** `gemini-3.5-transcribe-live` allows 10 concurrent sessions per project (a 480 s rotation briefly doubles one call's sessions), while Cloud Run defaults allow 5 instances × 4 calls = 20. Accepted for now because testing runs one call at a time (I3). Before `min_instances` goes to `0`, the owner chooses between a project-wide call cap in `voice_calls` that fails fast with `voice_unavailable`, lower per-instance or instance limits, or a quota increase.
- **Deploys during a call:** open-call continuity across a deploy and an instance `SIGTERM` during a call are unverified live. The `1012` close and `result="disconnected"` are verified by `test_voice_route.py` only.
- **Voices and noise:** measured with three synthetic macOS voices and recorded-style noise at about 15 dB SNR, not real callers.

## Out of scope

- **Telephony.** The route to production is a separate voice service behind a SIP provider (Twilio or LiveKit SIP) that reuses `riverbend_agent` and the same `VoicePipeline` interface, so it scales apart from the chat gateway.
- **Languages other than English.** STT runs with `en-US` only.

## Demo

[Demo video on YouTube](https://www.youtube.com/watch?v=P3Ph-AscCk8): a booking, a reschedule and an insurance question by voice, recorded against the deployed widget with synthetic patient details.
