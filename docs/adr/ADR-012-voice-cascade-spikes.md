# ADR-012: Part 2 Voice Design — Cascade Spikes and Decisions

* **Status:** Accepted (owner decisions 2026-12-10, based on spikes 4 and 5)
* **Date:** 2026-12-10
* **Deciders:** Project Owner, Engineering
* **Related Docs:** [ADR-003](ADR-003-cascade-live-callbacks.md), [ADR-004](ADR-004-agent-model-choice.md), [ADR-005](ADR-005-gemini-location.md), `docs/PLAN.md` §5.6, [ADK Cascade](https://adk.dev/live/architectures/cascade/index.md)

## Context and Problem Statement

Part 2 adds voice. The owner's working choice is a cascade (`CascadeLive`: STT → the same `LlmAgent` → TTS) behind a microphone in the existing widget, with a target of about 1.5–2.5 s from the end of the caller's speech to the first agent audio. Two questions had to be answered with evidence before the design is fixed:

1. **Behaviour.** Do the Part 1 guardrails still hold under `run_live()`, where `before_agent_callback` fires once per call (ADR-003)? Where can a per-turn hook go, and what happens on barge-in and when the caller speaks during a tool call?
2. **Latency.** Can a cascade on Vertex AI get near the target, and with which models and location?

## Spikes

Both scripts are in `docs/adr/spikes/` and record results; they assert nothing.

* **Spike 4** — [`spike4_voice_cascade_offline.py`](spikes/spike4_voice_cascade_offline.py): offline, zero network calls, fake STT/TTS/text model, `google-adk==2.15.1`. Run: `uv run python -I docs/adr/spikes/spike4_voice_cascade_offline.py`. Ran three times on 2026-12-09; output identical apart from timestamps.
* **Spike 5** — [`spike5_voice_latency.py`](spikes/spike5_voice_latency.py): real Vertex AI calls in the project's single GCP project (read from the environment; never printed). Caller speech is synthetic (macOS `say` → 16 kHz PCM, streamed in real-time 20 ms frames). The text-model stage uses the real voice instruction (`Channel.VOICE`) and all 12 real tool schemas with thinking `LOW`. The end-to-end stage runs `CascadeLive` under `run_live()` with a fake 300 ms `get_clinic_info`. Run on 2026-12-09: `uv run python -I docs/adr/spikes/spike5_voice_latency.py --reps 5 --locations global,us`.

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

## Decision Outcome (owner decisions 2026-12-10)

### Architecture and models

1. **Channel:** a microphone button in the existing widget, streaming 16 kHz PCM up and 24 kHz PCM down over a WebSocket route in `conversation-gateway`, behind `VOICE_ENABLED` (off by default). Same origin, so the session cookie, access code, Origin check and rate limits apply unchanged.
2. **Cascade** (`CascadeLive`: STT → the same `LlmAgent` built with `Channel.VOICE` → TTS), isolated behind a small `VoicePipeline` interface.
3. **Voice text model:** `gemini-3.5-flash-lite` as main, with the circuit breaker falling back to `gemini-3.8-flash` on `429` or first-token timeout. Text chat is unchanged (ADR-004). Voice gets its own eval run on Flash-Lite. *(Extended by D1 below: 3 s first-token wait for Flash-Lite, "One moment, please.", and an apology at ~10 s.)*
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
23. **Remaining unknowns are spiked before PR 3:** the cause of the Flash-Lite end-to-end timeouts (per-turn error and `429` logging), the real `CircuitBreakerLlm` inside `CascadeLive`, latency from Cloud Run once deployed (with owner approval), and audio cost from billing after the voice eval run.
24. **Out of scope for v1** (listed in `docs/VOICE.md`): telephony (Twilio or LiveKit SIP, with a separate voice service as the scale-out path) and languages other than English.

## Owner decisions for the build plan (2026-12-10)

Refinements approved with the voice build plan (`docs/plans/voice/README.md` §2). Where these change or extend decisions 1–24 above, these apply.

| # | Decision |
|---|---|
| D1 | **Slow replies.** Keep the Flash fallback, but wait 3 s for Flash-Lite's first output, not 8 s. The caller then hears "One moment, please." With no reply about 10 s after they spoke: "Sorry, I'm having trouble. Could you say that again?" *(Extends decision 3.)* |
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

* Latency from Cloud Run in `GCP_REGION`, real (non-synthetic) voices and accents, noisy rooms, and echo from speakers.
* `CircuitBreakerLlm` running inside `CascadeLive`, and the real 12 tools under `run_live`.
* The cause of the Flash-Lite end-to-end timeouts.
* Cost: Vertex pricing for the audio models could not be read.
* Speech-to-speech (`gemini-3.8-live`) latency.

## Consequences

* **Good:** the cascade keeps every Part 1 guardrail in tested code and meets the latency target on direct replies with Flash-Lite; tool turns meet it with the filler; the remaining risks are named and have a spike planned.
* **Bad:** voice and text run on different main models, so voice needs its own eval record; tool turns depend on a filler phrase to feel responsive; regional TTS quota and the unexplained timeouts need follow-up before a demo.
