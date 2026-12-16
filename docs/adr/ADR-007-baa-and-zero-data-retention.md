# ADR-007: BAA Coverage and Zero Data Retention — Checklist Status

* **Status:** Accepted (checklist; open items need the hospital's executed BAA)
* **Date:** 2026-11-29
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/PLAN.md` §7 and §13 items 1–2, `AGENTS.md` §4, [ADR-004](ADR-004-agent-model-choice.md), [ADR-005](ADR-005-gemini-location.md)

## Context and Problem Statement

The system is HIPAA-ready but runs on synthetic data only until the hospital and Google have an executed Business Associate Agreement. Before real patient data, every service that touches it must be BAA-covered, and Gemini must keep no prompts or responses at rest. This ADR records what has been verified and what is still open.

## Decision

Treat the items below as the release gate for real patient data. Until every open item is closed, the system stays on synthetic data (current state).

| # | Item | Status | Evidence / owner |
|---|---|---|---|
| 1 | Cloud Run, Cloud SQL, Model Armor, Generative AI on Agent Platform are on Google's HIPAA supported-services list | **Verified** (product level, list dated 2026-11-11) | `docs/history/PLAN.md` §7 |
| 2 | The specific models used (`gemini-3.8-flash`, `gemini-3.5-flash-lite`, judge `gemini-3.5-flash-lite` for evals only) are GA | **Verified** | ADR-004; Gemini 4 Neon excluded as not GA |
| 3 | Per-model coverage under the hospital's executed BAA (incl. Hydrogen, GA 2026-11-12) | **Open** | Hospital compliance + Google account team |
| 4 | Project-level `cacheConfig` `retentionType: EPHEMERAL` (no durable implicit caching) | **Verified** 2026-11-29 on the live project; applies to all regions incl. `global` | `configure_cache_config.sh --check`; drift check in `nightly.yml` |
| 4a | No in-memory caching either (`disableCache: true`), which Google's zero-data-retention guidance also lists | **Decided: not required for now** (owner decision 2026-11-29, `disableCache: false`). `EPHEMERAL` keeps in-memory caching on, with entries deleted within 24 hours. Revisit with the hospital's privacy officer before real patient data | Google Cloud, Vertex AI data governance (checked 2026-11-29) |
| 5 | No explicit context caching, no grounding with Google Search, no Live API session resumption in text-chat | **Verified** by design (none used in code) | `riverbend_agent` (no such calls) |
| 6 | Abuse-monitoring prompt logging exemption under the hospital's agreement | **Open** | Google docs say Cloud Master Agreement customers are exempt by default; confirm for this contract |
| 7 | OTel message content capture off (`ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`) | **Verified** | `AGENTS.md` §7 invariant 9; gateway startup enforces it |
| 8 | US ML processing for Gemini (`us` multi-region) | **Not required while synthetic**; switch to `us` if the hospital requires it | ADR-005 |
| 9 | Clinical sign-off on the 911/988 and medical-advice wording | **Open** (M11 release gate) | Clinical lead |
| 10 | Evals use synthetic data only (no real patient text sent to the judge or patient models) | **Verified** by design | `evals/cases/*.yaml` use invented names and dates |

## Note on terms (2026-11-29, M11)

Google's data-governance page says zero data retention takes specific actions in several areas, not one setting. `retentionType: EPHEMERAL` turns off durable (at-rest) caching but keeps in-memory caching, deleted within 24 hours; `disableCache: true` turns off both. So this project currently has **no prompt caching at rest**, which is not the same as full zero data retention. Item 4a records the owner's decision to keep in-memory caching for now.

## Consequences

* **Good:** the remaining work before real data is explicit and owned.
* **Bad:** items 3, 6 and 9 cannot be closed by engineering alone; 4a is to revisit before real patient data.
