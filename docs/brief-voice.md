# Requirements: voice

Patients can do everything the text chat supports **by speaking**, in the **same repository**.

- Any approach: browser microphone, a realtime voice API, an STT + LLM + TTS pipeline, or telephony.
- **Reuse the text chat's agent logic and API.** Text and voice share one core; the codebase is not forked.
- Required voice behaviour: handling interruptions; confirming dates, times, names and codes by reading them back; short spoken-style responses; recovery from mishearing; silence handling; acceptable latency.
- The text chat must keep working.

## Engineering practice

- All voice work lands through **feature branches and pull requests** into the default branch, each with a clear description. Small, reviewable pull requests; meaningful commit messages.
- CI stays green on the default branch.

## Definition of done (voice)

- Tests for the voice layer: at minimum the pipeline with audio mocked, and the shared-core tests still passing.
- Updated `test-results/`.
- `docs/VOICE.md`: architecture, provider choices, latency notes, known limitations.
- A recorded demo of 3 to 5 minutes, linked from the README, showing a booking, a reschedule and an insurance question by voice.
- Voice call transcripts in `transcripts/voice/`.
