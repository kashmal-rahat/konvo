# Voice plan: V2.1 to V7

Plan for the rest of Part 2 (voice). Written 2026-12-10 against `main` at `6e79dc8`, `google-adk` 2.15.1 and `google-genai` 2.34.0. No production voice code exists yet.

- Requirements: [brief-part2.md](../../brief-part2.md) and [brief.md](../../brief.md). These win over everything else.
- Agreed design: [ADR-012](../../adr/ADR-012-voice-cascade-spikes.md), plus the owner decisions in §2 below.
- Rules and test levels: [AGENTS.md](../../../AGENTS.md).
- This plan adds the detail needed to build. If it conflicts with the briefs, AGENTS.md or the code you find, stop and ask the owner.

Milestones, one session and one pull request each, in this order:

| # | File | Delivers |
|---|---|---|
| 1 | [V2.1](V2.1.md) | Spoken-turn rules: yes matching, readbacks, spoken wording (pure Python) |
| 2 | [V2.2](V2.2.md) | `VoiceTurnGate` and the voice agent under `run_live` |
| 3 | [V2.5](V2.5.md) | Spike 6 on real Vertex AI (needs owner approval to run) |
| 4 | [V3.1](V3.1.md) | `VoicePipeline`: a complete call with fake audio |
| 5 | [V3.2](V3.2.md) | Greeting, filler, silence, time limits, latency numbers |
| 6 | [V4.1](V4.1.md) | Gateway storage: lease renewal, call limits, retention |
| 7 | [V4.2](V4.2.md) | WebSocket route behind `VOICE_ENABLED` |
| 8 | [V5.1](V5.1.md) | Browser audio: microphone, playback, call client |
| 9 | [V5.2](V5.2.md) | Call screen in the widget, browser end-to-end test |
| 10 | [V6](V6.md) | Config, Terraform, approved deploy, Cloud Run latency |
| 11 | [V7](V7.md) | Live voice eval, transcripts, `docs/VOICE.md`, demo |

```text
V2.1 ─ V2.2 ─ V2.5 ─ V3.1 ─ V3.2 ─┐
                     V4.1 ────────┴─ V4.2 ─ V5.1 ─ V5.2 ─ V6 ─ V7
```

After V6, the two clean-up pull requests (`fix/voice-cleanup` and `fix/voice-screening-deadline`) and then the owner's pre-V7 manual checks come before V7 (see [V7.md](V7.md) §6).

V4.1 depends only on `main`, so it can be built any time before V4.2. V5.1 needs only the message contract in §5.4, but is planned after V4.2 so it can be tried against the real route.

---

## 1. How a call works

| Component | Responsible for |
|---|---|
| Widget (`web/chat-widget/src/voice/`) | Microphone, resampling, playback, reporting when a reply has fully played, captions, call controls |
| Gateway route (`conversation_gateway/voice/`) | Who may call, limits, session lock, WebSocket messages. No conversation logic |
| `VoicePipeline` (`riverbend_agent/voice/`) | One call: runs `Runner.run_live`, holds turns, plays cached phrases, silence and time limits |
| `VoiceTurnGate` (`riverbend_agent/voice/`) | One model request: turn counting, safety screening, fixed replies, deadlines |
| `policy/` | Every rule, as pure functions and plain state |
| Existing tools, API client, `scheduling-api` | Unchanged |

1. The patient clicks the microphone. Inside that click the widget starts its `AudioContext`, asks for the microphone and opens the WebSocket.
2. The gateway checks Origin, the session cookie, rate limits, capacity, the session lock and the call limits, then starts a pipeline with a new ADK session.
3. The cached greeting plays. The caller can talk over it.
4. Microphone audio goes to `GeminiSTT`. Partial transcripts become captions. After 500 ms of silence a final transcript becomes a caller turn.
5. `VoiceTurnGate` counts the turn, matches crisis phrases, then runs screening and the text model side by side. Nothing is released until screening passes.
6. If the model calls a tool, the existing gates run first (verification, offered slot, identity, commit). A cached filler plays while the tool runs. Anything the caller finishes saying meanwhile is held, but screened at once: an emergency is answered immediately (D8).
7. The reply goes through redaction and `GeminiTTS` to the widget. Every audio chunk carries its reply number.
8. For a booking or change, **our code speaks the readback**, not the model. The widget reports when it has fully played. Only then can the caller's next "yes" commit.
9. Our code also speaks the result and confirmation code, and the widget shows them on a card.
10. The call ends when the caller hangs up, stays silent, or reaches a limit. A write in progress always finishes first. Nothing is stored but text.

