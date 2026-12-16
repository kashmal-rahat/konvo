# ADR-002: `DatabaseSessionService(db_engine=...)` and Single-Module Cloud SQL Engine Isolation

* **Status:** Accepted — Live verified on Cloud SQL PostgreSQL 17 with IAM auth in M10 (2026-11-28)
* **Date:** 2026-11-27 (updated 2026-11-28 after M10 live verification)
* **Deciders:** Project Owner, Engineering
* **Related Docs:** `docs/history/PLAN.md` §3.4 & §13, `docs/history/MILESTONES.md` M7 & M10

## Context and Problem Statement

`conversation-gateway` stores ADK conversation sessions in PostgreSQL 17 (`agent_sessions` database on Cloud SQL) via `DatabaseSessionService`. In GCP, Cloud SQL requires IAM authentication with short-lived rotating tokens (1-hour lifetime), so static connection URLs fail after token expiry. `docs/history/PLAN.md` §3.4 specifies passing a Cloud SQL Python Connector-backed SQLAlchemy `AsyncEngine` (`asyncpg` + `enable_iam_auth=True`) via `DatabaseSessionService(db_engine=...)`, with Cloud SQL Auth Proxy v2 (`--auto-iam-authn` sidecar) as the fallback if `asyncpg` + IAM misbehaves.

## Spike Verification (2026-11-27)

1. **ADK 2.15.1 `DatabaseSessionService` source inspection:**
   * Confirmed `DatabaseSessionService.__init__(self, db_url: str | None = None, db_engine: AsyncEngine | None = None, **kwargs: Any)` natively accepts an externally constructed SQLAlchemy `AsyncEngine`.
   * When `db_engine` is supplied, ADK sets `self._owns_db_engine = False` so `DatabaseSessionService.close()` does not dispose the engine prematurely; the gateway owns disposing both the `AsyncEngine` and the Cloud SQL `Connector`.
   * Confirmed `DatabaseSessionService.prepare_tables()` creates the V1 schema (`adk_internal_metadata`, `sessions`, `events`, `app_states`, `user_states`) idempotently on startup, separate from the gateway's Alembic-managed `session_locks` and `chat_sessions` tables in the same `agent_sessions` database.
2. **`cloud-sql-python-connector` (`1.24.1`) API & local PostgreSQL 17 verification:**
   * Confirmed `create_async_connector(ip_type=IPTypes.PRIVATE, enable_iam_auth=True, refresh_strategy=RefreshStrategy.LAZY)` + `create_async_engine("postgresql+asyncpg://", async_creator=_getconn)` matches the verified pattern in `scheduling_api`.
   * Verified `DatabaseSessionService(db_engine=...)` + `async_creator` connection factory against real PostgreSQL 17 (Testcontainers) in M7 integration tests (`prepare_tables`, `create_session`, `append_event`, `get_session`, `delete_session`, and concurrent `session_locks` row leases).
3. **Live Cloud SQL IAM handshake (verified in M10, 2026-11-28):**
   * Provisioned private-IP Cloud SQL PostgreSQL 17 (`edition = "ENTERPRISE"`, `cloudsql.iam_authentication = "on"`, `ssl_mode = "ENCRYPTED_ONLY"`) via Terraform in the single GCP project.
   * Verified `cloud-sql-python-connector` (`1.24.1`) + `asyncpg` + `enable_iam_auth=True` + `IPTypes.PRIVATE` + `RefreshStrategy.LAZY` over Cloud Run Direct VPC egress (`PRIVATE_RANGES_ONLY`) across all four workloads: `scheduling-api-migrate`, `conversation-gateway-migrate`, `scheduling-api` (`/health/ready` + `/v1/appointment-types` + `/v1/clinic-info`), `conversation-gateway` (`/health/ready` + live ADK `DatabaseSessionService(db_engine=...)` session create/append/read-back over `/v1/chat/sessions` and `/history`), and `riverbend-session-purge`.
   * **Outcome:** Cloud SQL Python Connector (`asyncpg` + IAM) succeeded with zero issues; fallback to Cloud SQL Auth Proxy v2 sidecar was not needed. Single-module engine isolation remains in place in both services.

## Decision Outcome

* Pass the gateway's SQLAlchemy `AsyncEngine` to `DatabaseSessionService(db_engine=db_handle.engine)` and dispose both `engine` and `connector` on FastAPI lifespan shutdown.
* Isolate all database engine creation (local `SESSION_DATABASE_URL` vs Cloud SQL Python Connector `enable_iam_auth=True`, `ip_type=IPTypes.PRIVATE`, `refresh_strategy=RefreshStrategy.LAZY`) inside a single module: `services/conversation_gateway/src/conversation_gateway/persistence/engine.py`.
* **M10 Gate (Satisfied 2026-11-28):** Verified live on Cloud SQL PostgreSQL 17 with IAM auth across both services, migration jobs, and session purge. The Cloud SQL Auth Proxy v2 `--auto-iam-authn` sidecar remains documented as a clean single-module fallback if ever needed in the future.
* **Privilege exception on `agent_sessions`:** `conversation-gateway`'s IAM database user is granted `CREATE ON SCHEMA public` on the `agent_sessions` database so ADK's `DatabaseSessionService.prepare_tables()` can create and own its internal session tables (`adk_internal_metadata`, `sessions`, `events`, `app_states`, `user_states`). This is a deliberate, scoped exception to the rule that runtime database users own no tables, limited strictly to `agent_sessions` — `scheduling-api`'s runtime user holds no `CREATE` privilege and owns no tables in `scheduling`.

## Consequences

* Low blast radius if a future switch to Cloud SQL Auth Proxy v2 sidecar is ever desired (confined to each service's `persistence/engine.py` and Cloud Run Terraform config).
* Gateway and `DatabaseSessionService` share one cleanly managed `AsyncEngine` pool with zero idle-in-transaction locks during LLM streams.

