# How AI tools were used

The conversation threads are not committed here. They are available separately on request.

This page explains how the work was split between the AI tools, and where the results of each step can be found in the repository.

## Tools

| Tool | Role |
|---|---|
| Gemini Neon | Brainstorming, cross-checking the plan, implementing milestones |
| Claude Opus 5.5 (Claude Code) | Planning, reviewing each milestone, and building evaluations and documentation |
| Gemini Carbon | Final security review of the code |

## Workflow

1. **Product brainstorm (Gemini Neon).** Explored the product and which GCP services and AI models suit it.
2. **Planning (Opus 5.5, cross-checked by Gemini Neon).** Opus 5.5 wrote the plan. Gemini Neon checked it independently, and the plan went through several revisions. The result is [`docs/PLAN.md`](../docs/PLAN.md) and the standing build rules in [`AGENTS.md`](../AGENTS.md).
3. **11 milestones.** The plan was split into milestones, each sized to fit one session, with acceptance criteria and required tests ([`docs/MILESTONES.md`](../docs/MILESTONES.md)).
4. **Milestones 1–8 and 10: implement, then review.** Gemini Neon implemented each milestone. After every implementation, Opus 5.5 reviewed it against the plan, the brief and the acceptance criteria, and the findings were fixed before the milestone was marked done. This includes M8.5, the access-code gate added between M8 and M10.
5. **Milestones 9 (evaluations) and 11 (documentation): side by side.** Opus 5.5 and Gemini Neon worked on these together.
6. **Final security review (Gemini Carbon).** Each finding was checked against the code before it was fixed.

**One thread per milestone.** Each milestone, and each review, ran in its own thread instead of one long conversation. Long threads use more tokens on every turn, so separate threads kept cost down. The shared context lived in the repository instead: [`AGENTS.md`](../AGENTS.md), the plan, the milestone definitions and [`docs/PROGRESS.md`](../docs/PROGRESS.md), which every session read first and updated at the end.

## Where to see the results

| Step | Evidence in the repository |
|---|---|
| Plan and design decisions | [`docs/PLAN.md`](../docs/PLAN.md), [`docs/adr/`](../docs/adr/README.md) |
| Milestone scope and acceptance criteria | [`docs/MILESTONES.md`](../docs/MILESTONES.md) |
| Per-milestone outcomes, review findings, owner decisions, verification | [`docs/PROGRESS.md`](../docs/PROGRESS.md) |
| Bugs found by the live evals and how they were fixed | [`evals/FIXES.md`](../evals/FIXES.md), [`docs/EVALS.md`](../docs/EVALS.md) |
| Security review findings and fixes | [`docs/PROGRESS.md`](../docs/PROGRESS.md) (the 2026-11-29 pre-release review entry) |
| Commit history | Conventional Commits, one change per commit |
