# ADR-005: Gemini Location — `global` by Default, `us` When US Data Residency Is Required

* **Status:** Accepted (owner decision 2026-11-29)
* **Date:** 2026-11-29
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `AGENTS.md` §7 invariant 8, `docs/PLAN.md` §3.3 and §7, [ADR-004](ADR-004-agent-model-choice.md), [ADR-007](ADR-007-baa-and-zero-data-retention.md)

## Context and Problem Statement

Hydrogen, Flash and Flash-Lite are listed on `global` and the `us` / `eu` multi-regions, not on `us-central1`. The original plan used `us` for US data residency. Live testing showed `us` capacity was not enough for Hydrogen. Which Gemini endpoint should the agent, the safety classifier and the eval judge use?

## Decision Drivers

* Reliability of the agent's answers (see ADR-004).
* Data residency: synthetic data only until a BAA is in place, but the design must have a clear path to US residency.
* Zero data retention must still hold (`cacheConfig` is project-level).

## Considered Options

* **A. `us` multi-region** (`aiplatform.us.rep.googleapis.com`): US residency; Hydrogen returned `429` on 10/10 probes and most live turns degraded.
* **B. `global`** (`aiplatform.googleapis.com`) *(chosen)*: Hydrogen 4/4 HTTP 200 in the first reviewer probes on 2026-11-29 (0.9–2.7 s; later 0/4 standard), and Flash/Flash-Lite served every live turn.

## Decision Outcome

Chosen **Option B**: `GOOGLE_CLOUD_LOCATION=global` is the standing default (code, `.env.example`, Terraform `genai_location`, `docker-compose.yml`). `GCP_REGION` (Cloud Run, Cloud SQL, Model Armor, Part 2 Live models) stays a US region (`us-central1`). If a hospital client requires US data residency, set `GOOGLE_CLOUD_LOCATION=us` with a model that has enough `us` capacity, and re-run `make evals`.

Verified 2026-11-29: project-level `cacheConfig` returns `retentionType: EPHEMERAL` and applies across all regions, including `global` (`configure_cache_config.sh --check`). The M9 probe reached `gemini-4-carbon`, `gemini-3.8-flash` and `gemini-3.5-flash-lite` on `global` (4/4 each).

## Consequences

* **Good:** the agent answers reliably; zero data retention is unchanged.
* **Bad:** `global` does not guarantee US processing. Recorded for `docs/ASSUMPTIONS.md` (M11): acceptable while data is synthetic; switch to `us` before real patient data if residency is required.
