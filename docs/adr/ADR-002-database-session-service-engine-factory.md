# ADR-002: `DatabaseSessionService(db_engine=...)` and Single-Module Cloud SQL Engine Isolation

* **Status:** Accepted — Local Postgres 17 verified; live Cloud SQL IAM handshake deferred to M10 (approved by project owner, 2026-11-27)
* **Date:** 2026-11-27
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/PLAN.md` §3.4 & §13, `docs/MILESTONES.md` M7 & M10

## Context and Problem Statement

`conversation-gateway` stores ADK conversation sessions in PostgreSQL 17 (`agent_sessions` database on Cloud SQL) via `DatabaseSessionService`. In GCP, Cloud SQL requires IAM authentication with short-lived rotating tokens (1-hour lifetime), so static connection URLs fail after token expiry. `docs/PLAN.md` §3.4 specifies passing a Cloud SQL Python Connector-backed SQLAlchemy `AsyncEngine` (`asyncpg` + `enable_iam_auth=True`) via `DatabaseSessionService(db_engine=...)`, with Cloud SQL Auth Proxy v2 (`--auto-iam-authn` sidecar) as the fallback if `asyncpg` + IAM misbehaves.

## Spike Verification (2026-11-27)

1. **ADK 2.15.1 `DatabaseSessionService` source inspection:**
   * Confirmed `DatabaseSessionService.__init__(self, db_url: str | None = None, db_engine: AsyncEngine | None = None, **kwargs: Any)` natively accepts an externally constructed SQLAlchemy `AsyncEngine`.
   * When `db_engine` is supplied, ADK sets `self._owns_db_engine = False` so `DatabaseSessionService.close()` does not dispose the engine prematurely; the gateway owns disposing both the `AsyncEngine` and the Cloud SQL `Connector`.
   * Confirmed `DatabaseSessionService.prepare_tables()` creates the V1 schema (`adk_internal_metadata`, `sessions`, `events`, `app_states`, `user_states`) idempotently on startup, separate from the gateway's Alembic-managed `session_locks` and `chat_sessions` tables in the same `agent_sessions` database.
2. **`cloud-sql-python-connector` (`1.24.1`) API & local PostgreSQL 17 verification:**
   * Confirmed `create_async_connector(ip_type=IPTypes.PRIVATE, enable_iam_auth=True, refresh_strategy=RefreshStrategy.LAZY)` + `create_async_engine("postgresql+asyncpg://", async_creator=_getconn)` matches the verified pattern in `scheduling_api`.
   * Verified `DatabaseSessionService(db_engine=...)` + `async_creator` connection factory against real PostgreSQL 17 (Testcontainers) in M7 integration tests (`prepare_tables`, `create_session`, `append_event`, `get_session`, `delete_session`, and concurrent `session_locks` row leases).
3. **Live Cloud SQL IAM handshake (deferred to M10):**
   * At M7 time, `sqladmin.googleapis.com` is not yet enabled and no Cloud SQL instance exists in the single GCP project (Cloud SQL is provisioned by Terraform in M10).
   * With owner approval, the live Cloud SQL IAM handshake test is explicitly deferred to M10 post-apply verification rather than provisioning a throwaway billable Cloud SQL instance early.

## Decision Outcome

* Pass the gateway's SQLAlchemy `AsyncEngine` to `DatabaseSessionService(db_engine=db_handle.engine)` and dispose both `engine` and `connector` on FastAPI lifespan shutdown.
* Isolate all database engine creation (local `SESSION_DATABASE_URL` vs Cloud SQL Python Connector `enable_iam_auth=True`, `ip_type=IPTypes.PRIVATE`, `refresh_strategy=RefreshStrategy.LAZY`) inside a single module: `services/conversation_gateway/src/conversation_gateway/persistence/engine.py`.
* **M10 Gate:** Tracked as a binding M10 acceptance criterion and post-apply smoke test in `docs/MILESTONES.md` (M10): after `terraform apply` provisions the Cloud SQL PostgreSQL 17 instance, verify both `scheduling-api` and `conversation-gateway` (including `DatabaseSessionService(db_engine=...)` session create/append/read-back) connect over private-IP IAM auth (`asyncpg` + `enable_iam_auth=True`). If the connector path fails, switch both services to a Cloud SQL Auth Proxy v2 `--auto-iam-authn` sidecar over `127.0.0.1:5432` (changing only each service's `persistence/engine.py` plus Cloud Run/Terraform config), and update this ADR with the outcome.

## Consequences

* Zero blast radius if fallback to Cloud SQL Auth Proxy v2 sidecar is needed in M10.
* Gateway and `DatabaseSessionService` share one cleanly managed `AsyncEngine` pool with zero idle-in-transaction locks during LLM streams.

