# Architecture Decision Records (MADR)

Architecture Decision Records (`ADR-001` onward) are recorded here using the MADR template.

| ADR | Title | Status | Milestone |
|---|---|---|---|
| [ADR-001](ADR-001-button-commit-text-only-history.md) | Text-Only Session Events After Direct Button Commits (No Synthetic `functionCall`) | Accepted (live verified) | M7 |
| [ADR-002](ADR-002-database-session-service-engine-factory.md) | `DatabaseSessionService(db_engine=...)` and Single-Module Cloud SQL Engine Isolation | Accepted (local verified; live Cloud SQL IAM deferred to M10) | M7 |
| [ADR-003](ADR-003-cascade-live-callbacks.md) | `CascadeLive` Callback Behavior Under `run_live()` vs `run_async()` | Accepted (verified on ADK 2.15.1) | M7 |
| [ADR-009](ADR-009-pending-action-pii-sealing.md) | Seal `PendingAction` Booking Patient Data with AES-256-GCM | Accepted | M5 |

Additional Phase 0 live GCP verification ADRs (`ADR-004`–`ADR-008`: Hydrogen vs 3.8-flash bake-off, Gen AI evals service location, BAA/ZDR checklist) are recorded in Milestone M9.
