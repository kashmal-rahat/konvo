# Riverbend Scheduling Assistant — Build Progress

Update this file at the end of every milestone session before committing.

## Milestone Status

| ID | Milestone | Status | Commit | Date |
|---|---|---|---|---|
| M1 | Repo skeleton, seed data, shared contracts & CI | Pending | — | — |
| M2 | Scheduling domain core & property tests | Pending | — | — |
| M3 | Scheduling persistence & concurrent integration tests | Pending | — | — |
| M4 | Scheduling HTTP API, OpenAPI & contract fuzzing | Pending | — | — |
| M5 | Agent core: API client, typed state, instructions & tools | Pending | — | — |
| M6 | Agent guardrails, screening, resilience & `ScriptedLlm` tests | Pending | — | — |
| M7 | Conversation gateway: sessions, lease lock, SSE & button commits | Pending | — | — |
| M8 | Embeddable Lit chat widget, WCAG 2.2 AA & Playwright E2E | Pending | — | — |
| M9 | Phase 0 live verifications, eval suite & CI WIF eval gate | Pending | — | — |
| M10 | Single-project GCP infrastructure (Terraform), security & OTel/SLOs | Pending | — | — |
| M11 | Single-project deploy pipeline, k6 load tests, transcripts & release docs | Pending | — | — |

## Decisions Made During Build

* **2026-11-26 (Pre-build):** Single environment and single GCP project across all infrastructure, config, CI/CD, live evals, and deployment (supersedes multi-environment / separate eval-project references in `docs/PLAN.md`). Keep all project-specific values in config/variables.
* *(Add dated entries here as build decisions or ADRs are finalized.)*

## Known Issues & Open Blockers

* None yet. *(Record any Phase 0 findings, flaky tests, upstream ADK/GCP quirks, or deferred items here.)*

## Next Step

* Start **M1 (Repo skeleton, seed data, shared contracts & CI)** in a fresh session following `AGENTS.md` and `docs/MILESTONES.md`.

