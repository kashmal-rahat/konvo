"""Unit tests for scheduling_api private-VPC IAM grant & audit-table REVOKE bootstrap."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from scheduling_api.adapters.persistence import bootstrap_grants as bg
from scheduling_api.adapters.persistence.engine import DatabaseConfig, DatabaseEngineHandle


@pytest.mark.unit
def test_build_grant_statements_revokes_audit_mutations_and_rejects_bad_idents() -> None:
    role = "scheduling-api@example-proj.iam"
    stmts = bg.build_grant_statements(db_name="scheduling", app_iam_user=role)
    assert any(
        f'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE appointment_events FROM "{role}"' in s
        for s in stmts
    )
    assert any(f'GRANT SELECT, INSERT ON TABLE appointment_events TO "{role}"' in s for s in stmts)
    # M7: seeded catalog tables are SELECT-only for runtime role
    assert any(
        f'GRANT SELECT ON TABLE appointment_types, resources TO "{role}"' in s for s in stmts
    )
    assert not any(
        "INSERT, UPDATE, DELETE" in s and ("appointment_types" in s or "resources" in s)
        for s in stmts
    )

    with pytest.raises(ValueError, match="database identifier"):
        bg.build_grant_statements(db_name="bad;drop", app_iam_user="sa@proj.iam")
    with pytest.raises(ValueError, match="IAM role"):
        bg.build_grant_statements(db_name="scheduling", app_iam_user='sa"; DROP TABLE x; --')


@pytest.mark.unit
async def test_apply_scheduling_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []
    disposed = {"flag": False}

    class _FakeConn:
        async def execute(self, stmt: object) -> None:
            executed.append(str(stmt))

    class _FakeEngine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

        async def dispose(self) -> None:
            disposed["flag"] = True

    async def _fake_create_db(cfg: DatabaseConfig) -> DatabaseEngineHandle:
        _ = cfg
        return DatabaseEngineHandle(engine=_FakeEngine())  # type: ignore[arg-type]

    monkeypatch.setattr(bg, "create_database_engine", _fake_create_db)
    await bg.apply_scheduling_grants(
        db_config=DatabaseConfig(database_url="postgresql+asyncpg://u:p@localhost/scheduling"),
        db_name="scheduling",
        app_iam_user="scheduling-api@example-proj.iam",
    )
    assert len(executed) == 7
    assert disposed["flag"] is True


@pytest.mark.unit
def test_scheduling_bootstrap_main_and_alembic_path(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []

    class _FakeConn:
        async def execute(self, stmt: object) -> None:
            executed.append(str(stmt))

    class _FakeEngine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[_FakeConn]:
            yield _FakeConn()

        async def dispose(self) -> None:
            return None

    async def _fake_create_db(cfg: DatabaseConfig) -> DatabaseEngineHandle:
        _ = cfg
        return DatabaseEngineHandle(engine=_FakeEngine())  # type: ignore[arg-type]

    monkeypatch.setattr(bg, "create_database_engine", _fake_create_db)
    subproc_calls: list[list[str]] = []
    monkeypatch.setattr(
        "scheduling_api.adapters.persistence.bootstrap_grants.subprocess.run",
        lambda cmd, check: subproc_calls.append(cmd),
    )
    monkeypatch.delenv("APP_DB_IAM_USER", raising=False)
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN_JOB", raising=False)
    bg.main()
    assert len(subproc_calls) == 1
    assert "alembic" in subproc_calls[0]

    # M8: Outside APP_ENV=local (or on Cloud Run), missing APP_DB_IAM_USER exits non-zero.
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(SystemExit) as exc_prod:
        bg.main()
    assert exc_prod.value.code == 1

    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("CLOUD_RUN_JOB", "scheduling-api-migrate")
    with pytest.raises(SystemExit) as exc_job:
        bg.main()
    assert exc_job.value.code == 1
    monkeypatch.delenv("CLOUD_RUN_JOB", raising=False)

    monkeypatch.setenv("APP_DB_IAM_USER", "scheduling-api@example-proj.iam")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/scheduling")
    bg.main()
    assert len(executed) == 7

    monkeypatch.setattr(Path, "is_file", lambda self: False)
    assert bg._alembic_ini_path() == Path("/app/services/scheduling_api/alembic.ini")
