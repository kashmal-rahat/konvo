# Part 2: voice

Extend the **same repository** so a patient can do everything from Part 1 **by speaking**.

- Any approach: browser microphone, a realtime voice API, an STT + LLM + TTS pipeline, or telephony.
- **Reuse the Part 1 agent logic and API.** Text and voice share one core; do not fork the codebase.
- Voice behaviour we look for: handling interruptions; confirming dates, times, names and codes by reading them back; short spoken-style responses; recovery from mishearing; silence handling; acceptable latency.
- The text interface from Part 1 must still work.

## Engineering workflow (required)

- Your Part 1 submission commit stays in your default branch's history, untouched.
- All Part 2 work lands through **feature branches and pull requests** into the default branch, each with a clear description. Small, reviewable pull requests; meaningful commit messages.
- CI stays green on the default branch.

## Deliverables added in Part 2

- Tests for the voice layer: at minimum the pipeline with audio mocked, and the shared-core tests still passing.
- Updated `test-results/`.
- `docs/VOICE.md`: architecture, provider choices, latency notes, known limitations.
- A recorded demo of 3 to 5 minutes, linked from the README, showing a booking, a reschedule and an insurance question by voice.
- Voice call transcripts in `transcripts/voice/`.
