"""Shared helpers for PostgreSQL integration tests of the Phase 3B schema (ADR-0013).

Failures are classified exactly: every database guard raises a specific SQLSTATE and names the
constraint or trigger that fired, and tests assert both. Any other database error (a deadlock, a
lock timeout, an unrelated constraint) is therefore a test failure, never a pass.
"""

import os
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.support.tenancy import Tenant, reset_identity, seed_team, seed_user

INTEGRITY = "23000"  # a trigger guard (RAISE ... ERRCODE integrity_constraint_violation)
FOREIGN_KEY = "23503"
CHECK = "23514"
UNIQUE = "23505"

# Fail fast instead of hanging: a lock wait or deadlock surfaces as an unexpected SQLSTATE.
_SERVER_SETTINGS = {"lock_timeout": "15000", "statement_timeout": "60000"}

OLD_INSERT = (
    "INSERT INTO github_installations (installation_id, workspace_id, account_id, account_login,"
    " account_type, linked_by, linked_at) VALUES (:i, :w, 9, 'acct', 'Organization', :u, :t)"
)
OLD_DELETE = (
    "DELETE FROM github_installations WHERE installation_id = :i AND workspace_id = :w"
    " RETURNING installation_id"
)


@dataclass(frozen=True)
class PgError:
    sqlstate: str | None
    constraint: str | None
    message: str


def pg_error(exc: DBAPIError) -> PgError:
    """The SQLSTATE, constraint/trigger name and message of the underlying asyncpg error."""
    source: Any = exc.orig.__cause__ if exc.orig is not None and exc.orig.__cause__ else exc.orig
    return PgError(
        getattr(source, "sqlstate", None),
        getattr(source, "constraint_name", None),
        str(getattr(source, "message", source)),
    )


async def expect_pg(
    db: AsyncSession,
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    sqlstate: str,
    constraint: str | Sequence[str],
    contains: str | None = None,
) -> PgError:
    """Run `sql` (and commit, so deferred checks fire) and require this exact database failure."""
    with pytest.raises(DBAPIError) as info:
        await db.execute(text(sql), params or {})
        await db.commit()
    await db.rollback()
    error = pg_error(info.value)
    allowed = (constraint,) if isinstance(constraint, str) else tuple(constraint)
    assert (error.sqlstate, error.constraint) in {(sqlstate, name) for name in allowed}, error
    if contains is not None:
        assert contains in error.message, error
    return error


# Reserved payload hash that marks the webhook deliveries these tests create.
PAYLOAD_MARK = "p3b0" * 16


async def _purge(factory: async_sessionmaker[AsyncSession]) -> None:
    """Remove what a test created. reset_identity clears identity and tenancy tables only; the
    deliveries and pipelines these tests add are removed here, and nothing else is touched:
    pipelines in the reserved `p3b-` namespace and deliveries carrying PAYLOAD_MARK. Both are
    deleted under replica role, because the schema refuses to delete pipelines."""
    async with factory() as db:
        await reset_identity(db)
    async with factory() as db:
        await db.execute(text("SET LOCAL session_replication_role = replica"))
        await db.execute(text("DELETE FROM pipelines WHERE pipeline_id LIKE 'p3b-%'"))
        await db.execute(
            text("DELETE FROM webhook_events WHERE payload_sha256 = :mark"), {"mark": PAYLOAD_MARK}
        )
        await db.commit()


@asynccontextmanager
async def open_database() -> AsyncGenerator[async_sessionmaker[AsyncSession]]:
    url = os.environ.get("AKESIS_DISPOSABLE_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("Explicit disposable PostgreSQL test database not configured")
    parsed = urlsplit(url)
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1") or parsed.path != "/akesis_test":
        pytest.fail("Refusing a database other than the explicitly designated local test database")
    engine = create_async_engine(url, connect_args={"server_settings": _SERVER_SETTINGS})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await _purge(factory)
        yield factory
    finally:
        try:
            await _purge(factory)
        finally:
            await engine.dispose()


async def two_workspaces(factory: async_sessionmaker[AsyncSession]) -> tuple[Tenant, str, str]:
    async with factory() as db:
        owner = await seed_user(db, 7001)
        first = await seed_team(db, owner, "A")
        second = await seed_team(db, owner, "B")
    return owner, first, second


async def link_old_style(
    db: AsyncSession, installation_id: int, workspace_id: str, user_id: str
) -> str:
    """Link exactly as the pre-generation application did, and return the assigned link_id."""
    await db.execute(
        text(OLD_INSERT),
        {"i": installation_id, "w": workspace_id, "u": user_id, "t": datetime.now(UTC)},
    )
    await db.commit()
    return await link_id_of(db, installation_id)


async def link_id_of(db: AsyncSession, installation_id: int) -> str:
    result = await db.execute(
        text("SELECT link_id FROM github_installations WHERE installation_id = :i"),
        {"i": installation_id},
    )
    return str(result.scalar_one())


async def generations(db: AsyncSession, installation_id: int) -> list[dict[str, Any]]:
    rows = await db.execute(
        text(
            "SELECT link_id, workspace_id, origin, unlinked_at, unlink_reason, unlinked_by,"
            " claimed_linked_at, generation_recorded_at FROM installation_link_generations"
            " WHERE installation_id = :i ORDER BY generation_recorded_at"
        ),
        {"i": installation_id},
    )
    return [dict(row._mapping) for row in rows]


async def orphans(db: AsyncSession) -> list[str]:
    """Open generations without a mapping, or mappings whose generation is not open."""
    rows = await db.execute(
        text(
            "SELECT g.link_id FROM installation_link_generations g LEFT JOIN github_installations m"
            " ON m.link_id = g.link_id WHERE (g.unlinked_at IS NULL) <> (m.link_id IS NOT NULL)"
        )
    )
    return [row[0] for row in rows]


async def scalar(db: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Any:
    return (await db.execute(text(sql), params or {})).scalar_one()
