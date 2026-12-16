# Architecture Decision Records (MADR)

Architecture Decision Records (`ADR-001` onward) are recorded here using the MADR template.

| ADR | Title | Status | Milestone |
|---|---|---|---|
| [ADR-001](ADR-001-button-commit-text-only-history.md) | Text-Only Session Events After Direct Button Commits (No Synthetic `functionCall`) | Accepted (live verified) | M7 |
| [ADR-002](ADR-002-database-session-service-engine-factory.md) | `DatabaseSessionService(db_engine=...)` and Single-Module Cloud SQL Engine Isolation | Accepted (live Cloud SQL IAM verified in M10) | M7 |
| [ADR-003](ADR-003-cascade-live-callbacks.md) | `CascadeLive` Callback Behavior Under `run_live()` vs `run_async()` | Accepted (verified on ADK 2.15.1) | M7 |
| [ADR-004](ADR-004-agent-model-choice.md) | Agent Model Choice — `gemini-3.8-flash` Main, `gemini-3.5-flash-lite` Backup | Accepted (owner decision; Hydrogen re-test is future work) | M9 |
| [ADR-005](ADR-005-gemini-location.md) | Gemini Location — `global` by Default, `us` When US Processing Is Required | Accepted (owner decision; `cacheConfig` verified) | M9 |
| [ADR-006](ADR-006-eval-judge-and-grading.md) | Eval Grading — Deterministic Checks First, a Fast Calibrated Judge Last | Accepted (calibrated 100 % on 29 labels) | M9 |
| [ADR-007](ADR-007-baa-and-zero-data-retention.md) | BAA Coverage and Zero Data Retention — Checklist Status | Accepted (checklist; open items require executed BAA) | M9 |
| [ADR-008](ADR-008-eval-harness-design.md) | Live Eval Harness — Own Runner, Fresh World per Run, State-Aware Scripted Patient | Accepted (verified on full M9 suite) | M9 |
| [ADR-009](ADR-009-pending-action-pii-sealing.md) | Seal `PendingAction` Booking Patient Data with AES-256-GCM | Accepted | M5 |
| [ADR-010](ADR-010-scheduling-api-iam-only-ingress.md) | Protect `scheduling-api` with Cloud Run IAM Instead of Internal-Only Ingress | Accepted (live verified in M10) | M10 |
| [ADR-011](ADR-011-shared-chat-access-code.md) | Gate the Public Chat with a Shared Access Code | Accepted (implemented in M8.5; live verified in M10) | M8.5 |
| [ADR-012](ADR-012-voice-cascade-spikes.md) | Voice Design — Cascade Spikes and Decisions | Accepted (owner decisions 2026-12-10; spikes 4 and 5) | Voice |

Supporting evidence lives next to the records: [`evidence/`](evidence/) holds the recorded spike output and measurements behind ADR-012 ([ADR-012 evidence](evidence/ADR-012-spikes.md)), and [`spikes/`](spikes/) holds the spike scripts.
