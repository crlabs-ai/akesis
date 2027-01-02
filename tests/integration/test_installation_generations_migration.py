"""Upgrade/downgrade of migrations 0012-0013 on a scratch database (ADR-0013).

Uses a throwaway database created on the disposable server; never the shared test database.
"""

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from src.packages.database.models import Base

_ROOT = Path(__file__).resolve().parents[2]


def _admin_url() -> str:
    url = os.environ.get("AKESIS_DISPOSABLE_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("Explicit disposable PostgreSQL test database not configured")
    parsed = urlsplit(url)
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1") or parsed.path != "/akesis_test":
        pytest.fail("Refusing a database other than the explicitly designated local test database")
    return url


def _alembic(url: str, *args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]


@pytest.fixture
async def scratch() -> AsyncIterator[tuple[AsyncEngine, str]]:
    admin_url = _admin_url()
    name = f"akesis_mig_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = urlunsplit(urlsplit(admin_url)._replace(path=f"/{name}"))
    engine = create_async_engine(url)
    try:
        yield engine, url
    finally:
        await engine.dispose()
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


async def _scalar(engine: AsyncEngine, sql: str) -> object:
    async with engine.connect() as conn:
        return (await conn.execute(text(sql))).scalar_one()


@pytest.mark.asyncio
async def test_upgrade_preserves_legacy_rows_unassigned_and_downgrade_round_trips(
    scratch: tuple[AsyncEngine, str],
) -> None:
    engine, url = scratch
    _alembic(url, "upgrade", "0011_slack_mapping_attestation")
    seed = [
        "INSERT INTO users (user_id, github_user_id, github_login) VALUES ('u1', 1, 'a')",
        "INSERT INTO workspaces (workspace_id, kind, name, slug, created_by)"
        " VALUES ('w1', 'team', 'W', 'w', 'u1')",
        "INSERT INTO github_installations (installation_id, workspace_id, account_id,"
        " account_login, account_type, linked_by, linked_at)"
        " VALUES (100, 'w1', 9, 'acct', 'Organization', 'u1', '2020-01-01')",
        "INSERT INTO webhook_events (delivery_id, payload_sha256, event_type, status,"
        " attempt_count, received_at, updated_at)"
        " VALUES ('legacy-1', repeat('a', 64), 'workflow_run', 'received', 0, now(), now())",
    ]
    async with engine.begin() as conn:
        for statement in seed:
            await conn.execute(text(statement))

    _alembic(url, "upgrade", "head")
    async with engine.connect() as conn:
        generation = (
            await conn.execute(
                text(
                    "SELECT g.origin, g.unlinked_at, g.claimed_linked_at::text,"
                    " g.link_id = m.link_id"
                    " FROM installation_link_generations g JOIN github_installations m"
                    " ON m.installation_id = g.installation_id"
                )
            )
        ).one()
        legacy_event = (
            await conn.execute(
                text(
                    "SELECT first_seen_at, workspace_id, link_id FROM webhook_events"
                    " WHERE delivery_id = 'legacy-1'"
                )
            )
        ).one()
    assert generation[0] == "legacy_mapping" and generation[1] is None and generation[3] is True
    assert generation[2].startswith("2020-01-01")
    # No database-clock evidence is invented for legacy rows, and no ownership is adopted.
    assert tuple(legacy_event) == (None, None, None)

    _alembic(url, "downgrade", "0011_slack_mapping_attestation")
    async with engine.connect() as conn:
        tables = {
            r[0]
            for r in await conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
            )
        }
    assert "installation_link_generations" not in tables and "workflow_runs" not in tables
    assert await _scalar(engine, "SELECT count(*) FROM github_installations") == 1
    assert (
        await _scalar(engine, "SELECT count(*) FROM pg_proc WHERE proname LIKE 'akesis\\_%'") == 0
    )

    _alembic(url, "upgrade", "head")
    assert await _scalar(engine, "SELECT count(*) FROM installation_link_generations") == 1


# Drift that predates 0012 (indexes and uniques on approvals and pipelines), left alone here.
_KNOWN_DRIFT = {
    "approvals_proposal_id_key",
    "ix_approvals_proposal_id",
    "pipelines_incident_id_key",
    "ix_pipelines_incident_id",
    "ix_pipelines_run_id",
    "ix_pipelines_log_due",
}


def _model_diff(connection: Connection) -> list[object]:
    def include(obj: object, name: str | None, *_: object) -> bool:
        # CHECK constraints (and triggers, which are never compared) live only in the migrations.
        return not isinstance(obj, CheckConstraint) and name not in _KNOWN_DRIFT

    context = MigrationContext.configure(connection, opts={"include_object": include})
    return list(compare_metadata(context, Base.metadata))


@pytest.mark.asyncio
async def test_models_declare_what_the_migrations_create(
    scratch: tuple[AsyncEngine, str],
) -> None:
    engine, url = scratch
    _alembic(url, "upgrade", "head")
    async with engine.connect() as conn:
        assert await conn.run_sync(_model_diff) == []
