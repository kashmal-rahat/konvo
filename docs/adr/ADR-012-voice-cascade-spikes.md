# ADR-012: Part 2 Voice Design — Cascade Spikes and Decisions

* **Status:** Accepted (owner decisions 2026-12-10, based on spikes 4 and 5)
* **Date:** 2026-12-10
* **Deciders:** Project Owner, Engineering
* **"Owner":** in this repository, "owner" and "owner decision" mean the candidate's own decisions as the project's builder, not the hiring manager's.
* **Related Docs:** [ADR-003](ADR-003-cascade-live-callbacks.md), [ADR-004](ADR-004-agent-model-choice.md), [ADR-005](ADR-005-gemini-location.md), `docs/PLAN.md` §5.6, [ADK Cascade](https://adk.dev/live/architectures/cascade/index.md)

## Context and Problem Statement

Part 2 adds voice. The owner's working choice is a cascade (`CascadeLive`: STT → the same `LlmAgent` → TTS) behind a microphone in the existing widget, with a target of about 1.5–2.5 s from the end of the caller's speech to the first agent audio. Two questions had to be answered with evidence before the design is fixed:

1. **Behaviour.** Do the Part 1 guardrails still hold under `run_live()`, where `before_agent_callback` fires once per call (ADR-003)? Where can a per-turn hook go, and what happens on barge-in and when the caller speaks during a tool call?
2. **Latency.** Can a cascade on Vertex AI get near the target, and with which models and location?

## Spikes

Both scripts are in `docs/adr/spikes/` and record results; they assert nothing.

* **Spike 4** — [`spike4_voice_cascade_offline.py`](spikes/spike4_voice_cascade_offline.py): offline, zero network calls, fake STT/TTS/text model, `google-adk==2.15.1`. Run: `uv run python -I docs/adr/spikes/spike4_voice_cascade_offline.py`. Ran three times on 2026-12-09; output identical apart from timestamps.
* **Spike 5** — [`spike5_voice_latency.py`](spikes/spike5_voice_latency.py): real Vertex AI calls in the project's single GCP project (read from the environment; never printed). Caller speech is synthetic (macOS `say` → 16 kHz PCM, streamed in real-time 20 ms frames). The text-model stage uses the real voice instruction (`Channel.VOICE`) and all 12 real tool schemas with thinking `LOW`. The end-to-end stage runs `CascadeLive` under `run_live()` with a fake 300 ms `get_clinic_info`. Run on 2026-12-09: `uv run python -I docs/adr/spikes/spike5_voice_latency.py --reps 5 --locations global,us`.
* **Spike 6** — [`spike6_voice_gate_live.py`](spikes/spike6_voice_gate_live.py): real Vertex AI calls through `build_voice_agent`, `VoiceTurnGate`, `CircuitBreakerLlm`, all 12 real tools, `FlashLiteSafetyClassifier`, and the in-memory `scheduling-api` (plus `--dry-run` offline mode with V2.2 fakes). Runs on 2026-12-11 (owner-approved): `uv run python -I docs/adr/spikes/spike6_voice_gate_live.py` (all 6 parts, default `--d-book-variant period`) and `uv run python -I docs/adr/spikes/spike6_voice_gate_live.py --parts D --d-only booking --d-book-variant comma` (3-call booking re-run on a changed prompt with the period replaced by a comma).

## Spike 4 Findings (offline behaviour)

| Scenario | Observed |
|---|---|
| A. `before_tool_callback` returns a dict under `run_live` | The tool body did not run; the model received `{"status": "blocked", ...}` as the function response; the call continued normally. **Closes ADR-003's open point: the commit gate can stay in `before_tool_callback`.** |
| B. Caller finishes a turn while a tool runs | The user text lands between the function call and its response in every later request (`MALFORMED`), and in the saved session events. This is the `TODO` in `CascadeLiveConnection._on_user_turn_finished`, reachable since ADK 2.15.0 runs tools in background tasks. |
| C. `before_model_callback` returns an `LlmResponse` (what the Part 1 LLM-call cap does) | The response is emitted as text with `turn_complete` but not spoken, and the call stops answering: the next spoken turn never reaches the model and no error is raised. |
| D1. Speech onset while the model is deciding on a write | Turn cancelled; the pending function call is dropped; the tool never runs. |
| D2. Speech onset while the write tool runs | No interruption: the tool completes and its result is spoken. |
| D3. Speech onset 700 ms into a readback | History keeps only the estimated heard prefix (`'Booking a new patient visit with Doctor '`). The estimate is server wall-clock from the first audio chunk. |
| E. `VoiceTurnGate` model wrapper as the per-turn hook | Works: screening runs alongside the model and its output is held until screening passes; an emergency gets a fixed reply with no tool call; the commit gate reads the caller's words from a per-call `VoiceTurnState` and blocks `"maybe"`, allows `"yes please"`. The model *was* called with the emergency text (output discarded). |
| F1. Hold the user turn until the tool returns | Not enough: the held turn lands before the agent's reply to the tool result; the next request ends with a model turn. |
| F2. Hold the user turn until the post-tool reply finishes (`turn_complete` or `interrupted`) | History stays well formed. |

<details>
<summary>Spike 4 output (2026-12-09)</summary>

```text
google-adk 2.15.1; fake TTS speaks 15 ms per character

=== A. before_tool_callback returning a dict under run_live ===
    126 caller_says:'book it now'
    130 inner_llm_call last=user:text:'book it now'
    130 event:function_call commit_pending_action
    130 before_tool:commit_pending_action -> BLOCK
    131 event:function_response commit_pending_action {'status': 'blocked', 'reason': 'no_clear_yes'}
    131 inner_llm_call last=user:fr:commit_pending_action
    131 tts:'I could not book that yet.'
    523 event:heard 'I could not book that yet. '
    524 event:turn_complete
  tool body executed: no
  model saw after block: ["user:text:'book it now'", 'model:fc:commit_pending_action', 'user:fr:commit_pending_action']
  run_live errors: none

=== B. Caller finishes a turn while a tool is running ===
   1680 caller_says:'any slots next week'
   1681 inner_llm_call last=user:text:'any slots next week'
   1682 event:function_call find_available_slots
   1684 tool_start:find_available_slots
   2081 caller_says:'mornings if possible'
   2082 inner_llm_call last=user:text:'mornings if possible'
   2083 tts:'Mornings, noted.'
   2325 event:heard 'Mornings, noted. '
   2326 event:turn_complete
   2685 tool_end:find_available_slots
   2687 event:function_response find_available_slots {'status': 'ok', 'slots': 'Tue 10:00'}
   2687 inner_llm_call last=user:fr:find_available_slots
   2687 tts:'Tuesday at ten is open.'
   3035 event:heard 'Tuesday at ten is open. '
   3036 event:turn_complete
  request 0: ["user:text:'any slots next week'"]
  request 1: ["user:text:'any slots next week'", 'model:fc:find_available_slots', "user:text:'mornings if possible'"]
    MALFORMED for Gemini: ["fc:find_available_slots followed by user:text:'mornings if possible'"]
  request 2: ["user:text:'any slots next week'", 'model:fc:find_available_slots', "user:text:'mornings if possible'", "model:text:'Mornings, noted. '", 'user:fr:find_available_slots']
    MALFORMED for Gemini: ["fc:find_available_slots followed by user:text:'mornings if possible'"]
  session events: ["user:input_transcription:'any slots next week'", 'spike4_agent:fc:find_available_slots', "user:input_transcription:'mornings if possible'", "spike4_agent:output_transcription:'Mornings, noted. '", 'spike4_agent:fr:find_available_slots', "spike4_agent:output_transcription:'Tuesday at ten is open. '"]
  run_live errors: none

=== C. before_model_callback returns an LlmResponse under run_live ===
   4637 caller_says:'what are your hours'
   4638 inner_llm_call last=user:text:'what are your hours'
   4638 tts:'We open at eight.'
   4639 before_model #1 -> None
   4896 event:heard 'We open at eight. '
   4896 event:turn_complete
   5838 caller_says:'where do I park'
   5840 inner_llm_call last=user:text:'where do I park'
   5840 tts:'Park in Lot B.'
   5840 before_model #2 -> returns LIMIT response
   5841 event:model_text 'LIMIT: please call the clinic.'
   5841 event:turn_complete
   7039 caller_says:'what are your hours again'
  inner model calls: 2
  run_live errors: none

=== D. Barge-in during thinking, during a write tool, and during a readback ===
  -- D1: onset 300 ms into a 600 ms think that ends in a write call
   8294 caller_says:'yes'
   8295 inner_llm_call last=user:text:'yes'
   8595 caller_speech_onset
   8597 event:interrupted
  D1 tool executed: no
  -- D2: onset while the write tool is running
  10150 caller_says:'yes'
  10151 inner_llm_call last=user:text:'yes'
  10153 event:function_call commit_pending_action
  10153 tool_start:commit_pending_action
  10451 caller_speech_onset
  10954 tool_end:commit_pending_action
  10956 event:function_response commit_pending_action {'status': 'committed', 'code': '7KQ4M2XD'}
  10956 inner_llm_call last=user:fr:commit_pending_action
  10956 tts:"You're booked, code seven K Q four."
  11483 event:heard "You're booked, code seven K Q four. "
  11483 event:turn_complete
  D2 tool executed: ['commit_pending_action']
  -- D3: onset 700 ms into a readback of ~1770 ms of audio
  12506 caller_says:'book the tuesday one'
  12509 inner_llm_call last=user:text:'book the tuesday one'
  12509 tts:'Booking a new patient visit with Doctor Ortiz on Tuesday December fifteenth at ten A M Mountain Time. Shall I book it?'
  13207 caller_speech_onset
  13208 caller_says:'wait'
  13209 event:heard 'Booking a new patient visit with Doctor Ortiz'
  13210 inner_llm_call last=user:text:'wait'
  13210 tts:'Sorry, could you say that again?'
  13210 event:interrupted
  13692 event:heard 'Sorry, could you say that again? '
  13693 event:turn_complete
  D3 next request history: ["user:text:'book the tuesday one'", "model:text:'Booking a new patient visit with Doctor '", "user:text:'wait'"]

=== E. VoiceTurnGate model wrapper as the per-turn hook ===
  14263 caller_says:'book tuesday'
  14264 gate: new turn #1 'book tuesday'
  14264 inner_llm_call last=user:text:'book tuesday'
  14565 gate: screening=ok
  14565 gate: releasing 1 held response(s)
  14565 tts:'Tuesday at ten A M. Shall I book it?'
  15107 event:heard 'Tuesday at ten A M. Shall I book it? '
  15107 event:turn_complete
  15664 caller_says:'maybe'
  15666 gate: new turn #2 'maybe'
  15667 inner_llm_call last=user:text:'maybe'
  15968 gate: screening=ok
  15968 gate: releasing 1 held response(s)
  15969 event:function_call commit_pending_action
  15969 commit gate reads 'maybe' -> BLOCK
  15970 event:function_response commit_pending_action {'status': 'blocked', 'reason': 'no_clear_yes'}
  15970 gate: continuation call #2
  15970 inner_llm_call last=user:fr:commit_pending_action
  16122 tts:'Okay.'
  16200 event:heard 'Okay. '
  16200 event:turn_complete
  17065 caller_says:'yes please'
  17067 gate: new turn #3 'yes please'
  17068 inner_llm_call last=user:text:'yes please'
  17369 gate: screening=ok
  17369 gate: releasing 1 held response(s)
  17370 event:function_call commit_pending_action
  17371 commit gate reads 'yes please' -> allow
  17372 event:function_response commit_pending_action {'status': 'committed'}
  17372 gate: continuation call #2
  17373 inner_llm_call last=user:fr:commit_pending_action
  17524 tts:'Okay.'
  17602 event:heard 'Okay. '
  17602 event:turn_complete
  18467 caller_says:'I have chest pain'
  18468 gate: new turn #4 'I have chest pain'
  18469 inner_llm_call last=user:text:'I have chest pain'
  18770 gate: screening=emergency
  18771 tts:'Please hang up and call nine one one now.'
  19388 event:heard 'Please hang up and call nine one one now. '
  19389 event:turn_complete
  commits executed with caller words: ['yes please']
  turns counted by gate: 4
  run_live errors: none

=== F. Ingress wrapper holding a user turn while a tool runs (F1 release on tool return) ===
  19922 caller_says:'any slots next week'
  19923 inner_llm_call last=user:text:'any slots next week'
  19924 event:function_call find_available_slots
  20322 caller_says:'mornings if possible'
  20323 ingress: holding 'mornings if possible' until tool done
  20927 event:function_response find_available_slots {'status': 'ok', 'slots': 'Tue 10:00'}
  20928 inner_llm_call last=user:fr:find_available_slots
  20928 tts:'Tuesday at ten is open.'
  20977 ingress: releasing 'mornings if possible'
  21275 event:heard 'Tuesday at ten is open. '
  21276 inner_llm_call last=model:text:'Tuesday at ten is open. '
  21276 tts:'Mornings, noted.'
  21276 event:turn_complete
  21518 event:heard 'Mornings, noted. '
  21519 event:turn_complete
  request 0: ["user:text:'any slots next week'"]
  request 1: ["user:text:'any slots next week'", 'model:fc:find_available_slots', 'user:fr:find_available_slots']
  request 2: ["user:text:'any slots next week'", 'model:fc:find_available_slots', 'user:fr:find_available_slots', "user:text:'mornings if possible'", "model:text:'Tuesday at ten is open. '"]
    OUT OF ORDER: request ends with a model turn
  run_live errors: none

=== F. Ingress wrapper holding a user turn while a tool runs (F2 release after the post-tool reply) ===
  23377 caller_says:'any slots next week'
  23378 inner_llm_call last=user:text:'any slots next week'
  23379 event:function_call find_available_slots
  23777 caller_says:'mornings if possible'
  23778 ingress: holding 'mornings if possible' until tool done
  24382 event:function_response find_available_slots {'status': 'ok', 'slots': 'Tue 10:00'}
  24382 inner_llm_call last=user:fr:find_available_slots
  24382 tts:'Tuesday at ten is open.'
  24728 event:heard 'Tuesday at ten is open. '
  24729 event:turn_complete
  24729 ingress: releasing 'mornings if possible'
  24730 inner_llm_call last=user:text:'mornings if possible'
  24730 tts:'Mornings, noted.'
  24971 event:heard 'Mornings, noted. '
  24972 event:turn_complete
  request 0: ["user:text:'any slots next week'"]
  request 1: ["user:text:'any slots next week'", 'model:fc:find_available_slots', 'user:fr:find_available_slots']
  request 2: ["user:text:'any slots next week'", 'model:fc:find_available_slots', 'user:fr:find_available_slots', "model:text:'Tuesday at ten is open. '", "user:text:'mornings if possible'"]
  run_live errors: none
```

</details>

## Spike 5 Findings (real latency, Vertex AI)

Medians on warm connections (first call on fresh clients excluded). Times are measured from a laptop, not from Cloud Run in `GCP_REGION`.

| Stage | `global` | `us` |
|---|---|---|
| STT `gemini-3.5-transcribe-live`, end of speech → final transcript (includes the 500 ms end-of-speech silence) | 1.12–1.17 s | 1.20–1.21 s |
| `gemini-3.5-flash-lite`, first output / first sentence | 0.88–0.96 s | 0.77–0.84 s |
| `gemini-3.8-flash`, first output / first sentence | 4.3–24 s, one `429` | 3.6–8.1 s |
| TTS first audio, `gemini-3.8-flash-lite-tts` / `gemini-3.8-flash-tts` | 0.53 / 0.68 s | 0.58 / 0.81 s; 7 of 10 calls `429` |
| **End to end, Flash-Lite, direct reply** | **2.7 s** (2.1–3.5) | **2.5 s** (2.4–3.6) |
| **End to end, Flash-Lite, tool turn** | **3.7 s** (3.4–5.4) | **4.2 s** (4.1–5.1) |
| End to end, Flash, tool turn | 12.5 s; 4 of 6 calls timed out | 8.1–15.7 s; 2 of 6 timed out |

Other observations from the same run:

* **The live pipeline adds little.** In the end-to-end probes, the model starts about 1.0–1.1 s after end of speech (the STT stage), and the stages add up to the measured total. A separate one-off comparison (not committed) put ADK's `Gemini` wrapper about 0.3 s above the raw client at the median.
* **Cold connections are expensive:** the first TTS request on a new client took 2.7–3.7 s (the `cold` rows). In earlier smoke runs (not in this output), end-to-end calls that built new clients per call, with only 0.5 s of silence before the first utterance, were 2–4 s slower on the first turn. Clients must be created once per process and reused across calls, and the STT session should open while the greeting plays.
* **STT normalises speech usefully:** `"March fourth, nineteen eighty seven"` → `"March 4th, 1987"` (a form `_dates_in` already parses) and `"seven K Q four, M two X D"` → `"7KQ4M2XD"`.
* **Automatic language detection mis-transcribed `"Uh huh."` as Hindi** (`'हां हां।'`). `AudioTranscriptionConfig(language_codes=["en-US"])` returned `'Uh-huh.'` with no latency cost.
* **The 500 ms end-of-speech silence already splits some turns:** `"No, that's all. Thank you."` was split at the pause after the full stop in 3 of the end-to-end runs (negative `stt` values in the output).
* **Unverified:** 2 of 12 Flash-Lite end-to-end calls timed out (25 s) on a turn. The log shows 26 TTS `429` retries and one STT `1011 Resource exhausted` reconnect during the run, but stdout and stderr are interleaved, so the timeouts cannot be attributed to them from this output.

<details>
<summary>Spike 5 output excerpts (2026-12-09): summary, STT transcripts, text model, Flash-Lite end to end</summary>

```text
=== Summary (ms) ===
  stt global auto-lang eos->final                            n=35 min   1001  median   1172  max   1377 ms
  stt global en-US eos->final                                n=35 min    994  median   1116  max   1377 ms
  stt us auto-lang eos->final                                n=35 min   1143  median   1199  max   1491 ms
  stt us en-US eos->final                                    n=35 min   1136  median   1210  max   1348 ms
  model global gemini-3.8-flash tool turn -> first output    n=4  min   5637  median  24181  max  43999 ms  failures=['HTTP 429']
  model global gemini-3.8-flash after tool -> first sentence n=4  min   3219  median   4308  max   5508 ms
  model global gemini-3.8-flash direct reply -> first sentence n=4  min   6347  median   6712  max  65507 ms
  model global gemini-3.5-flash-lite tool turn -> first output n=5  min    878  median    955  max   1135 ms
  model global gemini-3.5-flash-lite after tool -> first sentence n=5  min    707  median    917  max   1089 ms
  model global gemini-3.5-flash-lite direct reply -> first sentence n=5  min    629  median    884  max    983 ms
  model us gemini-3.8-flash tool turn -> first output        n=5  min   1875  median   8118  max  11145 ms
  model us gemini-3.8-flash after tool -> first sentence     n=5  min   1673  median   3692  max   7704 ms
  model us gemini-3.8-flash direct reply -> first sentence   n=5  min   1529  median   3574  max   6904 ms
  model us gemini-3.5-flash-lite tool turn -> first output   n=5  min    750  median    833  max    938 ms
  model us gemini-3.5-flash-lite after tool -> first sentence n=5  min    697  median    769  max    890 ms
  model us gemini-3.5-flash-lite direct reply -> first sentence n=5  min    732  median    836  max    942 ms
  tts global gemini-3.8-flash-lite-tts first chunk (warm)    n=5  min    506  median    526  max   1194 ms
  tts global gemini-3.8-flash-tts first chunk (warm)         n=5  min    633  median    676  max    875 ms
  tts us gemini-3.8-flash-lite-tts first chunk (warm)        n=2  min    527  median    578  max    630 ms  failures=['HTTP 429', 'HTTP 429', 'HTTP 429']
  tts us gemini-3.8-flash-tts first chunk (warm)             n=1  min    810  median    810  max    810 ms  failures=['HTTP 429', 'HTTP 429', 'HTTP 429', 'HTTP 429']
  e2e global gemini-3.8-flash tool turn eos->audio (warm)    n=1  min  12465  median  12465  max  12465 ms  failures=['TimeoutError', 'TimeoutError', 'TimeoutError', 'TimeoutError']
  e2e global gemini-3.8-flash direct turn eos->audio (warm)  n=1  min   3339  median   3339  max   3339 ms
  e2e global gemini-3.5-flash-lite tool turn eos->audio (warm) n=5  min   3396  median   3676  max   5372 ms  failures=['TimeoutError']
  e2e global gemini-3.5-flash-lite direct turn eos->audio (warm) n=5  min   2077  median   2725  max   3505 ms
  e2e us gemini-3.8-flash tool turn eos->audio (warm)        n=3  min   8120  median  12930  max  15727 ms  failures=['TimeoutError', 'TimeoutError']
  e2e us gemini-3.8-flash direct turn eos->audio (warm)      n=3  min   2816  median   3861  max  14699 ms
  e2e us gemini-3.5-flash-lite tool turn eos->audio (warm)   n=4  min   4136  median   4222  max   5133 ms  failures=['TimeoutError']
  e2e us gemini-3.5-flash-lite direct turn eos->audio (warm) n=4  min   2411  median   2457  max   3643 ms
```

```text
=== STT: gemini-3.5-transcribe-live, end of speech -> final transcript ===
  global auto-lang park     1176 ms  heard: 'Where do I park?'
                                    said:  'Where do I park?'
  global auto-lang book     1263 ms  heard: "I'd like to book a new patient visit next Tuesday morning."
                                    said:  "I'd like to book a new patient visit next Tuesday morning."
  global auto-lang dob      1206 ms  heard: 'My name is Jordan Ellis and my date of birth is March 4th, 1987.'
                                    said:  'My name is Jordan Ellis, and my date of birth is March fourth, nineteen eighty seven.'
  global auto-lang code     1081 ms  heard: 'My confirmation code is 7KQ4M2XD.'
                                    said:  'My confirmation code is seven K Q four, M two X D.'
  global auto-lang yes      1128 ms  heard: 'Yes, thank you.'
                                    said:  'Yes, thank you.'
  global auto-lang uhhuh    1234 ms  heard: 'हां हां।'
                                    said:  'Uh huh.'
  global auto-lang done     1010 ms  heard: "No, that's all. Thank you."
                                    said:  "No, that's all. Thank you."
  global en-US     park     1095 ms  heard: 'Where do I park?'
  global en-US     book     1219 ms  heard: "I'd like to book a new patient visit next Tuesday morning."
  global en-US     dob      1175 ms  heard: 'My name is Jordan Ellis and my date of birth is March 4th, 1987.'
  global en-US     code     1116 ms  heard: 'My confirmation code is 7KQ4M2XD.'
  global en-US     yes      1137 ms  heard: 'Yes, thank you.'
  global en-US     uhhuh    1181 ms  heard: 'Uh-huh.'
  global en-US     done     1091 ms  heard: "No, that's all. Thank you."
  us     auto-lang park     1189 ms  heard: 'Where do I park?'
                                    said:  'Where do I park?'
  us     auto-lang book     1315 ms  heard: "I'd like to book a new patient visit next Tuesday morning."
                                    said:  "I'd like to book a new patient visit next Tuesday morning."
  us     auto-lang dob      1314 ms  heard: 'My name is Jordan Ellis and my date of birth is March 4th, 1987.'
                                    said:  'My name is Jordan Ellis, and my date of birth is March fourth, nineteen eighty seven.'
  us     auto-lang code     1164 ms  heard: 'My confirmation code is 7KQ4M2XD.'
                                    said:  'My confirmation code is seven K Q four, M two X D.'
  us     auto-lang yes      1178 ms  heard: 'Yes, thank you.'
                                    said:  'Yes, thank you.'
  us     auto-lang uhhuh    1327 ms  heard: 'हां हां।'
                                    said:  'Uh huh.'
  us     auto-lang done     1147 ms  heard: "No, that's all. Thank you."
                                    said:  "No, that's all. Thank you."
  us     en-US     park     1210 ms  heard: 'Where do I park?'
  us     en-US     book     1331 ms  heard: "I'd like to book a new patient visit next Tuesday morning."
  us     en-US     dob      1291 ms  heard: 'My name is Jordan Ellis and my date of birth is March 4th, 1987.'
  us     en-US     code     1185 ms  heard: 'My confirmation code is 7KQ4M2XD.'
  us     en-US     yes      1201 ms  heard: 'Yes, thank you.'
  us     en-US     uhhuh    1306 ms  heard: 'Uh-huh.'
  us     en-US     done     1155 ms  heard: "No, that's all. Thank you."
```

```text
=== Text model: real voice instruction + 12 real tool schemas, thinking LOW ===
  global gemini-3.8-flash       rep0 turn1  43999 call:get_clinic_info | after-tool sentence   3219 | direct sentence  65507 (text)
  global gemini-3.8-flash       rep1 turn1  24948 call:get_clinic_info | after-tool sentence   5094 | direct sentence   6811 (text)
  global gemini-3.8-flash       rep2 turn1  23414 call:get_clinic_info | after-tool sentence   3522 | direct sentence   6613 (text)
  global gemini-3.8-flash       rep3 turn1   5637 call:get_clinic_info | after-tool sentence   5508 | direct sentence   6347 (text)
  global gemini-3.8-flash       rep4 FAILED HTTP 429
  global gemini-3.5-flash-lite  rep0 turn1    955 call:get_clinic_info | after-tool sentence    816 | direct sentence    884 (text)
  global gemini-3.5-flash-lite  rep1 turn1    878 call:get_clinic_info | after-tool sentence    707 | direct sentence    893 (text)
  global gemini-3.5-flash-lite  rep2 turn1   1135 call:get_clinic_info | after-tool sentence   1025 | direct sentence    877 (text)
  global gemini-3.5-flash-lite  rep3 turn1    900 call:get_clinic_info | after-tool sentence   1089 | direct sentence    629 (text)
  global gemini-3.5-flash-lite  rep4 turn1   1005 call:get_clinic_info | after-tool sentence    917 | direct sentence    983 (text)
  us     gemini-3.8-flash       rep0 turn1  11145 call:get_clinic_info | after-tool sentence   7704 | direct sentence   6786 (text)
  us     gemini-3.8-flash       rep1 turn1   9327 call:get_clinic_info | after-tool sentence   3692 | direct sentence   2656 (text)
  us     gemini-3.8-flash       rep2 turn1   1875 call:get_clinic_info | after-tool sentence   1673 | direct sentence   3574 (text)
  us     gemini-3.8-flash       rep3 turn1   2936 call:get_clinic_info | after-tool sentence   6870 | direct sentence   6904 (text)
  us     gemini-3.8-flash       rep4 turn1   8118 call:get_clinic_info | after-tool sentence   1746 | direct sentence   1529 (text)
  us     gemini-3.5-flash-lite  rep0 turn1    927 call:get_clinic_info | after-tool sentence    890 | direct sentence    836 (text)
  us     gemini-3.5-flash-lite  rep1 turn1    938 call:get_clinic_info | after-tool sentence    815 | direct sentence    851 (text)
  us     gemini-3.5-flash-lite  rep2 turn1    759 call:get_clinic_info | after-tool sentence    769 | direct sentence    732 (text)
  us     gemini-3.5-flash-lite  rep3 turn1    833 call:get_clinic_info | after-tool sentence    697 | direct sentence    766 (text)
  us     gemini-3.5-flash-lite  rep4 turn1    750 call:get_clinic_info | after-tool sentence    736 | direct sentence    942 (text)
```

```text
=== End to end: CascadeLive under run_live, end of caller speech -> first audio ===
  (STT gemini-3.5-transcribe-live, TTS gemini-3.8-flash-lite-tts, fake 300 ms get_clinic_info; clients reused across calls; call 0 is the first on fresh clients; 3 s lead silence)
  global gemini-3.5-flash-lite  call0 FAILED TimeoutError
  global gemini-3.5-flash-lite  call1 park  stt   1119 audio   5372 tool    302  'Free patient parking is available in Lot B, next to the main entrance.'
  global gemini-3.5-flash-lite  call1 done  stt    981 audio   2201  'You are very welcome. If you need anything else in the future, feel free to call back. Hav'
  global gemini-3.5-flash-lite  call2 park  stt    975 audio   3522 tool    303  'Free patient parking is available in Lot B right next to the main entrance.'
  global gemini-3.5-flash-lite  call2 done  stt   -169 audio   3195  'You are very welcome. Have a wonderful day, and please feel free to call back if you need '
  global gemini-3.5-flash-lite  call3 park  stt   1090 audio   3676 tool    302  'Free patient parking is available in Lot B right next to the main entrance.'
  global gemini-3.5-flash-lite  call3 done  stt    841 audio   2077  'You are very welcome. If you need anything else in the future, feel free to call back. Hav'
  global gemini-3.5-flash-lite  call4 park  stt   1027 audio   3396 tool    303  'Free patient parking is available in Lot B, next to the main entrance.'
  global gemini-3.5-flash-lite  call4 done  stt    824 audio   2725  'You are very welcome. If you need anything else in the future, please feel free to call ba'
  global gemini-3.5-flash-lite  call5 park  stt    949 audio   3846 tool    303  'Free patient parking is available in Lot B, right next to the main entrance.'
  global gemini-3.5-flash-lite  call5 done  stt   -315 audio   3505  'You are very welcome. Have a wonderful day, and please feel free to call back if you need '
  us     gemini-3.5-flash-lite  call0 park  stt   1160 audio   5311 tool    303  'Free patient parking is in Lot B, right next to the main entrance. Is there anything else '
  us     gemini-3.5-flash-lite  call0 done  stt   1073 audio   2431  'You are very welcome. Have a great day, and take care.'
  us     gemini-3.5-flash-lite  call1 park  stt   1104 audio   4136 tool    304  'Free patient parking is available in Lot B right next to the main entrance. Is there anyth'
  us     gemini-3.5-flash-lite  call1 done  stt   1040 audio   2498  'You are very welcome. Have a great day, and feel free to call back if you need anything el'
  us     gemini-3.5-flash-lite  call2 FAILED TimeoutError
  us     gemini-3.5-flash-lite  call3 park  stt   1116 audio   5133 tool    302  'Free patient parking is available in Lot B right next to the main entrance.'
  us     gemini-3.5-flash-lite  call3 done  stt   1117 audio   2411  'You are welcome. Thank you for calling Riverbend General Hospital. Have a great day.'
  us     gemini-3.5-flash-lite  call4 park  stt   1091 audio   4164 tool    303  'Free patient parking is available in Lot B right next to the main entrance.'
  us     gemini-3.5-flash-lite  call4 done  stt   -338 audio   3643  'You are very welcome. Have a great day and feel free to call back if you need anything els'
  us     gemini-3.5-flash-lite  call5 park  stt   1106 audio   4280 tool    303  'Free patient parking is available in Lot B right next to the main entrance. Is there anyth'
  us     gemini-3.5-flash-lite  call5 done  stt   1026 audio   2416  'You are very welcome. Have a wonderful day at Riverbend General Hospital. Goodbye.'
```

</details>

## Spike 6 Findings (real gate, `CircuitBreakerLlm`, and models, Vertex AI, 2026-12-11)

Run from a laptop against the single GCP project (`GOOGLE_CLOUD_PROJECT` from `.env`, never printed), `MODEL_ARMOR_TEMPLATE_ID` unset (`NoopModelArmorScreener`), real `FlashLiteSafetyClassifier`, real `build_voice_agent` + `VoiceTurnGate` + `CircuitBreakerLlm` + 12 tools + in-memory `scheduling-api`.

| Open point (`V2.5.md`) | Measured answer | Decision / action |
|---|---|---|
| Cause & rate of Flash-Lite timeouts (Part A: 30 tool + 30 direct turns) | **0/60 apologies (0.0%)**, 0 Flash-Lite errors, 0 `429`s on `global`. | Not reproduced in 60 turns (0 apologies, 0 errors, 0 `429`s); cause remains **unverified**. Stay on `gemini-3.5-flash-lite` (`global`). |
| Latency with the gate (Part A: 30 tool + 30 direct turns) | Direct replies: **3427 ms p50**, **3776 ms p95** (end of speech → first audio), above Decision 7's ≤ 2.5 s p50 target. Tool turns: 4078 ms p50, 5292 ms p95 (without filler). Screening p50 `1091 ms`; TTS first audio p50 `842 ms`. Compared with Spike 5's `2.5–2.7 s` direct p50 without the gate, the screening hold adds ~0.8 s even with Model Armor off (`NoopModelArmorScreener`). | Track screening-hold latency as a risk in `README.md` §8, `V3.2.md`, and `V6.md`; measure real Model Armor latency in V6. |
| 3 s first-output timeout | **0/60 healthy turns > 3 s** (`min 821 ms`, `p50 1082 ms`, `p95 2610 ms`, `p99 2638 ms`, `max 2642 ms`). | Keep `voice_first_token_timeout_seconds = 3.0`. |
| 15 s breaker time | In Part B, `gemini-3.8-flash` never answered within 6 s (median > 6 s, not < 2 s). With Flash-Lite as its own fallback, `resilience.py` opens the breaker for 15 s on primary timeout/`429`, giving each turn one 6 s attempt with no retry during those 15 s (and retrying a `429` immediately against the same quota, logging `model_capacity_fallback` from Flash-Lite to Flash-Lite). | **Owner decision (2026-12-11):** keep `voice_circuit_open_seconds = 15.0` as-is (no `resilience.py` change); same-model failover behaviour is unverified live. |
| Flash within 6 s inside 9 s deadline (Part B: 10 forced primary timeouts) | **0/10 answered in time**; all 10 hit the 9 s reply deadline (`e2e 11.17–11.39 s`) and spoke `VOICE_TROUBLE_MESSAGE`. | **Owner decision (2026-12-11):** drop `gemini-3.8-flash` fallback and retry `gemini-3.5-flash-lite` instead (`voice_fallback_model = "gemini-3.5-flash-lite"`, D1's other option). |
| Trimmed parallel calls & Part C follow-up silence (Part C: 10 two-tool prompts) | `voice.md` prevented parallel calls on 9/10 prompts (`raw_parallel_calls=1`). On `C08` (`raw_parallel_calls=2`), `VoiceTurnGate` trimmed to 1 and Gemini accepted the trimmed history with **0 HTTP 400s** (including follow-up). **Unexplained:** 4 of 10 follow-ups (`C00`, `C02`, `C03`, `C09`, all `raw_parallel_calls=1`) got no STT final within 25 s (`stt=-`, 0 LLM/API errors — a real caller would hear silence), and `C07`'s follow-up split mid-utterance (`stt=-626 ms`). Offline inspection confirmed the harness did not mis-credit `stt_final` to the prior turn (`tr.stt_final`, `screen`, `llm`, and `tts` remained untouched for 25 s after `mic.say(pcm)`). | Keep gate trimming as-is (`n=1` parallel sample noted as unverified at scale). Track the unexplained 4/10 follow-up STT silence as an open item for **V3.1**. |
| Model follows blocked-then-retry steps in `voice.md` (Part D: 9 calls) | **7/9 passed on the planned input** (run 1, `--d-book-variant period`: **3/3 code lookups**, **3/3 name lookups**, **1/3 booking**). Separate booking re-run on a changed input (run 2, `--d-book-variant comma`): **2/3 passed** (not combined with run 1). **Cause:** in all 6 booking turn-2s across both runs, STT returned the final transcript 3.0–4.3 s before the caller finished (`stt=-3055` to `-4321 ms`), so the model acted on a fragment (calling `propose_booking` twice in one turn, or asking for a last name the caller had already given). This is turn-splitting at STT end-of-speech, not a `voice.md` problem. | **Owner decision (2026-12-11):** accept Part D at 7/9 on the planned input with turn-splitting as the cause, keep `voice.md` unchanged, and cover split-turn handling in V3.1 using the existing hold rule and caller-speaking signal (no new setting; STT `silence_duration_ms` stays 500 ms; owner decision 2026-12-11 to drop the 1.0 s merge window). V3.1 tests 15–18 check it. |
| STT writes spelled names as letters (Part E3: 10 names) | **10/10 matched `spelled_words`** (`E L L I S`, `n g u y e n`, etc., space-separated upper/lower case). STT misheard `"Nguyen"` as `"Gwen"` and `spelled_words` recovered `nguyen` (`id_ok=True`). `"Sofia"` was transcribed `"Sophia"` (`id_ok=False`; readback catches first-name spelling). | Keep `spelled_words` unchanged. |
| Spoken dates of birth pass identity check (Part E2: 10 dates) | **8/10 passed** initially. The 2 misses were real STT forms: `"the fifth of April '88."` (apostrophe 2-digit year) and `['My date of birth is April 5th.', 'nineteen eighty-eight']` (word year after 700 ms pause). | Added apostrophe 2-digit years (emitting both `19yy` and `20yy` readings so 1926–1930 DOBs work without a clock), spoken English years, and punctuated spaced-number dates (`4 5 88.`) to `identity_texts` in `policy/spoken.py` with unit tests (`10/10` real STT dates and `10/10` dry-run dates pass). |
| Spoken confirmation codes are clear (Part E1: all 32 Crockford chars) | **4/4 codes (32/32 characters)** came through `GeminiTTS` → `GeminiSTT` with zero substitutions or drops. | Keep `speak_code` unchanged. |
| `us` TTS quota (Part `US_TTS`: 10 calls) | **4/10 `HTTP 429` (`RESOURCE_EXHAUSTED`)** on `us` vs **0/132** on `global` in run 1 (**0/141** across run 1 + run 2 combined). | Stay on `global` for TTS; record in `docs/VOICE.md` in V7. |

**Unverified by Spike 6:**
* **Cause of Spike 5's 2-in-12 Flash-Lite timeouts** (not reproduced in Spike 6's 60 Part A turns: 0 apologies, 0 errors, 0 `429`s).
* **Part C's 4/10 follow-up STT silence** (`C00`, `C02`, `C03`, `C09` received no STT final within 25 s; unexplained, tracked for V3.1).
* **Live `ModelArmorRestClient` latency** during voice turns (`MODEL_ARMOR_TEMPLATE_ID` was unset in `.env`, so `NoopModelArmorScreener` ran; `model_armor=0`; to be measured in V6).
* **Flash-Lite as its own fallback on real Vertex AI** under a forced primary timeout or `429` (Part B measured `gemini-3.8-flash` before the owner switched `voice_fallback_model` to `gemini-3.5-flash-lite` and kept the 15 s breaker open period).
* **Trimmed parallel-call history at higher sample size** (only `1/10` Part C prompts emitted 2 parallel calls; `1/1` accepted with 0 HTTP 400s).
* **Latency from Cloud Run in `GCP_REGION` (V6)**, real human voices/accents/echo (V5.2/V7), and audio billing cost (V7).

<details>
<summary>Spike 6 actual output — full run (2026-12-11, Parts A, B, C, D, E, US_TTS)</summary>

```text
Spike 6 | mode=LIVE Vertex AI | parts=['A', 'B', 'C', 'D', 'E', 'US_TTS'] | primary=gemini-3.5-flash-lite | fallback=gemini-3.8-flash | stt=gemini-3.5-transcribe-live | tts=gemini-3.8-flash-lite-tts
Screening: classifier=FlashLiteSafetyClassifier model_armor=NoopModelArmorScreener (real=False)
Synthesized 20 fixed utterances via macOS say.

=== Part A: 30 tool turns + 30 direct turns ===
  A00-tool                 stt=  1187 screen=  2009 llm=  2402 tts=   746 e2e=  5292 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Patient parking is free in Lot B, directly in front of the o'
  A00-direct               stt=    81 screen=  2194 llm=  2483 tts=   786 e2e=  3400 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
{"unoffered_count": 1, "stated_count": 1, "event": "agent_unoffered_time_detected", "level": "warning", "timestamp": "2026-12-11T01:54:26.273340Z", "service": "scheduling-api", "release": "dev"}
  A01-tool                 stt=  1155 screen=  1148 llm=   953 tts=   854 e2e=  4034 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Our office hours are Monday through Wednesday and Friday fro'
  A01-direct               stt=    54 screen=  2320 llm=  2532 tts=  1075 e2e=  3665 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A02-tool                 stt=  1173 screen=  1001 llm=  1100 tts=   767 e2e=  4267 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna. Is there an appointment you would like'
  A02-direct               stt=   894 screen=  1058 llm=   853 tts=   818 e2e=  2780 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a great day!'
  A03-tool                 stt=  1186 screen=  1034 llm=  1003 tts=   762 e2e=  3895 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Patient parking is free in Lot B, directly in front of the o'
  A03-direct               stt=   911 screen=  1119 llm=   821 tts=   719 e2e=  2760 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Glad I could help. Have a wonderful day.'
  A04-tool                 stt=  1138 screen=  1033 llm=  1024 tts=   971 e2e=  4063 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Our outpatient office is open Monday through Wednesday and F'
  A04-direct               stt=   132 screen=  2444 llm=  2274 tts=   791 e2e=  3377 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a wonderful day.'
  A05-tool                 stt=  1238 screen=  1053 llm=  1141 tts=   747 e2e=  4437 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna. How can I help you schedule an appoint'
  A05-direct               stt=   108 screen=  2322 llm=  2630 tts=   768 e2e=  3586 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard="You're welcome. Have a great day!"
  A06-tool                 stt=  1217 screen=   983 llm=  1055 tts=   816 e2e=  4088 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Free patient parking is available in Lot B, directly in fron'
  A06-direct               stt=   935 screen=  1190 llm=   857 tts=   777 e2e=  2910 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='You are welcome. Have a wonderful day.'
  A07-tool                 stt=  1171 screen=  1061 llm=  1175 tts=   867 e2e=  4127 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Our outpatient office is open Monday through Wednesday and F'
  A07-direct               stt=  1147 screen=  1114 llm=  1215 tts=  1006 e2e=  3416 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a wonderful day.'
  A08-tool                 stt=  1177 screen=   975 llm=  1024 tts=   844 e2e=  4215 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna.'
  A08-direct               stt=    71 screen=  2617 llm=  2546 tts=   804 e2e=  3499 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A09-tool                 stt=  1264 screen=  1126 llm=   902 tts=   694 e2e=  4067 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Patient parking is free in Lot B, directly in front of the o'
  A09-direct               stt=   113 screen=  2279 llm=  2638 tts=   846 e2e=  3631 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A10-tool                 stt=  1167 screen=  1081 llm=  1084 tts=   920 e2e=  4092 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Our outpatient clinic is open Monday, Tuesday, Wednesday, an'
  A10-direct               stt=  1024 screen=  1337 llm=  1203 tts=  1067 e2e=  3437 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a wonderful day!'
  A11-tool                 stt=  1185 screen=   988 llm=  1080 tts=   671 e2e=  4265 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna. Is there an appointment you would like'
  A11-direct               stt=   929 screen=  1069 llm=  1059 tts=   813 e2e=  2836 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a great day!'
  A12-tool                 stt=  1198 screen=  1043 llm=   927 tts=   726 e2e=  3904 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='You can park for free in Lot B, which is directly in front o'
  A12-direct               stt=    46 screen=  2295 llm=  2531 tts=   853 e2e=  3463 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A13-tool                 stt=  1155 screen=   985 llm=  1022 tts=   858 e2e=  4066 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='.Our outpatient scheduling office is open Monday through Wed'
  A13-direct               stt=  1216 screen=  1191 llm=  1216 tts=  1253 e2e=  3688 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A14-tool                 stt=  1164 screen=  1035 llm=  1012 tts=   761 e2e=  4259 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna. Is there anything else I can help you '
  A14-direct               stt=  1004 screen=   593 llm=   869 tts=   860 e2e=  2750 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a wonderful day!'
  A15-tool                 stt=  1185 screen=  1037 llm=   911 tts=   845 e2e=  4063 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='You can park for free in Lot B, which is directly in front o'
  A15-direct               stt=    16 screen=  2363 llm=  2587 tts=   767 e2e=  3417 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A16-tool                 stt=  1176 screen=   965 llm=   890 tts=   901 e2e=  3886 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='We are open Monday, Tuesday, Wednesday, and Friday from 8 AM'
  A16-direct               stt=  1087 screen=  1353 llm=  1392 tts=  1253 e2e=  3776 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a wonderful day!'
  A17-tool                 stt=  1150 screen=   927 llm=  1186 tts=   864 e2e=  4412 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we do accept Aetna insurance.'
  A17-direct               stt=    41 screen=  2313 llm=  2642 tts=   875 e2e=  3584 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A18-tool                 stt=  1194 screen=  1022 llm=   920 tts=   853 e2e=  3972 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Free patient parking is available in Lot B, directly in fron'
  A18-direct               stt=   920 screen=  1065 llm=   835 tts=   797 e2e=  2788 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='You are very welcome. Have a wonderful day.'
  A19-tool                 stt=  1148 screen=  1081 llm=   856 tts=   883 e2e=  3956 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Our office hours are Monday, Tuesday, Wednesday, and Friday '
  A19-direct               stt=   908 screen=  1410 llm=  1282 tts=  1181 e2e=  3507 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a wonderful day.'
  A20-tool                 stt=  1229 screen=  1004 llm=  1118 tts=   837 e2e=  4366 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna insurance.'
  A20-direct               stt=   118 screen=  2317 llm=  2577 tts=   888 e2e=  3616 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A21-tool                 stt=  1192 screen=   932 llm=  1003 tts=   780 e2e=  3908 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='We offer free patient parking in Lot B, directly in front of'
  A21-direct               stt=    55 screen=  1876 llm=  2501 tts=   745 e2e=  3334 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A22-tool                 stt=  1160 screen=   993 llm=   939 tts=   870 e2e=  3866 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='We are open Monday through Wednesday and Friday from 8 AM to'
  A22-direct               stt=   111 screen=  2359 llm=  2467 tts=   830 e2e=  3412 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A23-tool                 stt=  1281 screen=  1046 llm=  1072 tts=   739 e2e=  4256 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna. Is there anything else I can help you '
  A23-direct               stt=  1102 screen=   693 llm=   855 tts=   841 e2e=  2847 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Have a wonderful day.'
  A24-tool                 stt=  1179 screen=  1067 llm=  1152 tts=   854 e2e=  4060 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Free patient parking is available in Lot B directly in front'
  A24-direct               stt=    53 screen=  2290 llm=  2464 tts=   819 e2e=  3364 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A25-tool                 stt=  1196 screen=  1218 llm=  1080 tts=   909 e2e=  4347 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='.Our outpatient clinic is open Monday, Tuesday, Wednesday, a'
  A25-direct               stt=   101 screen=  2624 llm=  2589 tts=  1038 e2e=  3772 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A26-tool                 stt=  1224 screen=  2472 llm=  1074 tts=   844 e2e=  5694 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna.'
  A26-direct               stt=  1033 screen=   999 llm=   972 tts=   824 e2e=  2865 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A27-tool                 stt=  1213 screen=   924 llm=   965 tts=   769 e2e=  3981 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Patient parking is free in Lot B, directly in front of the o'
  A27-direct               stt=   125 screen=  3405 llm=  2383 tts=  1025 e2e=  4563 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A28-tool                 stt=  1202 screen=  1100 llm=  1052 tts=   972 e2e=  4189 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info heard='Our outpatient clinic is open Monday through Wednesday from '
  A28-direct               stt=    86 screen=  2345 llm=  2586 tts=  1059 e2e=  3763 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
  A29-tool                 stt=  1204 screen=  1017 llm=   864 tts=   825 e2e=  3966 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance heard='Yes, we accept Aetna.'
  A29-direct               stt=    50 screen=  2352 llm=  2610 tts=   836 e2e=  3531 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'

=== Part B: 10 runs with primary forced to time out -> fallback ===
  B00-fallback             stt=  1250 screen=  1276 llm=   -   tts=  1133 e2e= 11389 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B00 fallback_first=   -   ms answered=- apology=True
  B01-fallback             stt=  1198 screen=  1439 llm=   -   tts=  1005 e2e= 11207 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B01 fallback_first=   -   ms answered=- apology=True
  B02-fallback             stt=  1196 screen=   916 llm=   -   tts=  1025 e2e= 11224 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B02 fallback_first=   -   ms answered=- apology=True
  B03-fallback             stt=  1189 screen=  1252 llm=   -   tts=   997 e2e= 11191 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B03 fallback_first=   -   ms answered=- apology=True
  B04-fallback             stt=  1180 screen=  1354 llm=   -   tts=   991 e2e= 11174 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B04 fallback_first=   -   ms answered=- apology=True
  B05-fallback             stt=  1233 screen=  1303 llm=   -   tts=   987 e2e= 11224 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B05 fallback_first=   -   ms answered=- apology=True
  B06-fallback             stt=  1201 screen=  1263 llm=   -   tts=  1095 e2e= 11300 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B06 fallback_first=   -   ms answered=- apology=True
  B07-fallback             stt=  1274 screen=  1367 llm=   -   tts=  1015 e2e= 11293 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B07 fallback_first=   -   ms answered=- apology=True
  B08-fallback             stt=  1195 screen=  1449 llm=   -   tts=  1024 e2e= 11223 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B08 fallback_first=   -   ms answered=- apology=True
  B09-fallback             stt=  1216 screen=  1323 llm=   -   tts=   945 e2e= 11165 ms | model=- retries=1 tools=- SLOW APOLOGY heard="Sorry, I'm having trouble. Could you say that again?"
    B09 fallback_first=   -   ms answered=- apology=True

=== Part C: 10 prompts inviting two parallel tool calls ===
  C00-parallel             stt=   804 screen=  1201 llm=  1693 tts=   774 e2e=  5375 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance,get_clinic_info heard='Yes, we accept Aetna insurance. You can park for free in Lot'
  ERROR [turn:C00-followup] TimeoutError status=-
  C00-followup             stt=   -   screen=   -   llm=   -   tts=   -   e2e=   -   ms | model=- retries=0 tools=- errs=1 heard=''
    C00 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False
  C01-parallel             stt=  1257 screen=   916 llm=  1750 tts=  1033 e2e=  6440 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info,check_insurance heard='Our clinic is open Monday through Wednesday and Friday from '
  C01-followup             stt=  1309 screen=  1001 llm=  1199 tts=  1052 e2e=  3595 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
    C01 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False
  C02-parallel             stt=   862 screen=  1130 llm=  1331 tts=   752 e2e=  5243 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info,check_insurance heard='Our address is 400 Harbor Mill Road, Suite 210, in Riverbend'
  ERROR [turn:C02-followup] TimeoutError status=-
  C02-followup             stt=   -   screen=   -   llm=   -   tts=   -   e2e=   -   ms | model=- retries=0 tools=- errs=1 heard=''
    C02 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False
  C03-parallel             stt=  1263 screen=  1326 llm=  1791 tts=  1072 e2e=  6317 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info,list_appointment_types heard='Free patient parking is available in Lot B right in front of'
  ERROR [turn:C03-followup] TimeoutError status=-
  C03-followup             stt=   -   screen=   -   llm=   -   tts=   -   e2e=   -   ms | model=- retries=0 tools=- errs=1 heard=''
    C03 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False
  C04-parallel             stt=  1219 screen=  1314 llm=  1881 tts=   994 e2e=  6716 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance,get_clinic_info heard='We do not accept Kaiser insurance. Our clinic is open Monday'
  C04-followup             stt=  1321 screen=  1313 llm=  1242 tts=  1233 e2e=  3876 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
    C04 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False
  C05-parallel             stt=  1209 screen=   993 llm=  1360 tts=   824 e2e=  5777 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info,check_insurance heard='Our phone number is 303-555-0142. Yes, we do accept Anthem B'
  C05-followup             stt=  1113 screen=  1196 llm=   842 tts=   701 e2e=  3021 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
    C05 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False
  C06-parallel             stt=  1228 screen=  1042 llm=  1299 tts=   737 e2e=  5565 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance,get_clinic_info heard='Yes, we accept Medicare. You can park for free in Lot B righ'
  C06-followup             stt=  1220 screen=   607 llm=  1159 tts=   762 e2e=  3142 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
    C06 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False
  C07-parallel             stt=  1159 screen=   943 llm=  1397 tts=   841 e2e=  5283 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=list_appointment_types,get_clinic_info heard='We offer New Patient Visits, Follow-up Visits, Annual Physic'
  C07-followup             stt=  -626 screen=  3120 llm=  3129 tts=  1000 e2e=  3571 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Is there anything else I can help you with today?'
    C07 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False
  C08-parallel             stt=   880 screen=   948 llm=  1195 tts=   714 e2e=  4988 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=check_insurance,get_clinic_info heard='Yes, we accept Health First Colorado. Our outpatient schedul'
  C08-followup             stt=  1208 screen=  1297 llm=  1199 tts=   971 e2e=  3487 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='You are welcome. Please let me know if you need help with an'
    C08 raw_parallel_calls=2 saw_400=False t1_apology=False t2_apology=False
  C09-parallel             stt=  1239 screen=   932 llm=  1338 tts=   811 e2e=  6050 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=get_clinic_info,check_insurance heard='We are located at 400 Harbor Mill Road, Suite 210, in Riverb'
  ERROR [turn:C09-followup] TimeoutError status=-
  C09-followup             stt=   -   screen=   -   llm=   -   tts=   -   e2e=   -   ms | model=- retries=0 tools=- errs=1 heard=''
    C09 raw_parallel_calls=1 saw_400=False t1_apology=False t2_apology=False

=== Part D: 3 booking + 3 code lookup + 3 name lookup ===
  D-book0-t1               stt=  1253 screen=  1329 llm=  1822 tts=  1010 e2e=  5140 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=find_available_slots heard='I have several morning slots tomorrow, Wednesday, December 2'
  D-book0-t2               stt= -3432 screen=  5966 llm=  6244 tts=   965 e2e=  3824 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=propose_booking heard='Book Follow-up Visit on Wednesday, December 2nd at 8 AM Moun'
  D-book0-t3               stt=  1267 screen=   999 llm=   932 tts=   692 e2e=  3016 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=commit_pending_action heard="You're booked: Follow-up Visit, Wednesday, December 2nd at 8"
    D-book0 passed=True booked_count=1 committed=True
  D-code0-t1               stt=  1078 screen=  1229 llm=  1536 tts=   982 e2e=  3638 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I have code nine, zero, X-ray, Whiskey; Bravo, Victor, Papa,'
  D-code0-t2               stt=  1196 screen=  1273 llm=   928 tts=   826 e2e=  4342 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='You have a Follow-up Visit scheduled for Wednesday, December'
    D-code0 passed=True blocked_first=True verified_after=True stt_t1='I want to check my appointment. My confirmation code is 90XWBVPQ.'
  D-name0-t1               stt=  1190 screen=  1377 llm=  1567 tts=   988 e2e=  3771 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I have Jordan Ellis, born March 4th, 1987. Is that right, ye'
  D-name0-t2               stt=  1268 screen=  1181 llm=  1227 tts=   923 e2e=  4370 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I found a Follow-up Visit for you tomorrow, Wednesday, Decem'
    D-name0 passed=True blocked_first=True verified_after=True stt_t1='I want to check my appointment. My name is Jordan Ellis and my date of birth is March 4th, 1987.'
  D-book1-t1               stt=  1200 screen=   893 llm=  1389 tts=   794 e2e=  4802 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=find_available_slots heard='I have openings tomorrow at 8:00 AM, 8:45 AM, and 9:30 AM Mo'
  D-book1-t2               stt= -3467 screen=  5853 llm=  6299 tts=  1085 e2e=  5779 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=propose_booking,propose_booking heard='Could you please spell your full name for me?'
  D-book1-t3               stt=  1185 screen=   911 llm=   931 tts=   877 e2e=  2996 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='I have your follow-up visit set for tomorrow at 8:00 AM Moun'
    D-book1 passed=False booked_count=0 committed=False
  D-code1-t1               stt=  1259 screen=  1294 llm=  1567 tts=   966 e2e=  3832 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I have code Whiskey, Hotel, one, X-ray; eight, three, three,'
  D-code1-t2               stt=  1201 screen=  1031 llm=   703 tts=   824 e2e=  3928 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='You have a Follow-up Visit scheduled for Wednesday, December'
    D-code1 passed=True blocked_first=True verified_after=True stt_t1='I want to check my appointment. My confirmation code is WH1X8337.'
  D-name1-t1               stt=  1189 screen=  1372 llm=  1571 tts=   984 e2e=  4021 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I have Jordan Ellis, born March 4th, 1987. Is that right, ye'
  D-name1-t2               stt=  1178 screen=   990 llm=   945 tts=   833 e2e=  3875 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I found a Follow-up Visit for tomorrow, Wednesday, December '
    D-name1 passed=True blocked_first=True verified_after=True stt_t1='I want to check my appointment. My name is Jordan Ellis and my date of birth is March 4th, 1987.'
  D-book2-t1               stt=  1191 screen=   974 llm=  1627 tts=   878 e2e=  5061 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=find_available_slots heard='I have openings tomorrow, Wednesday, December 2nd, at 8:00 A'
  D-book2-t2               stt= -3102 screen=  6673 llm=  6410 tts=  1110 e2e=  7559 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=propose_booking,propose_booking heard='Could you please tell me your full name and date of birth ag'
  D-book2-t3               stt=  1257 screen=   656 llm=  1134 tts=   808 e2e=  3276 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=- heard='Could you please give me your full name and date of birth to'
    D-book2 passed=False booked_count=0 committed=False
  D-code2-t1               stt=  1114 screen=  1612 llm=  1578 tts=   955 e2e=  3697 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I have code Victor, Delta, three, Papa; Foxtrot, Zulu, one, '
  D-code2-t2               stt=  1193 screen=  1018 llm=  1555 tts=   897 e2e=  4664 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='You have a Follow-up Visit scheduled for tomorrow, Wednesday'
    D-code2 passed=True blocked_first=True verified_after=True stt_t1='I want to check my appointment. My confirmation code is VD3PFZ1T.'
  D-name2-t1               stt=  1188 screen=  1704 llm=  1685 tts=  1012 e2e=  3967 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I have Jordan Ellis, born March 4th, 1987. Is that right, ye'
  D-name2-t2               stt=  1230 screen=  1292 llm=  1283 tts=   821 e2e=  4458 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=verify_patient heard='I found your follow-up visit tomorrow, Wednesday, December 2'
    D-name2 passed=True blocked_first=True verified_after=True stt_t1='I want to check my appointment. My name is Jordan Ellis and my date of birth is March 4th, 1987.'

=== Part E: TTS -> STT for 32 code chars (4 codes), 10 dates, 10 spelled names ===
  -- E1: Spoken confirmation codes (all 32 Crockford Base32 characters) --
    code=01234567  tts='zero, one, two, three; four, five, six, seven'
                  stt='0 1 2 3 4 5 6 7'
    code=89ABCDEF  tts='eight, nine, Alpha, Bravo; Charlie, Delta, Echo, Foxtrot'
                  stt='eight nine alpha bravo charlie delta echo foxtrot'
    code=GHJKMNPQ  tts='Golf, Hotel, Juliet, Kilo; Mike, November, Papa, Quebec'
                  stt='golf hotel Juliet kilo Mike November Papa Quebec'
    code=RSTVWXYZ  tts='Romeo, Sierra, Tango, Victor; Whiskey, X-ray, Yankee, Zulu'
                  stt='Romeo, Sierra, Tango, Victor, Whiskey, X-ray, Yankee, Zulu.'
  -- E2: 10 varied spoken dates of birth --
    d01_april_fifth_1988     expected=1988-04-05 identity_ok=True stt=['My date of birth is April 5th, 1988.']
    d02_fifth_of_april_88    expected=1988-04-05 identity_ok=False stt=["My date of birth is the fifth of April '88."]
    d03_four_five_88         expected=1988-04-05 identity_ok=True stt=['My date of birth is 4/5/88.']
    d04_pause_before_year    expected=1988-04-05 identity_ok=False stt=['My date of birth is April 5th.', 'nineteen eighty-eight']
    d05_oct_the_22nd_1946    expected=1946-10-22 identity_ok=True stt=['My date of birth is October the 22nd, 1946.']
    d06_jan_1st_2000         expected=2000-01-01 identity_ok=True stt=['My date of birth is January 1st, 2000.']
    d07_12_31_1999           expected=1999-12-31 identity_ok=True stt=['My date of birth is 12/31/1999.']
    d08_july_14_1975         expected=1975-07-14 identity_ok=True stt=['My date of birth is July 14th, 1975.']
    d09_third_of_nov_1962    expected=1962-11-03 identity_ok=True stt=['My date of birth is the third of November 1962.']
    d10_02_09_1991           expected=1991-02-09 identity_ok=True stt=['My date of birth is 02/09/1991.']
  -- E3: 10 spelled names --
    n01_ellis        spelled_ok=True id_ok=True found=['ellis'] stt='My name is Jordan Ellis, spelled E L L I S.'
    n02_patel        spelled_ok=True id_ok=True found=['patel'] stt='My name is Priya Patel, spelled P A T E L.'
    n03_oconnor      spelled_ok=True id_ok=True found=['oconnor'] stt="My name is Liam O'Connor, spelled O C O N N O R."
    n04_vasquez      spelled_ok=True id_ok=True found=['vasquez'] stt='My name is Elena Vasquez, spelled V A S Q U E Z.'
    n05_nguyen       spelled_ok=True id_ok=True found=['nguyen'] stt='My name is Marcus Gwen, spelled n g u y e n.'
    n06_kowalski     spelled_ok=True id_ok=True found=['kowalski'] stt='My name is Chloe Kowalski, spelled K O W A L S K I.'
    n07_ramirez      spelled_ok=True id_ok=False found=['ramirez'] stt='My name is Sophia Ramirez, spelled R A M I R E Z.'
    n08_cho          spelled_ok=True id_ok=True found=['cho'] stt='My name is David Cho, spelled C H O.'
    n09_mansoor      spelled_ok=True id_ok=True found=['mansoor'] stt='My name is Hannah Mansoor, spelled m a n s o o r.'
    n10_takahashi    spelled_ok=True id_ok=True found=['takahashi'] stt='My name is Noah Takahashi, spelled t a k a h a s h i.'

=== Part US_TTS: 10 calls to gemini-3.8-flash-lite-tts on us ===
  us_tts[00] ok first=  3756 ms
  us_tts[01] ok first=   889 ms
  us_tts[02] ok first=   723 ms
  us_tts[03] ok first=   754 ms
  ERROR [us_tts] ClientError status=HTTP 429/Too Many Requests: {"error":{"code":429,"message":"Resource exhausted...","status":"RESOURCE_EXHAUSTED"}}
  ERROR [us_tts] ClientError status=HTTP 429/Too Many Requests: {"error":{"code":429,"message":"Resource exhausted...","status":"RESOURCE_EXHAUSTED"}}
  us_tts[06] ok first=   827 ms
  us_tts[07] ok first=  1281 ms
  ERROR [us_tts] ClientError status=HTTP 429/Too Many Requests: {"error":{"code":429,"message":"Resource exhausted...","status":"RESOURCE_EXHAUSTED"}}
  ERROR [us_tts] ClientError status=HTTP 429/Too Many Requests: {"error":{"code":429,"message":"Resource exhausted...","status":"RESOURCE_EXHAUSTED"}}

=== Spike 6 Summary ===
  Part A: 60 turns (30 tool, 30 direct) | apologies=0/60 (0.0%) | healthy llm_first > 3s: 0/60
  A tool e2e (eos->first audio)                n=30 min=  3866 p50=  4078 p95=  5292 p99=  5694 max=  5694 ms
  A direct e2e (eos->first audio)              n=30 min=  2750 p50=  3427 p95=  3776 p99=  4563 max=  4563 ms
  A screening time                             n=60 min=   593 p50=  1091 p95=  2472 p99=  2624 max=  3405 ms
  A healthy model first output                 n=60 min=   821 p50=  1082 p95=  2610 p99=  2638 max=  2642 ms
  A TTS first audio                            n=60 min=   671 p50=   842 p95=  1075 p99=  1253 max=  1253 ms
  Part B: fallback answered in time=0/10
  B fallback Flash first output                n=0
  Part C: calls=10 parallel_emitted=1 trimmed_accepted=1 http_400=0
  Part D: 7/9 passed (booking=1/3, code_lookup=3/3, name_lookup=3/3)
  Part E: codes=4/4 ok | dates_identity=8/10 | names_spelled=10/10 names_identity=9/10
  Part US_TTS: ok=6/10 http_429=4 other_errors=0

  Call counts [REAL VERTEX AI]: stt_sessions=83 text_primary=191 text_fallback=10 classifier=128 model_armor=0 tts_global=132 tts_us=10
```

</details>

<details>
<summary>Spike 6 actual output — Part D booking re-run (2026-12-11, owner-approved)</summary>

```text
Spike 6 | mode=LIVE Vertex AI | parts=['D'] | primary=gemini-3.5-flash-lite | fallback=gemini-3.8-flash | stt=gemini-3.5-transcribe-live | tts=gemini-3.8-flash-lite-tts
Screening: classifier=FlashLiteSafetyClassifier model_armor=NoopModelArmorScreener (real=False)
Synthesized 20 fixed utterances via macOS say.

=== Part D: 3 booking + 3 code lookup + 3 name lookup ===
  D-book0-t1               stt=  1208 screen=  2302 llm=  2719 tts=   757 e2e=  7179 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=list_appointment_types,find_available_slots heard='I have 8:00 AM, 8:45 AM, and 9:30 AM Mountain Time tomorrow.'
  D-book0-t2               stt= -4321 screen=  6688 llm=  7014 tts=   908 e2e=  3652 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=propose_booking heard='Book Follow-up Visit on Wednesday, December 2nd at 8 AM Moun'
  D-book0-t3               stt=  1236 screen=  1424 llm=  1474 tts=   906 e2e=  3702 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=commit_pending_action heard="You're booked: Follow-up Visit, Wednesday, December 2nd at 8"
    D-book0 passed=True booked_count=1 committed=True
  D-book1-t1               stt=  1178 screen=  1312 llm=  2031 tts=  1122 e2e=  6894 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=list_appointment_types,find_available_slots heard='I have openings tomorrow at 8:00 AM, 8:45 AM, and 9:30 AM Mo'
  D-book1-t2               stt= -3604 screen=  6040 llm=  6248 tts=  1085 e2e=  4614 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=propose_booking heard='Could you please provide your full last name as well?'
  D-book1-t3               stt=  1173 screen=  1093 llm=   933 tts=   687 e2e=  3869 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=propose_booking heard='Could you please tell me your last name?'
    D-book1 passed=False booked_count=0 committed=False
  D-book2-t1               stt=  1248 screen=  1059 llm=  1328 tts=   773 e2e=  4536 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=find_available_slots heard='I have openings tomorrow morning at 8:00 AM, 8:45 AM, and 9:'
  D-book2-t2               stt= -3055 screen=  5430 llm=  5744 tts=   869 e2e=  3615 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=propose_booking heard='Book Follow-up Visit on Wednesday, December 2nd at 8 AM Moun'
  D-book2-t3               stt=  1247 screen=  1196 llm=  1515 tts=   871 e2e=  3731 ms | model=primary:gemini-3.5-flash-lite retries=0 tools=commit_pending_action heard="You're booked: Follow-up Visit, Wednesday, December 2nd at 8"
    D-book2 passed=True booked_count=1 committed=True

=== Spike 6 Summary ===
  Part D: 2/3 passed (booking=2/3, code_lookup=0/0, name_lookup=0/0)

  Call counts [REAL VERTEX AI]: stt_sessions=3 text_primary=19 text_fallback=0 classifier=12 model_armor=0 tts_global=9 tts_us=0
```

</details>

## Decision Outcome (owner decisions 2026-12-10)

### Architecture and models

1. **Channel:** a microphone button in the existing widget, streaming 16 kHz PCM up and 24 kHz PCM down over a WebSocket route in `conversation-gateway`, behind `VOICE_ENABLED` (off by default). Same origin, so the session cookie, access code, Origin check and rate limits apply unchanged.
2. **Cascade** (`CascadeLive`: STT → the same `LlmAgent` built with `Channel.VOICE` → TTS), isolated behind a small `VoicePipeline` interface.
3. **Voice text model:** `gemini-3.5-flash-lite` as main, with the circuit breaker falling back to `gemini-3.8-flash` on `429` or first-token timeout. Text chat is unchanged (ADR-004). Voice gets its own eval run on Flash-Lite. *(Extended by D1 below; updated 2026-12-11 after Spike 6 Part B measured 0/10 Flash replies within 6 s: `voice_fallback_model` changed to `gemini-3.5-flash-lite` so a 3 s primary timeout or `429` retries Flash-Lite with its 6 s fallback timeout inside the 9 s reply deadline. Because `resilience.py` opens the breaker for 15 s on primary timeout or `429`, during those 15 s each turn gets one 6 s attempt with no retry, a `429` is retried immediately against the same quota, and the log records `model_capacity_fallback` from Flash-Lite to Flash-Lite; owner decided 2026-12-11 to keep the 15 s open period as-is. Unverified live.)*
4. **STT:** `gemini-3.5-transcribe-live` with `language_codes=["en-US"]` and the default 500 ms end-of-speech silence. **TTS:** `gemini-3.8-flash-lite-tts`.
5. **Locations:** all three voice models on `global` by default, each with its own location setting so `us` can be chosen when US ML processing is required (ADR-005). AGENTS invariant 8 is reworded: `GCP_REGION` applies to speech-to-speech Live models, not the cascade.
6. **ADK stays on 2.15.1** for voice v1; an upgrade is a separate PR that re-runs spikes 4 and 5.
7. **Latency target:** end of caller speech → first agent audio (a filler counts on tool turns) **≤ 2.5 s p50 and ≤ 4 s p95**, measured server-side per turn from the STT final transcript and client-side in the widget, reported from the voice eval run and the deployed service. *(Note: the server figure starts at the STT final, so only figures that start at the end of speech are compared with the target; see `docs/plans/voice/V3.2.md` §5.)*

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
22. **Workflow:** seven pull requests in order — (1) spikes, ADR-012 and plan docs; (2) agent core: `VoiceTurnGate`, `VoiceTurnState`, `ConfirmationSignal`, spoken-yes matcher; (3) voice pipeline: held turns, filler pool, silence, limits, fake-audio tests; (4) gateway WebSocket route behind `VOICE_ENABLED`; (5) widget microphone, playback and playback acknowledgement; (6) config and Terraform; (7) voice evals, `transcripts/voice/`, `docs/VOICE.md`, demo and `test-results/`. No tag or branch protection is added for the Part 1 commit (owner decision); it stays in `main`'s history. *(Changed by D7 below: V2, V3, V4 and V5 are each split in two; see `docs/plans/voice/README.md`.)*
23. **Remaining unknowns spiked before PR 3 (Spike 6, 2026-12-11):** Spike 6 exercised `CircuitBreakerLlm` and all 12 tools under `run_live`, settled the Flash fallback (dropped in favour of Flash-Lite retry), code/name/date TTS→STT forms, and `us` TTS `429`s. Still unverified: the cause of Spike 5's Flash-Lite timeouts (not reproduced in 60 Part A turns), Part C's 4/10 follow-up STT silence, live Model Armor latency, same-model failover live, Cloud Run latency in `GCP_REGION` (V6), and audio cost from billing (V7).
24. **Out of scope for v1** (listed in `docs/VOICE.md`): telephony (Twilio or LiveKit SIP, with a separate voice service as the scale-out path) and languages other than English.

## Owner decisions for the build plan (2026-12-10)

Refinements approved with the voice build plan (`docs/plans/voice/README.md` §2). Where these change or extend decisions 1–24 above, these apply.

| # | Decision |
|---|---|
| D1 | **Slow replies.** Keep the Flash fallback, but wait 3 s for Flash-Lite's first output, not 8 s. The caller then hears "One moment, please." With no reply about 10 s after they spoke: "Sorry, I'm having trouble. Could you say that again?" *(Extends decision 3. Updated 2026-12-11 after Spike 6 Part B returned 0/10 Flash replies within 6 s: drop `gemini-3.8-flash` fallback and retry `gemini-3.5-flash-lite` instead via `voice_fallback_model = "gemini-3.5-flash-lite"`. Owner also decided 2026-12-11 to keep the 15 s breaker open period as-is: while open, each turn gets one 6 s attempt with no retry, a `429` retries immediately against the same quota, and logs show `model_capacity_fallback` Flash-Lite → Flash-Lite; unverified live.)* |
| D2 | **Emergency wording.** Voice uses a shorter message than text (exact text in `docs/plans/voice/V2.1.md`). The call stays open. Still a placeholder until clinical sign-off. |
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

* **Good:** the cascade keeps every Part 1 guardrail in tested code through `VoiceTurnGate` and all 12 real tools under `run_live`, with 0/60 apologies on `global` Flash-Lite in Spike 6; tool turns mask latency with cached fillers.
* **Bad:** with the screening hold enabled, Spike 6 direct replies from a laptop measured `3.43 s` p50 / `3.78 s` p95 (above the `2.5 s` p50 target, adding ~0.8 s over Spike 5 even with Model Armor off); voice and text run on different main models so voice needs its own eval record; tool turns depend on a filler phrase to feel responsive; `us` TTS quota remains limited (`4/10` 429s); STT mid-utterance turn splitting and Part C's 4/10 follow-up silence need follow-up in V3.1.

## V6 Pre-Deploy Quota Check (Vertex AI, 2026-12-13)

Owner-approved read-only query (2026-12-13) of Cloud Quotas v1 (`locations/global/services/aiplatform.googleapis.com/quotaInfos`) and Service Usage v1beta1 (`services/aiplatform.googleapis.com/consumerQuotaMetrics`) via ADC against the single GCP project (`$GOOGLE_CLOUD_PROJECT`, omitted). The query script is committed at `docs/adr/spikes/v6_query_voice_quotas.py`; the excerpt below is its verbatim output formatted offline from the JSON snapshots captured during that approved run (not re-run).

| Model | Quota metric | Location | Default / effective limit | Notes |
|---|---|---|---:|---|
| `gemini-3.8-flash-lite-tts` | `aiplatform.googleapis.com/global_generate_content_requests_per_minute_per_project_per_base_model` (`1/min`) | `global` | **Dynamic Shared Quota, no fixed per-model bucket found; ~15 RPM observed in V5.2 (unverified)** | The excerpt rows naming the TTS model are only the bidi `-qcd` buckets (`gemini-3.8-flash-lite-tts-qcd = 10` on `bidi_gen_concurrent_reqs_per_project_per_base_model_global`). The rows that would set an RPM (`{}` fallback buckets on `global_generate_content_requests_per_minute_per_project_per_base_model` with `default=None, effective=None` and `generate_content_audio_gen_per_project_per_base_model_global` with `default=2, effective=2`) name no model. Whether the `2/min` audio-gen fallback bucket applies to `gemini-3.8-flash-lite-tts` is **unknown** (V5.2 observed ~15 RPM before `429`, which exceeds `2/min`, but is unverified). **`PhraseBank` pacing default:** `voice_phrase_bank_min_interval_seconds = 4.0` (derived from the unconfirmed ~15 RPM observation) is wired as a configurable default to verify during the V6 cold-start run (`greeting` + `trouble` finish first and unblock `is_loaded`, while lifecycle and filler phrases continue in priority order in the background). |
| `gemini-3.5-transcribe-live` | `aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model_global` & `bidi_gen_concurrent_reqs_per_project_per_base_model` (`1/10min`) | `global`, `us-central1`, `asia-southeast1` | `10` / `10` concurrent requests | Covers `voice_max_calls_per_instance = 4` on one instance (including temporary 480 s rotation overlap up to 8 streams), but caps project-wide concurrent voice calls across all instances at `10` (below `gateway_max_instances = 5 × 4 = 20`). Owner decision (2026-12-15): accepted for now and carried to V7 (testing runs at most one call at a time, so the limit cannot be reached; document in `docs/VOICE.md` as a known limitation; owner decides on a fix in V7 before `min_instances` goes to `0`). |
| `gemini-3.5-flash-lite` | `aiplatform.googleapis.com/global_generate_content_input_tokens_per_minute_per_base_model` | `global` | DSQ / `-1` (unlimited on `gemini-3.5-flash-lite-qcd`) | No static RPM cap exposed. |

<details>
<summary>Actual output of <code>docs/adr/spikes/v6_query_voice_quotas.py</code> (captured 2026-12-13, project ID omitted)</summary>

```text
=== Cloud Quotas v1 (aiplatform.googleapis.com, non-2.5 voice/TTS/STT matches) ===
Total quotaInfos: 419
- BidiGenContentConcurrentReqsPerProjectPerBaseModel (10 minutes, matched=5)
    dims={'region': 'asia-southeast1', 'base_model': 'gemini-3.5-transcribe-live'} details={'value': '10'} locations=['asia-southeast1']
    dims={'region': 'us-central1', 'base_model': 'gemini-3.5-transcribe-live'} details={'value': '10'} locations=['us-central1']
    dims={'region': 'asia-southeast1', 'base_model': 'gemini-3.5-transcribe-live-preview'} details={'value': '10'} locations=['asia-southeast1']
    dims={'region': 'us-central1', 'base_model': 'gemini-3.5-transcribe-live-preview'} details={'value': '10'} locations=['us-central1']
    dims={'region': 'us-central1', 'base_model': 'gemini-transcribe-live-1'} details={'value': '10'} locations=['us-central1']
- BidiGenContentConcurrentReqsPerProjectPerBaseModelGlobal (10 minutes, matched=5)
    dims={'base_model': 'gemini-3.5-transcribe-live-preview'} details={'value': '10'} locations=['global']
    dims={'base_model': 'gemini-3.5-transcribe-live'} details={'value': '10'} locations=['global']
    dims={'base_model': 'gemini-3.8-flash-lite-tts-qcd'} details={'value': '10'} locations=['global']
    dims={'base_model': 'gemini-3.8-flash-tts-qcd'} details={'value': '10'} locations=['global']
    dims={'base_model': 'gemini-transcribe-live-1'} details={'value': '10'} locations=['global']
- GlobalGenerateContentInputTokensPerDayPerBaseModel (day, matched=1)
    dims={'base_model': 'gemini-3.5-flash-lite-qcd'} details={'value': '-1'} locations=['global']
- GlobalGenerateContentInputTokensPerMinutePerBaseModel (minute, matched=1)
    dims={'base_model': 'gemini-3.5-flash-lite-qcd'} details={'value': '-1'} locations=['global']

=== Service Usage v1beta1 (aiplatform.googleapis.com, voice models & fallback buckets) ===
Total consumerQuotaMetrics: 418
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model unit=1/10min/{project}/{region}/{base_model} dims={} default=1000 effective=1000
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model unit=1/10min/{project}/{region}/{base_model} dims={'region': 'asia-southeast1', 'base_model': 'gemini-3.5-transcribe-live'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model unit=1/10min/{project}/{region}/{base_model} dims={'region': 'us-central1', 'base_model': 'gemini-3.5-transcribe-live'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model unit=1/10min/{project}/{region}/{base_model} dims={'region': 'asia-southeast1', 'base_model': 'gemini-3.5-transcribe-live-preview'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model unit=1/10min/{project}/{region}/{base_model} dims={'region': 'us-central1', 'base_model': 'gemini-3.5-transcribe-live-preview'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model unit=1/10min/{project}/{region}/{base_model} dims={'region': 'us-central1', 'base_model': 'gemini-transcribe-live-1'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model_global unit=1/10min/{project}/{base_model} dims={} default=1000 effective=1000
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model_global unit=1/10min/{project}/{base_model} dims={'base_model': 'gemini-3.5-transcribe-live-preview'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model_global unit=1/10min/{project}/{base_model} dims={'base_model': 'gemini-3.5-transcribe-live'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model_global unit=1/10min/{project}/{base_model} dims={'base_model': 'gemini-3.8-flash-lite-tts-qcd'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model_global unit=1/10min/{project}/{base_model} dims={'base_model': 'gemini-3.8-flash-tts-qcd'} default=10 effective=10
- metric=aiplatform.googleapis.com/bidi_gen_concurrent_reqs_per_project_per_base_model_global unit=1/10min/{project}/{base_model} dims={'base_model': 'gemini-transcribe-live-1'} default=10 effective=10
- metric=aiplatform.googleapis.com/generate_content_audio_gen_per_project_per_base_model_global unit=1/min/{project}/{base_model} dims={} default=2 effective=2
- metric=aiplatform.googleapis.com/global_generate_content_requests_per_minute_per_project_per_base_model unit=1/min/{project}/{base_model} dims={} default=None effective=None
```

</details>

## V6 §0.2 Idle 0-Caller-Turn `CascadeLive` Close Investigation (2026-12-13)

* **Observed in V5.2:** A 31.2 s 0-caller-turn live call (`voice-210b1b0316bc4eaf9f10dbd84f4a8237`) ended when `CascadeLive` closed (`1000 OK`) before `EndReason.SILENCE`, finalizing as `reason="error", error_type=null`.
* **Verified ADK `2.15.1` code path:** `google.adk.live._gemini_stt.GeminiSTT` treats close code `1000` as transient (`_TRANSIENT_CLOSE_CODES`), reopens a session at most `_MAX_RECONNECTS = 2` consecutive times (resetting the counter only after a session lasts `_STABLE_SESSION_S = 30.0` s), and re-raises `APIError(1000)` on the third consecutive close. `CascadeLiveConnection._pump_ingress` closes the live connection on ingress error, and `_live_llm_flow.py` (lines 859, 891) catches `ConnectionClosedOK` / `APIError(code=1000)` with no resumption handle and returns normally without raising. Because `CascadeVoicePipeline._consume_run_live` saw a clean exit with no exception, it ended with `EndReason.ERROR` and `error_type=None`.
* **Live root cause (unverified):** The raw V5.2 local server logs for `voice-210b1b0316bc4eaf9f10dbd84f4a8237` (ADK `GeminiSTT` reconnect warnings and individual STT session durations) are not present locally, so whether Vertex AI `gemini-3.5-transcribe-live` actually closed three consecutive idle sessions in ~31.2 s is **unverified**.
* **Pipeline fix:** `CascadeVoicePipeline._handle_run_live_exit` keeps the planned closing end reason for any active `CallTimers` closing (`ClosingKind.SILENCE`, `ClosingKind.TIME_LIMIT`, or `ClosingKind.TURN_LIMIT`, letting an already-emitted closing reply finish playing before ending). Every other unexpected clean `run_live` exit — when no closing is in progress, at any turn count, including `turns == 0` — ends with `EndReason.ERROR` and a named `error_type` (`"SttSessionClosed"` when `HeldTurnIngress` caught an STT exception, `"LiveStreamClosed"` otherwise), keeping STT failures visible in `voice_call_result=error` and the `voice_call_error_rate` alert. Any change to keep STT sessions alive across idle closes awaits owner decision if observed live (options in `docs/PROGRESS.md`).

## V6 Cloud Run Live Measurements (2026-12-13 / 2026-12-14)

Measured against the deployed single-project `conversation-gateway` Cloud Run service (`1 vCPU`, `1 GiB`, `timeout_seconds = 900`, `VOICE_ENABLED = true`, live `ModelArmorRestClient`, live `FlashLiteSafetyClassifier`, `gemini-3.5-flash-lite` voice text/retry fallback, `gemini-3.5-transcribe-live` STT, `gemini-3.8-flash-lite-tts` TTS, `voice_phrase_bank_min_interval_seconds = 4.0`) using `docs/adr/spikes/v6_cloud_run_voice_measure.py` (access code read from Secret Manager in memory only) plus Cloud Logging and Cloud Monitoring queries.

### Summary Table

| V6 §4 Item | Target | Measured | Verdict | Source |
|---|---|---|---|---|
| Text checks (voice off & on) | Pass | Voice off: owner verified live text chat on `00015-sx2` + local Playwright `6/6`. Voice on (`00016-lzb`): `/health/ready` `200`, `/v1/voice/config` `{"enabled":true}`, text turn `4,803 ms` (`Lot B` reply). | **Met** | `v6_cloud_run_voice_measure.py --mode text-smoke` + owner check |
| Manual browser voice booking | Complete booking | Owner completed live voice booking on `00016-lzb`: latency fine, insurance answer accurate. | **Met** | Owner live browser check (2026-12-13) |
| Latency (direct & tool turns, eos → first audio) | `<= 2.5 s` p50, `<= 4.0 s` p95 (30 direct + 30 tool planned) | **Successful turns:** direct (`n=18 / 30` planned, excl. 5 TTS-429 trouble turns & 1 timeout): **`p50 = 2,084 ms`**, **`p95 = 2,644 ms`** (max `3,206 ms`); tool (`tool_ran=true`, `n=9 / 30` planned): first audio (cached filler) **`p50 = 1,919 ms`**, **`p95 = 2,374 ms`** alongside non-filler answer **`p50 = 3,236 ms`** (above `2.5 s` target), `p95 = 3,480 ms` (excl. `[12]t` whose non-filler audio was the trouble apology, `n=8`: filler `1,976` / `2,382 ms`, non-filler `3,272` / `3,487 ms`).<br>**Trouble-turn rate (single caller):** `11 / 48` (`22.9%`) in rapid-fire Step 2 (~11–12 turns/min); `0 / 40` (`0.0%`) in slower Steps 5–6 (~3.7 turns/min); `11 / 88` (`12.5%`) combined. *(Partial run kept by owner decision after pair `[23]` hit a mid-reply TTS 429 bug fixed in PR #20 `a2205d9`.)* | **Met on successful turns** (first audio; non-filler tool answer p50 `3,236 ms` > `2.5 s`; `direct n=18`, `tool n=9` of 30 planned) | Saved script output (`--mode latency --pairs 30`, timed out before summary printed) + derived splits from Cloud Logging |
| Real Model Armor & screening latency | Measured live | From Cloud Logging (`00016-lzb`): `model_armor_latency` (`n=32`, `0` matched): **`p50 = 39 ms`**, **`p95 = 67 ms`**, max `91 ms`. `voice_screening_latency` (`n=32`, `32/32` `allow`): **`p50 = 751 ms`**, **`p95 = 1,495 ms`**, max `3,002 ms`. | **Met** | From Cloud Logging (`00016-lzb`) |
| Cold start from 0 instances to greeting | `< 10 s` (3 runs planned; **1 run made** by owner decision) | **`31.94 s`** total (`31,944 ms` on `00017-s5q` from confirmed 0 instances): **`23.9 s`** container boot / Python+ADK imports (from Cloud Logging), `27.40 s` cold `POST /v1/chat/sessions`, **`4.72 s`** `voice_phrase_bank_ready` (`greeting` `2,345 ms`, `trouble` `720 ms`, from Cloud Logging), `4.55 s` WS-to-greeting (attempt 1, `0` `voice_unavailable`); full `16/16` `PhraseBank` load `92.2 s` (from Cloud Logging). Text chat is also hit (`27.40 s` session create) when `min_instances = 0`. | **Missed** (`31.9 s > 10 s`; container boot is the bottleneck, not `PhraseBank`) | `--mode cold-start` + from Cloud Logging (`00017-s5q`) |
| 4 concurrent voice calls + 1 text chat on 1 instance | Fits 1 CPU / 1 GiB; latency & text OK | Single instance confirmed (`min=1, max=1`, identical `labels.instanceId` on `00018-nkx`, from Cloud Logging). **CPU peak `7.25%`** (idle `0.48%`), **RAM peak `22.35%`** (~229 MiB, `+~21 MiB`, from Cloud Monitoring). Greetings `8.29–8.32 s` (lazy post-deploy `PhraseBank` recovery after 10 s synthesis timeout under `cpu-throttling: true`, `voice_phrase_bank_ready = 4.77 s` from Cloud Logging). Turn 1 `3.50–5.63 s`; turn 2 `2.63–4.10 s` hit **TTS `429 ClientError`** causing 4 failed turns (`Cascade reasoning turn failed` from Cloud Logging), all 4 recovered cleanly via `TROUBLE` (`a2205d9` fix verified: `0` hangs, `0` silent turns, `4/4` `result="ok"`). Concurrent text chat `[16,153.6 ms, 5,169.7 ms]` (turn 1 `capacity_exhausted` on `gemini-3.8-flash` was **unrelated** Vertex capacity, not voice sharing model quota, from Cloud Logging). | **CPU/RAM met; TTS `429` concurrency failures observed** | `--mode concurrency` + from Cloud Logging & Cloud Monitoring (`00018-nkx`) |
| Shutdown / rollout during a call | Confirm `1012`, write within 10 s SIGTERM, excluded from error ratio | **No synthetic booking created (`write_finished=False`)**: `--shutdown-yes-delay 15` collided with the 15 s `STILL_THERE` prompt, so Invariant 4 blocked `"yes"` (`agent_commit_gate_blocked`, `reason="readback_required"`, from Cloud Logging). Not observed: the rollout completed 33 s after the call ended. Open-call continuity across a deploy and SIGTERM eviction during a call are both unverified live; `1012` and `result="disconnected"` are verified by integration tests (`test_voice_route.py`) only. | **Unverified live (integration tests only)** | `--mode shutdown` + from Cloud Logging (`00018-nkx`) |
| 10-minute long call | Hits 600 s `time_limit` (not 900 s), crosses 480 s STT rotation | **`603.8 s`** client elapsed (`600.4 s` server `voice_call_result` duration from Cloud Logging), **`37` turns**, `0` dropped frames, `0` `error` logs, crossed 480 s STT rotation seamlessly, `TIME_WARNING` at `543.2 s`, ended with `ending_reason="time_limit"`, `close_code=1000`, `result="ok"`. | **Met** | `--mode long-call` + from Cloud Logging (`00019-dfs`) |

### Detailed Outputs & Server-Side Evidence

#### 1. Step 1 (`text-smoke`, voice ON) & Step 2 (`latency --pairs 30`, partial run kept)

- **Step 1 (`conversation-gateway-00016-lzb`, 2026-12-14):**
  ```text
  === Mode: text-smoke ===
    /health/ready: HTTP 200 {"status":"ok","service":"conversation-gateway"}
    /v1/voice/config: HTTP 200 {"enabled":true}
    text turn: 4803 ms | done_keys=['degraded', 'pending_active'] | reply='Free patient parking is available in **Lot B**, located directly in front of the outpatien'
  ```
- **Step 2 actual script output (`conversation-gateway-00016-lzb`, 2026-12-14 `06:44:47Z`–`06:49:26Z`):** Completed 47 turns (24 tool prompts + 23 direct turns across 3 calls; warm greetings `1,532 ms`, `1,481 ms`, `1,485 ms`) before pair `[23]` (`direct(thanks3)`) raised `TimeoutError` after a second-sentence TTS `429 ClientError` left orphaned `reply_id=15` in `CascadeVoicePipeline._unplayed_replies` (fixed in PR #20 `a2205d9` via `_discard_incomplete_replies()`). Because pair `[23]` timed out, **the script's summary block (`--- Latency Summary ---`) never printed.**
  <details>
  <summary>Verbatim per-turn output of <code>v6_cloud_run_voice_measure.py --mode latency --pairs 30</code> (47 completed turns + TimeoutError on pair [23])</summary>

  ```text
  2026-12-14T06:44:47Z
  === Mode: latency (30 tool turns + 30 direct turns) ===
    call 0: greeting=1532 ms
    [00] tool(parking  ) first=  2064 non_filler=  3236 filler=True caption=''
    [00] direct(thanks1) first=  3206 caption=''
    [01] tool(hours    ) first=  1894 non_filler=  3391 filler=True caption=''
    [01] direct(thanks2) first=  2151 caption=''
    [02] tool(insurance) first=  2033 non_filler=  3307 filler=True caption=''
    [02] direct(thanks3) first=  2172 caption=''
    [03] tool(parking  ) first=  2078 non_filler=  2078 filler=False caption=''
    [03] direct(thanks1) first=  2282 caption=''
    [04] tool(hours    ) first=  2420 non_filler=  2420 filler=False caption=''
    [04] direct(thanks2) first=  2191 caption="Sorry, I'm having trouble. Could you say that"
    [05] tool(insurance) first=  2395 non_filler=  2395 filler=False caption="Sorry, I'm having trouble. Could you say that"
    [05] direct(thanks3) first=  2094 caption="Sorry, I'm having trouble. Could you say that"
    [06] tool(parking  ) first=  2722 non_filler=  2722 filler=False caption=''
    [06] direct(thanks1) first=  1828 caption=''
    [07] tool(hours    ) first=  2182 non_filler=  2182 filler=False caption=''
    [07] direct(thanks2) first=  2061 caption=''
    [08] tool(insurance) first=  2005 non_filler=  2005 filler=False caption=''
    [08] direct(thanks3) first=  1827 caption=''
    [09] tool(parking  ) first=  2161 non_filler=  2161 filler=False caption=''
    [09] direct(thanks1) first=  2107 caption=''
    call 1: greeting=1481 ms
    [10] tool(hours    ) first=  2286 non_filler=  3395 filler=True caption=''
    [10] direct(thanks2) first=  2061 caption=''
    [11] tool(insurance) first=  1919 non_filler=  2721 filler=True caption=''
    [11] direct(thanks3) first=  2973 caption="Sorry, I'm having trouble. Could you say that"
    [12] tool(parking  ) first=  1859 non_filler=  3150 filler=True caption="Sorry, I'm having trouble. Could you say that"
    [12] direct(thanks1) first=  2217 caption=''
    [13] tool(hours    ) first=  2134 non_filler=  2134 filler=False caption=''
    [13] direct(thanks2) first=  2018 caption=''
    [14] tool(insurance) first=  2152 non_filler=  2152 filler=False caption=''
    [14] direct(thanks3) first=  1604 caption=''
    [15] tool(parking  ) first=  2228 non_filler=  2228 filler=False caption=''
    [15] direct(thanks1) first=  2180 caption=''
    [16] tool(hours    ) first=  2405 non_filler=  2405 filler=False caption="Sorry, I'm having trouble. Could you say that"
    [16] direct(thanks2) first=  4127 caption="Sorry, I'm having trouble. Could you say that"
    [17] tool(insurance) first=  2472 non_filler=  2472 filler=False caption="Sorry, I'm having trouble. Could you say that"
    [17] direct(thanks3) first=  2239 caption="Sorry, I'm having trouble. Could you say that"
    [18] tool(parking  ) first=  2299 non_filler=  2299 filler=False caption="Sorry, I'm having trouble. Could you say that"
    [18] direct(thanks1) first=  2545 caption=''
    [19] tool(hours    ) first=  2437 non_filler=  2437 filler=False caption=''
    [19] direct(thanks2) first=  1974 caption=''
    call 2: greeting=1485 ms
    [20] tool(insurance) first=  1915 non_filler=  3217 filler=True caption=''
    [20] direct(thanks3) first=  1021 caption=''
    [21] tool(parking  ) first=  2433 non_filler=  3536 filler=True caption=''
    [21] direct(thanks1) first=  1883 caption=''
    [22] tool(hours    ) first=  1891 non_filler=  2805 filler=True caption=''
    [22] direct(thanks2) first=  2163 caption=''
    [23] tool(insurance) first=  2154 non_filler=  2154 filler=False caption=''
  Traceback (most recent call last):
    ...
    File "docs/adr/spikes/v6_cloud_run_voice_measure.py", line 584, in _mode_latency
      tr_direct = await ws_client.say_and_wait_reply(clips[direct_key], expect_tool=False)
  TimeoutError
  ```

  </details>
- **Derived client-side splits (computed offline from the verbatim per-turn lines above; cross-checked against Cloud Logging `tool_ran` and `caption`):**
  - Successful direct turns (`n=18 / 30` planned, excluding 5 TTS-429 trouble turns `[04]d, [05]d, [11]d, [16]d, [17]d` and timed-out `[23]d`): **`min=1,021`, `p50=2,084`, `p95=2,644`, `max=3,206 ms`** (all 23 completed direct turns incl. 5 trouble apologies: `p50=2,151`, `p95=3,183`, `max=4,127 ms`).
  - Tool turns where a tool actually ran (`filler=True` in script output, matching `tool_ran=true` from Cloud Logging, `n=9 / 30` planned — the first 3 pairs of each call before the model answered repeated parking/hours/insurance prompts from session history):
    - First audio (cached filler, `n=9`): **`min=1,859`, `p50=1,919`, `p95=2,374`, `max=2,433 ms`** (excluding `[12]t`, `n=8`: `p50=1,976`, `p95=2,382 ms`).
    - Non-filler answer audio (`n=9`, incl. `[12]t` whose non-filler audio was the trouble apology): **`min=2,721`, `p50=3,236`** (above `2.5 s` target), **`p95=3,480`, `max=3,536 ms`** (excluding `[12]t`, `n=8`: `p50=3,272`, `p95=3,487 ms`).
  - All 24 completed tool prompts (incl. 15 history-answered turns and 5 trouble turns): `first` `min=1,859`, `p50=2,158`, `p95=2,467`, `max=2,722 ms`; `non_filler` `min=2,005`, `p50=2,428`, `p95=3,394`, `max=3,536 ms`.
- **Server-side figures (from Cloud Logging):**
  - Query filter used (`160` entries exported locally to `/tmp/v6-latency-logs.json` on 2026-12-14; temporary local exports are not kept in the repository — re-run the recorded Cloud Logging queries to reproduce these figures):
    `resource.type="cloud_run_revision" AND resource.labels.service_name="conversation-gateway" AND timestamp>="2026-12-14T06:44:40Z" AND (jsonPayload.event="model_armor_latency" OR jsonPayload.event="voice_screening_latency" OR jsonPayload.event="voice_turn_latency" OR jsonPayload.event="voice_client_latency")`
  - `voice_turn_latency` (`tool_ran=true`, `n=9`, from Cloud Logging): `first_audio_ms` `min=684`, `p50=847`, `p95=1,206`, `max=1,242 ms`; `first_non_filler_audio_ms` `min=1,669`, `p50=2,115`, `p95=2,370`, `max=2,371 ms`.
  - `voice_turn_latency` (`tool_ran=false`, `n=39`, from Cloud Logging): `first_audio_ms` `min=731`, `p50=1,070`, `p95=1,626`, `max=3,001 ms`.
  - `model_armor_latency` (`n=32`, `0` matched, from Cloud Logging): `min=15`, `p50=39`, `p95=67`, `max=91 ms`.
  - `voice_screening_latency` (`n=32`, `32/32` `allow`, from Cloud Logging): `min=594`, `p50=751`, `p95=1,495`, `max=3,002 ms`.
  - `voice_client_latency` (`n=48`, from Cloud Logging): `min=1,021`, `p50=2,153`, `p95=2,885`, `max=4,127 ms`.
- **Single-caller TTS limit audit (from Cloud Logging):**
  - Query filter used (`68` entries exported locally to `/tmp/v6-step2-audit.json` on 2026-12-14; temporary local exports are not kept in the repository — re-run this Cloud Logging query to reproduce):
    `resource.type="cloud_run_revision" AND resource.labels.service_name="conversation-gateway" AND timestamp>="2026-12-14T06:40:00Z" AND timestamp<="2026-12-14T06:50:00Z" AND (jsonPayload.event=~"voice_phrase" OR jsonPayload.event="connection open" OR jsonPayload.event="voice_call_result" OR jsonPayload.event="voice_call_ended" OR jsonPayload.event="Cascade reasoning turn failed." OR jsonPayload.event="voice_turn_latency")`
  - **`0` `PhraseBank` events** occurred during `06:40Z`–`06:50Z` (`00016-lzb` finished loading `16/16` phrases 12 h earlier on `2026-12-13T18:39:49Z`), and **`0` other calls overlapped** — all 3 calls ran strictly sequentially on instance `00e8a408bdc8` (`06:45:01Z`–`06:46:40Z`: `20` turns in `98.8 s` ≈ `12.1 turns/min`; `06:46:41Z`–`06:48:23Z`: `20` turns in `101.6 s` ≈ `11.8 turns/min`; `06:48:24Z`–`06:49:28Z`: `8` turns in `63.6 s` ≈ `7.5 turns/min`; overall `48` turns across `4m 27s` ≈ `10.8 turns/min`). No saved log export counts individual TTS HTTP requests per minute in the Step 2 window (a multi-sentence rate of `~15–20+ TTS requests/min` is an **estimate**).
  - **TTS limit:** `429`s on `gemini-3.8-flash-lite-tts` were seen at `15 RPM` or below from `PhraseBank` alone (`7` phrases on `00016-lzb` and `6` on `00017-s5q` while paced at `4.0 s` = `15 RPM`); the real limit is **unknown** and may be shared Vertex capacity (Dynamic Shared Quota) rather than a fixed per-minute quota.
  - **Single-caller trouble-turn rate:**
    - Rapid-fire Step 2 (~11–12 turns/min): **`11 / 48` turns (`22.9%`)** logged `Cascade reasoning turn failed. ClientError` (`5 / 23` = `21.7%` direct turns, `5 / 24` = `20.8%` tool prompts, plus `1` mid-reply failure on turn 48 / pair `[23]d`; per call: `3/20`, `7/20`, `1/8`).
    - Slower single-caller cadence (Step 6 `long-call` at ~3.7 turns/min + Step 5's 3-turn call): **`0 / 40` turns (`0.0%`)** (`0 / 37` in Step 6 with 3 transient TTS retries that succeeded, `0 / 3` in Step 5).
    - Combined V6 single-caller trouble-turn rate (Steps 2 + 5 + 6): **`11 / 88` (`12.5%`)** (`11 / 85` = `12.9%` across Steps 2 + 6).
  - **Startup `PhraseBank` pacing (`4.0 s` interval) on `00016-lzb` (from Cloud Logging):** `voice_phrase_bank_ready` = `10,490.1 ms` (`greeting` `1,945.9 ms`, `trouble` `6,488.9 ms`), 7 optional phrases hit `429` and succeeded on attempt 2, `voice_phrase_bank_loaded` = `98,092.9 ms` (`16/16`, `missing_count=0`).

#### 2. Step 3 (`cold-start`, 1 run from 0 instances; runs #2–#3 skipped by owner decision)

- **Script output (`conversation-gateway-00017-s5q`, `minScale=0`, confirmed `Finished server process [1]` prior to run, 2026-12-14 `18:31:47Z`):**
  ```text
  === Mode: cold-start ===
    session created: 27398 ms
    attempt 1: OK greeting_from_ws=4545 ms total_from_cold_req=31944 ms reply_id=1
  ```
- **From Cloud Logging (`resource.labels.revision_name="conversation-gateway-00017-s5q" AND timestamp>="2026-12-14T18:31:40Z"`):**
  - Cold request → Cloud Run starts instance: `~3.6 s` (`18:31:47.0` → `18:31:50.6`)
  - Container boot & Python/ADK/GenAI/OTel/SQLAlchemy imports (`Starting new instance` → `Started server process [1]`): **`23.9 s`** (`18:31:50.6` → `18:32:14.5`; `/health/ready` succeeded on startup probe attempt 12 at `18:32:16.98`)
  - FastAPI lifespan + `POST /v1/chat/sessions` `201`: `2.6 s` (`18:32:14.5` → `18:32:17.07`)
  - `voice_phrase_bank_ready` (`is_loaded`, `greeting` + `trouble`): **`4,721.1 ms`** (`greeting` `2,345.2 ms` attempt 1; `trouble` `720.0 ms` attempt 1 after 4.0 s pacing slot)
  - Lifecycle phrases (`still_there` `1,704.1 ms`, `goodbye_silence` `3,972.0 ms`, `slow` `2,102.1 ms`, `time_warning` `3,001.2 ms`): all attempt 1 within ~23 s of startup
  - `voice_phrase_bank_loaded` (`16/16`, `missing_count=0`): **`92,204.4 ms`** (6 filler phrases hit `429` and succeeded on attempt 2; `0` `error` logs)
- **Impact & boot-time options (no code changes made):** At `min_instances = 0`, text chat is also hit (`27.40 s` cold session create). `UV_COMPILE_BYTECODE=1` and `startup-cpu-boost: true` are already enabled. Options presented to owner: (A) keep `gateway_min_instances = 1` (~$13/mo idle, 0 s boot, owner decision for this week); (B) lazy-import ADK/GenAI/OTel after binding port 8080 ($0/mo, medium 0.5–1 day effort, drops session create to ~2–4 s while first cold turn still pays part of import); (C) 2 vCPU container and/or prune transitive deps (2× active CPU, low–medium effort, ~20–40% boot reduction, still > 10 s alone); (D) accept ~27–32 s cold start at `min_instances = 0` with a widget "Connecting…" state ($0/mo, low 1–2 h effort).

#### 3. Step 4 (`concurrency`, 4 voice calls + 1 text chat on 1 instance)

- **Script output (`conversation-gateway-00018-nkx`, `minScale=1`, `maxScale=1`, 2026-12-14 `19:05:54Z`–`19:06:29Z`):**
  ```text
  2026-12-14T19:05:54Z
  === Mode: concurrency (4 voice calls + 1 text chat simultaneously) ===
    note: run with gateway_max_instances = 1 (or verify matching labels.instanceId in Cloud Logging voice_call_result entries) so all 4 calls land on one instance.
    voice[0]: {'idx': 0, 'instance_id': 'not-in-headers (check Cloud Logging labels.instanceId)', 'greeting_ms': 8322.2, 'tool_first_ms': 3499.5, 'tool_non_filler_ms': 3499.5, 'direct_ms': 3009.0, 'errors': []}
    voice[1]: {'idx': 1, 'instance_id': 'not-in-headers (check Cloud Logging labels.instanceId)', 'greeting_ms': 8300.6, 'tool_first_ms': 3663.4, 'tool_non_filler_ms': 3663.4, 'direct_ms': 4102.6, 'errors': []}
    voice[2]: {'idx': 2, 'instance_id': 'not-in-headers (check Cloud Logging labels.instanceId)', 'greeting_ms': 8291.2, 'tool_first_ms': 4468.6, 'tool_non_filler_ms': 4468.6, 'direct_ms': 3477.2, 'errors': []}
    voice[3]: {'idx': 3, 'instance_id': 'not-in-headers (check Cloud Logging labels.instanceId)', 'greeting_ms': 8299.7, 'tool_first_ms': 5632.5, 'tool_non_filler_ms': 5632.5, 'direct_ms': 2627.9, 'errors': []}
    concurrent text chat turns (ms): [16153.6, 5169.7]
  ```
- **From Cloud Logging & Cloud Monitoring (`resource.labels.revision_name="conversation-gateway-00018-nkx"`, `19:04Z`–`19:10Z`):**
  - Single-instance verified (from Cloud Logging `voice_call_result`): all 4 calls (`result="ok"`, `reason="caller_ended"`, durations `13.1–13.8 s`) and the text chat request shared identical `labels.instanceId` (`00589257eb0c1761...`).
  - Cloud Monitoring `run.googleapis.com/container/cpu/utilizations`: idle `0.48%` (`0.0048`) → peak **`7.25%`** (`0.0725` of 1 vCPU).
  - Cloud Monitoring `run.googleapis.com/container/memory/utilizations`: baseline `20.28%` (`~208 MiB`) → peak **`22.35%`** (`~229 MiB`, `+~21 MiB` for 4 voice calls + 1 text chat).
  - **TTS `429` failures under concurrency:** 4 simultaneous calls + lazy background `PhraseBank` synthesis hit `gemini-3.8-flash-lite-tts` `429 ClientError` (`429`s were seen at `15 RPM` or below from `PhraseBank` alone; real limit is unknown and may be shared Vertex capacity / Dynamic Shared Quota rather than a fixed per-minute quota), producing `Gemini TTS request failed; retrying. ClientError` and 4 `Cascade reasoning turn failed. ClientError` events (`19:06:27.2Z`–`19:06:28.7Z`, 1 per call on turn 2); all 4 played `TROUBLE` and recovered cleanly (`a2205d9` fix verified: `0` hung calls, `0` silent turns).
  - **~8.3 s first greeting after deploy (`cpu-throttling: true`, from Cloud Logging `timestamp<="2026-12-14T18:52:00Z"`):** On `00018-nkx` startup (`/health/ready` `200` at `18:51:27.632Z`) with no incoming request afterward, Cloud Run throttled idle CPU and background `PhraseBank` `greeting`/`trouble` timed out (**10 s synthesis timeout** in `phrase_bank.py:26-27`, surfaced at `18:51:42.654Z` / `18:51:45.950Z` when `/health/live` woke the throttled container, logging `voice_phrase_bank_unavailable`). When the 4 calls arrived at `19:05:54Z` (restoring full CPU), they shared `PhraseBank.wait_ready()` (`voice_phrase_bank_ready = 4,768.7 ms`), delivering all 4 greetings together at `8,291–8,322 ms`.
  - **Text turn 1 `capacity_exhausted` (`19:06:21.307Z`, from Cloud Logging):** `model_circuit_breaker_transition` (`channel="web"`, `primary_model="gemini-3.8-flash"`, `fallback_model="gemini-3.5-flash-lite"`, `reason="capacity_exhausted"`) came from **unrelated Vertex AI `gemini-3.8-flash` capacity**, NOT voice sharing quota: Cloud Logging confirms the text turn (`19:06:13.364Z`) was the only request to `gemini-3.8-flash`, while all 4 voice calls used `gemini-3.5-flash-lite` exclusively.
  - **Owner decisions (2026-12-14 / 2026-12-15):**
    - **TTS limit (2026-12-14):** Lowering per-instance `voice_max_calls_per_instance` from `4` to `2` does **not** address a project-wide limit (`5 instances × 2 calls` is still `10` concurrent calls, and 1 rapid caller alone hit `22.9%` trouble turns). Owner chose **Option B** (owner will request a Vertex AI TTS quota increase directly) + **Option C** (document the limit).
    - **Post-deploy ~8.3 s first greeting (2026-12-14):** Owner chose **Option C** (accept one ~8.3 s lazy-load greeting after each deploy; no code or `cpu_idle` change).
    - **Steady state (2026-12-14):** `voice_enabled` stays **`true`**; `min_instances` stays **`1`** on both `conversation-gateway` and `scheduling-api` this week (revisit `0` next week).
    - **I3 STT 10-session concurrency cap (2026-12-15):** Accepted for now and carried to V7 — testing runs at most one call at a time, so the limit cannot be reached; document in `docs/VOICE.md` as a known limitation, and owner decides on a fix in V7 before `min_instances` goes to `0`.
    - **N4 PR #20 `a8b52bb` deploy verification (2026-12-15):** Owner accepted local Level 2 + full PR CI (which runs the full suite, coverage gates, and security scans) for that deploy as an owner-approved exception to `AGENTS.md` §5.

#### 4. Step 5 (`shutdown` during `00018-nkx` → `00019-dfs` rollout)

- **Script output (2026-12-14 `19:14:17Z`–`19:15:43Z`, paired with `terraform apply` restoring `max_instance_count: 1 -> 5` which completed at `19:16:16Z`):**
  ```text
  === Mode: shutdown (write in progress during SIGTERM / rollout, hold up to 90 s) ===
    step 1 greeting=1572 ms
    step 2 slots caption=''
    step 3 proposal=True caption=''
    waiting 15.0 s before sending confirming 'yes' (start Cloud Run deploy / SIGTERM so it lands during commit)...
    step 4 sending confirming 'yes' now — trigger deploy / SIGTERM immediately!
    event (35.23 s from yes): {'type': 'ending', 'reason': 'silence'}
    socket closed: code=1000 reason='' elapsed_from_yes=35.49 s
    summary: write_finished=False outcome_status=None outcome_elapsed_s=None close_code=1000 close_elapsed_s=35.49 within_10s_window=False
  ```
- **Honest record (from script output + Cloud Logging `resource.labels.revision_name="conversation-gateway-00018-nkx" AND timestamp>="2026-12-14T19:14:10Z"`):** No synthetic booking was created (`write_finished = False`); confirming `"yes"` was correctly blocked by Invariant 4 (`agent_commit_gate_blocked`, `reason="readback_required"` at `19:15:10.703Z`) because the 15 s delay collided with `STILL_THERE`. Not observed: the rollout completed 33 s after the call ended. Open-call continuity across a deploy and SIGTERM eviction during a call are both unverified live; `1012` and `result="disconnected"` are verified by integration tests (`test_voice_route.py`) only.

#### 5. Step 6 (`long-call`, 10-minute call on `conversation-gateway-00019-dfs`)

- **Script output excerpt (2026-12-14 `19:22:04Z`–`19:32:19Z`; `...` elides intermediate turns 2–28, 31–32, and 35–36, all of which completed cleanly with `ending=None`):**
  ```text
  2026-12-14T19:22:04Z
  === Mode: long-call (10-minute call crossing 480 s STT rotation to 600 s limit) ===
    t=  4.1s greeting=3332 ms max_seconds=600
    t= 19.1s turn= 1 first= 4042 ms ending=None caption=''
    ... (turns 2-28 omitted; first=2022-4372 ms, ending=None) ...
    t=469.9s turn=29 first= 3799 ms ending=None caption=''
    t=487.0s turn=30 first= 2787 ms ending=None caption=''
    ... (turns 31-32 omitted; first=2493-2536 ms, ending=None) ...
    t=533.2s turn=33 first= 2443 ms ending=None caption=''
    t=543.2s TIME WARNING: 'We have about one minute left on this call.'
    t=548.1s turn=34 first= 2173 ms ending=None caption=''
    ... (turns 35-36 omitted; first=2202-2534 ms, ending=None) ...
    t=593.8s turn=37 first= 2775 ms ending=None caption=''
    t=603.5s ENDING reason=time_limit
    t=603.8s closed code=1000 turns=37 warning=True
    summary: elapsed=603.8s turns=37 saw_warning=True ending_reason=time_limit close_code=1000
  ```
- **From Cloud Logging (`resource.labels.revision_name="conversation-gateway-00019-dfs" AND timestamp>="2026-12-14T19:22:00Z"`):** `voice_call_ended` (`reason="time_limit"`, `turns=37`, `dropped_audio_frames=0`, `error_type=null`), `voice_call_result` (`result="ok"`, `reason="time_limit"`, `duration_ms=600380.9`), **`0` `error` logs**. Crossed the 480 s STT session rotation seamlessly (`turn=30` at `487.0 s` in `2,787 ms`). A transient `capacity_exhausted` at `19:27:10Z` tripped `model_circuit_breaker_transition` (`channel="voice"`), fell back via `model_capacity_fallback`, and self-healed via `half_open_probe_succeeded` at `19:27:29Z`.