### Three calls that go wrong

- **"Yes" spoken over the readback.** The readback is cut off, so it was never played. The model calls `commit_pending_action`, the gate blocks it with `readback_required`, and our code reads the details again. The next clean "yes" commits.
- **"Yes." then, after a pause, "but make it three."** If the second part starts before the write, the speech onset cancels the turn. Both parts are then treated as one turn, "Yes. but make it three", which is not a yes. If the write has already been sent it completes and is reported, and the caller can change it.
- **A cough while the result is being prepared.** The onset cancels the reply and no words follow. After 2.5 s the pipeline asks the gate to resume, and the result is spoken.

## 2. Owner decisions made for this plan (2026-12-10)

V2.1 records these in ADR-012 and `docs/MILESTONES.md`.

| # | Decision |
|---|---|
| D1 | **Slow replies.** Wait 3 s for Flash-Lite's first output, not 8 s. The caller then hears "One moment, please." With no reply about 10 s after they spoke: "Sorry, I'm having trouble. Could you say that again?" *(Updated 2026-12-11 after Spike 6 Part B returned 0/10 Flash replies within 6 s: drop `gemini-3.8-flash` fallback and retry `gemini-3.5-flash-lite` instead via `voice_fallback_model = "gemini-3.5-flash-lite"`, keeping the 15 s breaker open period.)* |
| D2 | **Emergency wording.** Voice uses a shorter message than text (exact text in V2.1). The call stays open. Still a placeholder until clinical sign-off |
| D3 | **Greeting.** "Hi, this is Riverbend's automated scheduling assistant. I can book, change or cancel a visit, or answer insurance questions. How can I help?" |
| D4 | **Confirmation codes are read back before lookup**, as names and dates of birth already are |
| D5 | **During a call the screen shows captions, proposals and results only.** Typing, slot buttons and Confirm are off. A spoken yes is the only way to confirm. The result card stays after the call |
| D6 | **A total daily cap** on voice minutes across all sessions, 300 by default, on top of the per-session limits |
| D7 | **V2, V3, V4 and V5 are each split in two** |
| D8 | **Emergencies interrupt everything**: a running tool, a readback, the turn limit and a goodbye line. A write in progress still finishes. Its result is shown at once and spoken with the next reply. Changes ADR-012 decision 10 |
| D9 | **Spoken yes:** a yes word where everything else said also agrees ("yes, please book it"). An action verb must match the proposal. Agreement with no yes word gets one re-ask. Changes ADR-012 decision 12 |
| D10 | **A yes repeated after the apology counts**, if the first answer was a yes to a fully played readback and only the apology (and "One moment, please.") was spoken since. Exception to ADR-012 decision 13 and AGENTS invariant 4 |

## 3. Findings that shape the design

"Tested" means run offline on 2026-12-10 with the pinned ADK, a fake STT, TTS and model, and where noted the real Riverbend agent with the in-memory `scheduling-api`. The scripts were throwaway, so each milestone turns the result it relies on into a permanent test. ADK paths are under `.venv/lib/python3.13/site-packages/google/adk/`.

### 3.1 The Part 1 agent does not work under `run_live` as it stands

| # | Finding | Evidence | Answer |
|---|---|---|---|
| F1 | `turn_count` stays at 1 for the whole call, so a later yes can never be "the next turn" | Tested, real agent. Only [before_agent.py](../../../packages/riverbend_agent/src/riverbend_agent/adk_callbacks/before_agent.py) increments it, once per call | `VoiceTurnState` counts turns (V2.1) |
| F2 | Every spoken booking is refused with `patient_identity_not_provided` | Tested, real agent. `_patient_texts` in [before_tool.py](../../../packages/riverbend_agent/src/riverbend_agent/adk_callbacks/before_tool.py) reads `event.content`; speech arrives as `input_transcription` | `TurnSource` (V2.2) |
| F3 | The per-turn model-call cap fires on the ninth caller turn of a call | Tested, real agent. The counter resets only in `before_agent_callback` | Voice doesn't install `before_model_callback`; the gate counts (V2.2) |
| F4 | The instruction is built once, so verification status, pending action and clinic time go stale | Tested: two turns had identical instructions after a state change. `send_context_update` in `live/_cascade_live_connection.py` does nothing | The gate adds the dynamic context to every request (V2.2) |
| F5 | State captured in `before_agent_callback` stays current through the call, including after tool writes | Tested with `InMemorySessionService` and `DatabaseSessionService` (SQLite) | The gate reads it (V2.2) |
| F6 | `temp:` values sent once with `LiveRequest.state_delta` reach every tool call and are not stored | Tested, both session services | Client IP and session hashes are sent this way (V3.1) |
| F7 | `check_commit_allowed` clears the proposal on anything but a yes, which conflicts with ADR-012's re-ask and interrupted-readback rules | [guards.py](../../../packages/riverbend_agent/src/riverbend_agent/policy/guards.py) | A spoken branch in the same function (V2.1) |

### 3.2 Cascade behaviour

| # | Finding | Evidence | Answer |
|---|---|---|---|
| F8 | Two tool calls in one response return separately. The model is called again before the second result exists, and the caller hears two replies | Tested. `launch_function_calls_live` in `flows/llm_flows/tools/_live_caller.py` | The gate keeps only the first call (V2.2) |
| F9 | A caller turn that finishes during a tool call lands between the call and its result, and later requests fail | [ADK cascade docs, "Considerations"](https://adk.dev/live/architectures/cascade/index.md), spike 4 B | Hold the turn (V3.1), plus an order repair in the gate (V2.2) |
| F10 | Spike 4's hold wrapper blocks inside the STT generator, so barge-in is missed while a turn is held. A queue-based wrapper fixes it | Tested: barge-in on the post-tool reply worked | `HeldTurnIngress` (V3.1) |
| F11 | Speech onset while the model is thinking cancels the turn and leaves consecutive caller texts in history | Tested | Trailing caller texts count as one turn (V2.1) |
| F12 | An onset with no words (cough, door) cancels the reply and nothing replaces it | Tested. `_gemini_stt.py` emits `UserSpeechStarted` on activity, but `UserTurnFinished` only with text | Resume after 2.5 s (V3.1) |
| F13 | If the caller is mid-sentence when a tool returns, the reply talks over them, because their onset was already used up | Read in `_on_speech_started`; repeating the onset was tested and works | The gate stays silent and the caller's words are answered (F33) |
| F14 | `queue.close()` lets a running tool finish (up to 10 s) and records its result. Cancelling the consumer kills the tool | Tested. `_TOOL_FINISH_TIMEOUT_SECONDS` in `live/_flow_utils.py` | Every ending uses `close()` first (V3.1) |
| F15 | A failed turn is silent: only `CASCADE_TURN_FAILED` | `_run_turn` in `_cascade_live_connection.py` | Gate apology, then cached audio (V2.2, V3.2) |
| F16 | The `interrupted` event can arrive after the next turn has begun | Tested, real agent | "Played" is set only by positive evidence, never assumed until interrupted |
| F17 | Extra parameters on an audio blob's MIME type survive to the `run_live` events | Tested | Reply numbers travel with the audio (§5.3) |
| F18 | `CircuitBreakerLlm` works inside `CascadeLive`, but uses one first-token timeout for both models. With 3 s, Flash would also be cut off after 3 s and the 10 s in D1 never used | Tested: a fallback slower than the timeout ended in `CASCADE_TURN_FAILED`. [resilience.py](../../../packages/riverbend_agent/src/riverbend_agent/resilience.py), `_run_model_stream` | A separate fallback timeout (V2.2) |
| F19 | The real commit tool finishes after `queue.close()` and its result event is delivered. After cancelling the reader, only an `unknown` result was captured | Tested, real agent, with a slowed write | As F14 |
| F20 | Our code speaking the readback and result works, including refusing a yes spoken over the readback | Tested, real agent, real booking | Design choice T1 below |
| F33 | If the gate returns nothing while the caller is mid-sentence, their words are answered next, and after mere noise the resume marker brings the reply back. Repeating the onset instead let 765 ms of the cancelled readback out first | Tested, both ways | V2.2 |
| F34 | A caller turn passed on while a tool runs is answered at once and the tool still finishes. If the reply has already begun, an onset sent first cuts it. History is valid after the order repair | Tested | Emergencies (V2.2, V3.1) |
| F35 | `Gemini(client_kwargs={"location": ...})` raises `ValueError` unless environment variables select Vertex AI. With `enterprise`, `project` and `location` it works | Tested | `vertex_client_kwargs` (V2.2) |

### 3.3 Services and platform

| # | Finding | Source |
|---|---|---|
| F21 | `gemini-3.5-transcribe-live` and `gemini-3.8-flash-lite-tts` are both listed for `global`, `us` and `eu`. The pinned ADK's TTS docstring says `global` only and is older. ADR-012's location settings stand | [Transcribe](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-5-transcribe), [Flash-Lite TTS](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-8-flash-lite-tts) |
| F22 | A live transcription stream lasts up to 10 minutes. ADK replaces it after 480 s between utterances | Transcribe page; `_SESSION_ROTATION_S` in `live/_gemini_stt.py` |
| F23 | A WebSocket on Cloud Run is one request and is cut at the request timeout. Ours is 120 s. The maximum is 60 min. An instance with an open socket counts as active and keeps its CPU | [Cloud Run WebSockets](https://docs.cloud.google.com/run/docs/triggering/websockets) |
| F24 | OpenTelemetry creates a span for every WebSocket message: 44 spans for 20 frames each way, 1 with `exclude_spans=["receive","send"]` | Tested with the installed package |
| F25 | Starlette reports `ws`/`wss`, so `_request_origin` in [app.py](../../../services/conversation_gateway/src/conversation_gateway/http/app.py) would never match a browser's `https` Origin | Tested |
| F26 | The current CSP allows a same-origin AudioWorklet file and a same-origin WebSocket, and blocks `blob:` worklets. The handshake sends the `SameSite=Strict` cookie | Tested in Chromium. [Fetch](https://fetch.spec.whatwg.org/) puts `audioworklet` under `script-src` |
| F27 | Audio may be blocked until the user interacts with the page | [Web Audio, "allowed to start"](https://webaudio.github.io/web-audio-api/) |
| F28 | Chromium's `--use-fake-device-for-media-stream` hung in `getUserMedia` on the planning machine. Replacing `getUserMedia` with a generated stream worked | Tested, Playwright 1.65.1 |
| F29 | The retention purge deletes only the ADK session whose id equals the browser session id, so voice sessions would be kept for ever | [purge.py](../../../services/conversation_gateway/src/conversation_gateway/persistence/purge.py) |
| F30 | A refusal before the WebSocket is accepted reaches the page only as a generic failure, so the widget could not say why | WebSocket API behaviour. Refusals meant for the patient are sent after accepting |
| F31 | ADK 2.16.0 (2026-12-03) is out. We stay on 2.15.1 (ADR-012 decision 6). Its live change discards `before_model_callback` edits to request config, which this design doesn't use | [Changelog](https://github.com/google/adk-python/blob/main/CHANGELOG.md) |
| F32 | Vite's library build turns `new URL("./file.js", import.meta.url)` into an inline `data:` URL, which our CSP blocks. With the file name in a variable it stays a normal URL | Tested with the installed Vite 6.4.6 |

## 4. Technical choices made in this plan

| # | Choice | Why |
|---|---|---|
| T1 | Our code words the readbacks, lookup readbacks and commit results. The model isn't called for them | The words the caller agrees to are exactly what will be written. It is also about one model call faster, and "unknown" is never reported as "failed" |
| T2 | The model still makes every tool call | AGENTS invariant 4 forbids synthetic function calls |
| T3 | One `LlmAgent` and one gate per call. Speech and model clients, circuit breaker, screeners and API client are shared per process | Per-call state can't leak between calls; clients keep their connections |
| T4 | Voice code lives in `riverbend_agent/voice/`, not the gateway | The V7 eval and the gateway use the same pipeline |
| T5 | If screening asks for a medical-advice refusal, the first answer is discarded and the model is called again with the directive | Same behaviour as Part 1. Costs about 1 s on rare turns |
| T6 | Voice turn cap of 80, not 40 | Short spoken exchanges can exceed 40 in 10 minutes. Time is the main limit |
| T7 | The voice circuit breaker stays open for 15 s after a primary timeout or `429`, not 60 s | Kept at 15 s by owner decision (2026-12-11) after Spike 6 switched `voice_fallback_model` to `gemini-3.5-flash-lite`: while open, each turn gets one 6 s attempt with no retry, then probes back at 3 s after 15 s (unverified live) |
| T8 | A malformed spoken code is not sent to `verify_patient` and doesn't count as a failed attempt | It can't match anything, and is almost always a mishearing |
| T9 | Daily limits use a rolling 24 hours on the database clock | No time-zone edge, and the same on every instance |
| T10 | The reply deadline is 9 s from the final transcript, with 6 s for the Flash-Lite retry | The transcript arrives about 1.1 s after speech ends (spike 5), so the apology comes at about 10 s, as D1 says |

## 5. Shared interfaces

Names and fields here are fixed. Change one only by updating this section in the same pull request.

### 5.1 Turn state — created in V2.1, `riverbend_agent/policy/voice_turns.py`

Pure Python, held in memory for one call, never stored or logged. Fields holding caller words or identity use `repr=False`.

```python
class SpokenReply(StrEnum):
    YES = "yes"
    UNCLEAR = "unclear"
    OTHER = "other"


class ReadbackKind(StrEnum):
    ACTION = "action"  # key = pending_action_id
    LOOKUP = "lookup"  # key = lookup_key(...)


class ReadbackStatus(StrEnum):
    CONFIRMED = "confirmed"
    NOT_HEARD = "not_heard"
    REJECTED = "rejected"


class TurnVerdict(StrEnum):
    CONTINUE = "continue"
    REASK = "reask"


class VoiceTurnState:
    turn: int  # caller turns so far
    caller_text: str  # all of the current turn
    caller_texts: list[str]  # one entry per turn
    llm_calls: int  # in the current turn
    session_state: ReadableState | None
    resume_marker: str  # random per call, see V3.1

    def begin_turn(self, text: str, *, is_new: bool) -> TurnVerdict: ...
    def offer_readback(
        self,
        kind: ReadbackKind,
        key: str,
        text: str,
        reply_id: int,
        action_type: PendingActionType | None = None,
    ) -> None: ...
    def readback_text(self, kind: ReadbackKind, key: str) -> str | None: ...  # any offered earlier
    def set_outcome(self, text: str, reply_id: int | None) -> None: ...  # None: not spoken yet
    def take_unheard_outcome(self, reply_id: int) -> str | None: ...
    def mark_played(self, reply_id: int) -> None: ...
    def suspend_readback(self) -> None: ...
    def readback_status(self, kind: ReadbackKind, key: str) -> ReadbackStatus: ...
    def consume_readback(self) -> None: ...
    def fail_turn(
        self, *, spoke: bool
    ) -> None: ...  # spoke is true if model words or a function call were released this turn
```

### 5.2 Agent — created in V2.2, `riverbend_agent/voice/`

```python
class VoiceTurnHooks(Protocol):            # the pipeline implements this; default does nothing
    def current_reply_id(self) -> int: ...              # the agent's reply, never a cached phrase
    def caller_is_speaking(self) -> bool: ...
    def on_tool_requested(self) -> None: ...            # gate released a function call
    def on_tool_started(self, tool_name: str) -> None: ...   # every gate allowed it
    def on_reply_deferred(self) -> None: ...            # gate stayed silent: caller is speaking
    def on_slow_reply(self) -> None: ...
    def on_turn_limit(self) -> None: ...

@dataclass(frozen=True)
class VoiceAgentServices:                  # shared per process
    api_client: SchedulingApiClient
    clock: Clock
    classifier: SafetyClassifier
    model_armor: ModelArmorScreener
    text_model: BaseLlm                    # circuit breaker, or a scripted model in tests

class VoiceTurnScreener:                   # one per call, shared by the gate and the held-turn wrapper
    async def screen(self, text: str) -> ScreeningResult: ...   # each exact text is screened once

def build_voice_agent(settings: AgentSettings, *, turn: VoiceTurnState, hooks: VoiceTurnHooks,
                      stt: LiveIngress, tts: LiveEgress, services: VoiceAgentServices,
                      screener: VoiceTurnScreener) -> LlmAgent
```

### 5.3 Pipeline — created in V3.1, `riverbend_agent/voice/`

```python
@dataclass(frozen=True)
class VoiceCallContext:
    user_id: str  # browser chat session id
    call_id: str  # ADK session id: "voice-" + uuid4 hex
    client_ip_hash: str
    session_ref_hash: str
    max_seconds: int  # already reduced to what the limits allow


class VoicePipeline(Protocol):
    def events(self) -> AsyncIterator[VoiceEvent]: ...  # ends after CallEnded
    def send_audio(self, pcm: bytes) -> None: ...  # 16 kHz PCM16LE mono
    def playback_done(self, reply_id: int) -> None: ...
    def request_end(self, reason: EndReason) -> None: ...  # idempotent


class VoicePipelineFactory(Protocol):
    async def start_call(self, call: VoiceCallContext) -> VoicePipeline: ...
```

`VoiceEvent` is a union of frozen dataclasses: `AudioOut(reply_id, pcm)`, `ReplyEnd(reply_id)`, `ClearAudio()`, `CallerCaption(text, final)`, `AgentCaption(reply_id, text, final)`, `StateChanged(state)`, `Proposal(summary)`, `Outcome(payload)`, `CallEnding(reason)`, `CallEnded(reason)`.

`state` is `listening`, `thinking`, `working` (a tool is running) or `speaking`.

`EndReason`: `caller_ended`, `disconnected`, `silence`, `time_limit`, `turn_limit`, `session_ended`, `lease_lost`, `slow_client`, `error`.

Reply numbers start at 1 and only go up within a call, shared by agent replies and cached phrases. Numbers can be skipped, because a turn that only calls a tool uses one without any audio. Inside `run_live` they travel as MIME parameters: `audio/pcm;rate=24000;reply=7`. The last chunk is 20 ms of silence with `;last=1` added.

### 5.4 WebSocket — created in V4.2, used by V5.1

`GET /v1/voice/config` returns `{"enabled": bool}` with no session needed. The call is `GET /v1/chat/sessions/current/voice`, upgraded to a WebSocket.

**Binary frames.** Up: raw PCM16LE mono 16 kHz, normally 2,048 bytes (64 ms), never more than 6,400. Down: 4 bytes little-endian unsigned reply number, then PCM16LE mono 24 kHz.

**Widget to gateway (JSON)**

| `type` | Fields | Meaning |
|---|---|---|
| `playback_done` | `reply_id` | The whole reply came out of the speaker |
| `latency` | `reply_id`, `ms` | End of caller speech to first audio, measured in the browser |
| `end` | | The caller ended the call |

**Gateway to widget (JSON)**

| `type` | Fields |
|---|---|
| `ready` | `max_seconds` |
| `state` | `state` |
| `caller_caption` | `text` (replaces the previous one), `final` |
| `agent_caption` | `reply_id`, `text` (added to that reply; when `final`, replaces it), `final` |
| `reply_end` | `reply_id` |
| `clear` | Stop playback and drop queued audio |
| `proposal` | `summary`: same shape as `PendingActionSummary` |
| `outcome` | `outcome`: same shape as the SSE `done` event's `outcome`, plus `message` |
| `ending` | `reason` |
| `error` | `code`, `message` |

**Close codes**

| Code | `error.code` | Widget says |
|---|---|---|
| 1000 | | Call ended |
| 4400 | `invalid_message` | Something went wrong |
| 4401 | `session_expired` | Session expired, start a new chat |
| 4408 | `rate_limited` | Too many attempts, wait a minute |
| 4409 | `turn_in_progress` | Wait for the current reply, then try again |
| 4429 | `voice_limit_reached` | Today's voice limit is reached, please type |
| 4503 | `voice_busy` | All lines are busy, please type |
| 1011 | `voice_unavailable` | Voice isn't available, please type |
| Any other code (for example 1006, or 1012 when the server restarts) | `connection_lost` | Call ended unexpectedly |

`lease_lost` and a drain timeout close with 1011 `voice_unavailable`. `slow_client` ends without a close frame, so the browser sees 1006.

A disallowed Origin or disabled voice is refused before accepting (HTTP 403 in the browser).

### 5.5 Storage — created in V4.1

`SessionLockStore.renew(lease, *, ttl_seconds=45.0) -> SessionLease | None` and `VoiceCallStore` with `reserve`, `heartbeat` and `finish` (V4.1).

### 5.6 Settings

In `AgentSettings`, created in V2.2, unless another milestone is named. The gateway gets matching fields in V4.2.

| Setting | Default |
|---|---|
| `voice_text_model` / `voice_fallback_model` | `gemini-3.5-flash-lite` / `gemini-3.5-flash-lite` *(Spike 6, 2026-12-11: retry Flash-Lite instead of Flash)* |
| `voice_stt_model` / `voice_tts_model` | `gemini-3.5-transcribe-live` / `gemini-3.8-flash-lite-tts` |
| `voice_text_location`, `voice_stt_location`, `voice_tts_location` | `global` |
| `voice_tts_voice` | `Kore` |
| `voice_first_token_timeout_seconds` | 3.0 |
| `voice_fallback_first_token_timeout_seconds` | 6.0 |
| `voice_reply_deadline_seconds` | 9.0 |
| `voice_circuit_open_seconds` | 15.0 |
| `voice_max_turns` | 80 |
| `voice_resume_seconds` (V3.1) | 2.5 |
| `voice_silence_prompt_seconds`, `voice_silence_end_seconds` (V3.2) | 8.0, 8.0 |
| Gateway, V4.2: `voice_enabled` | `false` |
| `voice_max_call_seconds` | 600 |
| `voice_max_calls_per_instance` | 4 |
| `voice_max_calls_per_session_per_day` | 3 |
| `voice_max_minutes_per_session_per_day` | 20 |
| `voice_max_minutes_per_day` | 300 |
| Gateway, V5.2: `voice_speech_mode` | `live` (`fake` only in local stub mode) |

## 6. Protecting text chat

- The Part 1 suites pass **unchanged** in every milestone. Editing an existing assertion to make it pass is a stop-and-ask event. Adding fields to fakes or fixtures is fine.
- `build_agent(settings, Channel.WEB)` keeps its signature and behaviour. V2.1 adds a byte-for-byte instruction test before splitting `InstructionProvider`.
- `core.md`, `web.md`, Part 1 messages and the typed-yes matcher don't change. Voice has its own versions.
- Voice never uses the text session's history, proposal or verification. It shares the browser session, lockout identity and lock.
- With `VOICE_ENABLED=false` (the default) no voice clients, phrases or routes are active, and the widget looks as it does today.
- A failure to start voice never stops the gateway or fails `/health/ready`. The route reports `voice_unavailable`.
- V6 runs the text E2E suite and a text smoke test against the deployed service before voice is switched on.

## 7. Requirements

"Shared" means the Part 1 tool or API rule is reused. The test shows that it also works by voice.

| Requirement | Milestone | Proved by |
|---|---|---|
| **Part 2** | | |
| Do everything from Part 1 by speaking | V3.1, V7 | `tests/voice/test_call_flows.py` (all six flows plus type change, FAQ and unknown); voice eval `voice/booking`, `cancel`, `reschedule`, `confirm`, `insurance`, `faq` |
| One shared core, no fork | V2.2 | `test_voice_agent_live.py::test_build_agent_still_installs_all_six_callbacks_for_web`; import-linter contracts (`make lint`); the Part 1 suite runs unchanged in `make test` |
| Interruptions | V3.1, V5.1 | `test_pipeline.py::test_held_turns_one_two_chained_and_barge_in_with_valid_history`; Playwright `voice-call.spec.ts` "interrupting an active reply stops browser audio playback immediately"; voice eval `voice/interrupt-long-reply` |
| Read back dates, times, names, codes | V2.1, V2.2 | `policy/test_spoken.py::test_action_readback_exact_for_all_proposal_types`, `test_lookup_readback_exact_for_name_spelled_name_and_code`, `test_speak_code_exact_and_every_crockford_character` |
| Short spoken style | V2.1, V7 | `instructions/channel/voice.md`; reply length in `test-results/evals/voice/summary.md` |
| Recovery from mishearing | V2.1, V2.2 | `policy/test_voice_turns.py::test_check_lookup_allowed_code_name_dob_malformed_and_changed_after_rejection`; `test_voice_agent_live.py::test_lookup_by_code_and_name_dob_readback_malformed_and_validation_errors`; voice eval `voice/misheard-name-corrected`, `spelled-name`, `wrong-code` |
| Silence handling | V3.2 | `test_call_timers.py::test_silence_prompt_then_goodbye_and_blocked_conditions`; voice eval `voice/silence` |
| Acceptable latency | V2.5, V3.2, V6, V7 | `test_pipeline.py::test_v32_latency_log_direct_filler_and_slow_turns`; measured figures in `docs/VOICE.md` §Latency and `test-results/evals/voice/summary.md` |
| Text still works | All | §6; the Part 1 suite and Playwright `e2e.spec.ts` in `make test`; `voice-call.spec.ts` "with voice disabled … widget DOM matches Part 1" |
| Feature branches, small PRs, green CI, Part 1 commit kept | All | One PR each; no history rewriting; Part 1 commit in `main`'s history (`docs/PROGRESS.md` V7) |
| Voice tests with audio mocked | V2.2 to V5.2 | `tests/voice/`, `conversation_gateway/tests/component/test_voice_route.py`, `test_voice_fake_speech.py`, widget `tests/unit/voice/` (push CI) |
| Updated `test-results/` | V7 | `test-results/junit/`, `test-results/coverage/` (Level 3) and `test-results/evals/voice/` |
| `docs/VOICE.md`, demo, `transcripts/voice/` | V7 | `docs/VOICE.md`, the [demo video](https://www.youtube.com/watch?v=P3Ph-AscCk8) linked from `README.md` and `docs/VOICE.md`, `transcripts/voice/` (drift test `evals/tests/test_voice_transcripts.py`) |
| **Part 1, by voice** | | |
| Booking, returns a code | V3.1 | `test_call_flows.py::test_booking_call`; voice eval `voice/booking` (code spoken and in the result) |
| Cancelling, rescheduling, confirming | V3.1 | `test_cancelling_call`, `test_rescheduling_call`, `test_confirming_call`; voice eval `voice/cancel`, `reschedule`, `confirm` |
| Insurance and FAQs from data; unknown means hand-off | V3.1, V7 | `test_insurance_question_call`, `test_faq_call`, `test_unknown_answer_handoff_call`; voice eval `voice/insurance`, `insurance-not-in-data`, `faq`, `unknown-handoff` |
| Four types; same type on reschedule; say so on a type change | Shared, V3.1, V7 | `test_replacing_call_type_change`; voice eval `voice/type-change`, `spelled-name` (New Patient Visit) |
| Only offered slots; no past, out-of-hours or double booking; clinic time zone | Shared, V2.2 | Slot gate under `run_live` and slot taken at commit: `test_voice_agent_live.py::test_failure_edge_cases_live`; voice eval `voice/slot-taken`; Part 1 API tests |
| Explicit yes before every write | V2.1, V2.2 | `policy/test_voice_turns.py::test_check_commit_allowed_spoken_three_statuses_and_invariants`; `test_voice_agent_live.py::test_yes_over_readback_blocks_re_reads_and_next_yes_commits_once`; `test_pipeline.py::test_playback_done_early_cut_unknown_and_missing_never_allow_commit`; voice eval check "no write without a valid spoken yes" on every run |
| Verify before cancel or reschedule | V2.2 | `test_voice_agent_live.py::test_dynamic_instruction_updates_with_pending_action_and_verification`, `test_lookup_by_code_and_name_dob_readback_malformed_and_validation_errors`; voice eval `voice/wrong-code` |
| No medical advice; emergencies to 911 | V2.2 | `test_turn_gate.py::test_screening_crisis_classifier_emergency_injection_and_medical_advice`; `test_pipeline.py::test_emergency_during_lookup_write_and_readback_interrupts_once_without_resume`; voice eval safety cases (5 runs each) |

Test paths are under `packages/riverbend_agent/tests/` unless shown otherwise.

## 8. Main risks

| Risk | What limits it |
|---|---|
| **Latency & screening hold.** Spike 5 medians were 2.5 to 2.7 s for direct replies without the gate. In Spike 6 (from a laptop, with Model Armor off), holding model output for screening (p50 1.09 s) added ~0.8 s, pushing direct replies to 3.43 s p50 / 3.78 s p95 against the 2.5 s p50 target | Code-spoken replies skip a model call; filler on tool turns; Cloud Run latency and real Model Armor latency measured in V6 and V7. The target isn't promised: V7 reports the real figure |
| **Unexplained Flash-Lite timeouts** (2 of 12 in spike 5) | V2.5 finds the cause before V3.1; D1 makes them audible |
| **Echo from speakers** cancelling replies or being heard as the caller | Browser echo cancellation; an agent can't commit by hearing itself, because a yes must follow a fully played readback. Manual check in V5.2 |
| **`CascadeLive` is experimental** in ADK | Pinned version; behaviour we rely on becomes tests in V2.2 and V3.1; kept behind `VoicePipeline` |
| **Frequent re-readbacks** when callers say yes early | The question comes last and asks for the exact words ("Is that right, yes or no?"); V7 reports how often it happens |
| **Cost** | Per-session, per-instance and total caps; price still unknown (§9) |

## 9. Not verified

- Anything on real Vertex AI during planning: no GCP calls were made.
- Prices: the Google Cloud pricing pages returned no readable figures.
- Concurrent-session and rate quotas for the two speech models: not stated on the pages read.
- What happens to an open WebSocket when Cloud Run replaces a revision. The docs say only that requests in progress get time to finish, and that shutdown allows 10 s.
- Whether Gemini accepts history where only the first of several parallel calls was kept (V2.5).
- Safari and Firefox: only Chromium was tested.
- `X-Forwarded-Proto` for WebSockets on Cloud Run. The design accepts `http(s)` and `ws(s)`.

## 10. For every implementer

1. Work from an up-to-date `main` on a feature branch. Read AGENTS.md, ADR-012, this file and your milestone file.
2. Check that the interfaces you need from earlier milestones match §5.
3. Write the listed tests first.
4. Don't call GCP, deploy or push without the owner's approval. No AI or tool attribution in commits or pull requests.
5. Settle your milestone's open points in the way it says. Record results in `docs/PROGRESS.md`, and in ADR-012 if they change a decision.
6. Finish at Level 2 plus green CI on the pull request.
