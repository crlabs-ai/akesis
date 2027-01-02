"""Link generations (ADR-0013), against a disposable PostgreSQL.

Old application code (plain INSERT/DELETE on github_installations, no generation awareness) must
keep working unchanged: the database triggers maintain the generations. Every rejection is
asserted by exact SQLSTATE and by the trigger or constraint that fired.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.packages.database.tenancy import authorize
from src.packages.shared.workspace_service import unlink_installation
from tests.support.pgdb import (
    INTEGRITY,
    OLD_DELETE,
    OLD_INSERT,
    UNIQUE,
    expect_pg,
    generations,
    link_id_of,
    link_old_style,
    open_database,
    orphans,
    pg_error,
    scalar,
    two_workspaces,
)
from tests.support.tenancy import link_installation

_STAMP_TOLERANCE = timedelta(minutes=1)


@pytest.fixture
async def database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with open_database() as factory:
        yield factory


# --- normal old-code linking and unlinking ---------------------------------------------------


@pytest.mark.asyncio
async def test_old_link_sql_opens_a_generation_stamped_by_the_database_clock(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    forged = datetime(2001, 1, 1, tzinfo=UTC)
    async with database() as db:
        await db.execute(
            text(OLD_INSERT), {"i": 11, "w": workspace, "u": owner.user_id, "t": forged}
        )
        await db.commit()
        (generation,) = await generations(db, 11)
        link_id = await link_id_of(db, 11)
    assert generation["link_id"] == link_id
    assert generation["unlinked_at"] is None and generation["origin"] == "link"
    # The application's claimed time is informational; ownership time is the database clock.
    assert generation["claimed_linked_at"] == forged
    assert abs(datetime.now(UTC) - generation["generation_recorded_at"]) < _STAMP_TOLERANCE


@pytest.mark.asyncio
async def test_orm_link_of_the_existing_application_assigns_the_link_id(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        await link_installation(db, workspace, 12, owner.user_id)
        (generation,) = await generations(db, 12)
        assert generation["link_id"] == await link_id_of(db, 12)
        assert generation["workspace_id"] == workspace and generation["unlinked_at"] is None
        assert not await orphans(db)


@pytest.mark.asyncio
async def test_old_unlink_sql_and_app_unlink_close_the_generation(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, other = await two_workspaces(database)
    async with database() as db:
        await link_old_style(db, 13, workspace, owner.user_id)
        deleted = await db.execute(text(OLD_DELETE), {"i": 13, "w": workspace})
        assert deleted.scalar_one() == 13
        await db.commit()
        (closed,) = await generations(db, 13)
        assert closed["unlinked_at"] is not None
        assert closed["unlink_reason"] == "unlinked_legacy_client" and closed["unlinked_by"] is None

        # Relink elsewhere, then unlink through the real application path.
        await link_old_style(db, 13, other, owner.user_id)
        scope = await authorize(db, user_id=owner.user_id, workspace_id=other)
        await unlink_installation(db, scope, 13)
        first, second = await generations(db, 13)
    assert first["workspace_id"] == workspace and second["workspace_id"] == other
    assert second["unlink_reason"] == "unlinked" and second["unlinked_by"] == owner.user_id
    assert first["link_id"] != second["link_id"]


@pytest.mark.asyncio
async def test_relink_and_unlink_in_one_transaction_commits_consistently(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, other = await two_workspaces(database)
    params = {"i": 14, "u": owner.user_id, "t": datetime.now(UTC)}
    async with database() as db:
        await link_old_style(db, 14, workspace, owner.user_id)
        await db.execute(text(OLD_DELETE), {"i": 14, "w": workspace})
        await db.execute(text(OLD_INSERT), {**params, "w": other})
        await db.commit()
        closed, opened = await generations(db, 14)
        assert not await orphans(db)
    assert closed["unlinked_at"] is not None and opened["unlinked_at"] is None


@pytest.mark.asyncio
async def test_a_generation_cannot_close_in_the_transaction_that_created_it(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    params = {"i": 15, "w": workspace, "u": owner.user_id, "t": datetime.now(UTC)}
    async with database() as db:
        await db.execute(text(OLD_INSERT), params)
        await expect_pg(
            db,
            OLD_DELETE,
            {"i": 15, "w": workspace},
            sqlstate=INTEGRITY,
            constraint="trg_generation_before_update",
            contains="transaction that created it",
        )
        assert await generations(db, 15) == []


# --- A: a closed generation can never be inserted --------------------------------------------

_CLOSED_INSERT = (
    "INSERT INTO installation_link_generations (installation_id, workspace_id, account_id,"
    " account_login, account_type, linked_by, origin, {columns}) VALUES"
    " (801, :w, 1, 'x', 'User', :u, 'link', {values})"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("columns", "values"),
    [
        ("unlinked_at, unlink_reason", "now(), 'unlinked'"),
        ("unlinked_at, unlink_reason, unlinked_by", "now(), 'unlinked', :u"),
        ("unlink_reason", "'unlinked'"),
        ("unlinked_by", ":u"),
    ],
    ids=["closed", "closed-with-actor", "reason-only", "actor-only"],
)
async def test_direct_closed_generation_insert_is_rejected(
    database: async_sessionmaker[AsyncSession], columns: str, values: str
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        await expect_pg(
            db,
            _CLOSED_INSERT.format(columns=columns, values=values),
            {"w": workspace, "u": owner.user_id},
            sqlstate=INTEGRITY,
            constraint="trg_generation_before_insert",
            contains="created only by linking",
        )
        assert await generations(db, 801) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["link", "legacy_mapping"])
async def test_direct_open_generation_insert_is_rejected(
    database: async_sessionmaker[AsyncSession], origin: str
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        await expect_pg(
            db,
            "INSERT INTO installation_link_generations (installation_id, workspace_id,"
            " account_id, account_login, account_type, linked_by, origin)"
            " VALUES (802, :w, 1, 'x', 'User', :u, :origin)",
            {"w": workspace, "u": owner.user_id, "origin": origin},
            sqlstate=INTEGRITY,
            constraint="trg_generation_before_insert",
            contains="created only by linking",
        )
        assert await generations(db, 802) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["link", "legacy_mapping"])
async def test_a_closed_generation_cannot_be_forged_by_insert_then_close(
    database: async_sessionmaker[AsyncSession], origin: str
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        with pytest.raises(DBAPIError) as info:
            await db.execute(
                text(
                    "INSERT INTO installation_link_generations (installation_id, workspace_id,"
                    " account_id, account_login, account_type, linked_by, origin)"
                    " VALUES (807, :w, 1, 'x', 'User', :u, :origin)"
                ),
                {"w": workspace, "u": owner.user_id, "origin": origin},
            )
            await db.execute(
                text(
                    "UPDATE installation_link_generations SET unlinked_at = now(),"
                    " unlink_reason = 'unlinked' WHERE installation_id = 807"
                )
            )
            await db.commit()
        await db.rollback()
        error = pg_error(info.value)
        assert (error.sqlstate, error.constraint) == (INTEGRITY, "trg_generation_before_insert")
        assert await generations(db, 807) == []


# --- B: a caller can never choose a mapping's link_id ----------------------------------------

_MAPPING_WITH_LINK = (
    "INSERT INTO github_installations (installation_id, workspace_id, account_id, account_login,"
    " account_type, linked_by, linked_at, link_id)"
    " VALUES (:i, :w, 2, 'MAP', 'Organization', :u, now(), :link)"
)


@pytest.mark.asyncio
async def test_mapping_insert_with_an_explicit_link_id_is_rejected(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        await expect_pg(
            db,
            _MAPPING_WITH_LINK,
            {"i": 803, "w": workspace, "u": owner.user_id, "link": "lnk_invented"},
            sqlstate=INTEGRITY,
            constraint="trg_mapping_before_insert",
            contains="cannot be supplied",
        )
        assert await generations(db, 803) == []


@pytest.mark.asyncio
async def test_mapping_cannot_adopt_another_installations_generation(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, other = await two_workspaces(database)
    async with database() as db:
        victim = await link_old_style(db, 805, workspace, owner.user_id)
        await expect_pg(
            db,
            _MAPPING_WITH_LINK,
            {"i": 806, "w": other, "u": owner.user_id, "link": victim},
            sqlstate=INTEGRITY,
            constraint="trg_mapping_before_insert",
        )
        (generation,) = await generations(db, 805)
        assert generation["unlinked_at"] is None and not await orphans(db)


@pytest.mark.asyncio
async def test_a_temporary_table_cannot_shadow_the_mapping_the_guard_reads(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        await link_old_style(db, 808, workspace, owner.user_id)
        await db.execute(
            text(
                "CREATE TEMP TABLE github_installations (LIKE public.github_installations)"
                " ON COMMIT DROP"
            )
        )
        await expect_pg(
            db,
            "UPDATE public.installation_link_generations SET unlinked_at = now(),"
            " unlink_reason = 'unlinked'",
            sqlstate=INTEGRITY,
            constraint="trg_generation_before_update",
            contains="closes only when its mapping is deleted",
        )


# The application's privileges: DML on the schema, plus the TEMPORARY privilege PUBLIC has.
_NESTED_FORGE = (
    "CREATE ROLE akesis_forger NOLOGIN",
    "GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO akesis_forger",
    "SET LOCAL ROLE akesis_forger",
    "CREATE TEMP TABLE forge (w text, u text) ON COMMIT DROP",
    "CREATE FUNCTION pg_temp.forge() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN"
    " INSERT INTO public.installation_link_generations (link_id, installation_id, workspace_id,"
    " account_id, account_login, account_type, linked_by, origin)"
    " VALUES ('lnk_forged', 809, NEW.w, 1, 'x', 'User', NEW.u, 'link'); RETURN NEW; END $$",
    "CREATE TRIGGER forge BEFORE INSERT ON forge FOR EACH ROW EXECUTE FUNCTION pg_temp.forge()",
)


@pytest.mark.asyncio
async def test_a_nested_temporary_trigger_cannot_forge_a_closed_generation(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        # The role and everything it creates live only in this transaction, which is rolled back.
        for statement in _NESTED_FORGE:
            await db.execute(text(statement))
        await db.execute(
            text("INSERT INTO forge VALUES (:w, :u)"), {"w": workspace, "u": owner.user_id}
        )
        # It gets past the depth check, but the database still chooses the link_id.
        (forged,) = await generations(db, 809)
        assert forged["link_id"] != "lnk_forged"
        await expect_pg(
            db,
            "UPDATE installation_link_generations SET unlinked_at = now(),"
            " unlink_reason = 'unlinked' WHERE installation_id = 809",
            sqlstate=INTEGRITY,
            constraint="trg_generation_before_update",
            contains="transaction that created it",
        )
        assert await generations(db, 809) == []


# --- integrity of existing generations -------------------------------------------------------

_INTEGRITY_CASES = [
    pytest.param(
        "UPDATE installation_link_generations SET unlinked_at = now(), unlink_reason = 'unlinked'",
        "trg_generation_before_update",
        "closes only when its mapping is deleted",
        id="close-while-mapped",
    ),
    pytest.param(
        "UPDATE installation_link_generations SET workspace_id = :other",
        "trg_generation_before_update",
        "identity is immutable",
        id="generation-workspace",
    ),
    pytest.param(
        "UPDATE installation_link_generations SET origin = 'legacy_mapping'",
        "trg_generation_before_update",
        "identity is immutable",
        id="generation-origin",
    ),
    pytest.param(
        "UPDATE installation_link_generations SET claimed_linked_at = '2001-01-01'",
        "trg_generation_before_update",
        "identity is immutable",
        id="generation-claimed-time",
    ),
    pytest.param(
        "DELETE FROM installation_link_generations",
        "trg_generation_no_delete",
        "append-only",
        id="generation-delete",
    ),
    pytest.param(
        "TRUNCATE installation_link_generations CASCADE",
        ("trg_generation_no_truncate", "trg_mapping_no_truncate"),
        "cannot be truncated|append-only",
        id="generation-truncate",
    ),
    pytest.param(
        "UPDATE github_installations SET workspace_id = :other",
        "trg_mapping_before_update",
        "cannot move",
        id="mapping-workspace",
    ),
    pytest.param(
        "UPDATE github_installations SET link_id = 'lnk_x'",
        "trg_mapping_before_update",
        "cannot move",
        id="mapping-link",
    ),
    pytest.param(
        "TRUNCATE github_installations CASCADE",
        "trg_mapping_no_truncate",
        "cannot be truncated",
        id="mapping-truncate",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("statement", "constraint", "contains"), _INTEGRITY_CASES)
async def test_generation_integrity_is_enforced_by_the_database(
    database: async_sessionmaker[AsyncSession],
    statement: str,
    constraint: str | tuple[str, ...],
    contains: str,
) -> None:
    owner, workspace, other = await two_workspaces(database)
    async with database() as db:
        await link_old_style(db, 21, workspace, owner.user_id)
        error = await expect_pg(
            db, statement, {"other": other}, sqlstate=INTEGRITY, constraint=constraint
        )
        assert any(part in error.message for part in contains.split("|")), error
        (generation,) = await generations(db, 21)
        assert generation["unlinked_at"] is None and generation["workspace_id"] == workspace
        assert not await orphans(db)


@pytest.mark.asyncio
async def test_unevidenced_uninstall_is_refused_by_both_paths(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        await link_old_style(db, 22, workspace, owner.user_id)
        await expect_pg(
            db,
            "SELECT akesis_uninstall_installation(22)",
            sqlstate=INTEGRITY,
            constraint="akesis_uninstall_evidence",
            contains="evidence is missing",
        )
        # A forged reason setting alone cannot close a generation as github_uninstalled.
        with pytest.raises(DBAPIError) as info:
            await db.execute(
                text("SELECT set_config('akesis.unlink_reason', 'github_uninstalled', true)")
            )
            await db.execute(text(OLD_DELETE), {"i": 22, "w": workspace})
            await db.commit()
        await db.rollback()
        error = pg_error(info.value)
        assert (error.sqlstate, error.constraint) == (INTEGRITY, "trg_generation_before_update")
        assert "uninstall evidence is missing" in error.message
        assert await scalar(db, "SELECT count(*) FROM github_installations") == 1
        assert not await orphans(db)


@pytest.mark.asyncio
async def test_verified_uninstall_needs_two_not_found_observations_sixty_seconds_apart(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, _ = await two_workspaces(database)
    async with database() as db:
        link_id = await link_old_style(db, 23, workspace, owner.user_id)

        async def observe(state: str, seconds_ago: int) -> None:
            # Evidence is stamped by the database clock; this test-only back-dating insert runs
            # under replica role (superuser, transaction-local), which production code cannot.
            await db.execute(text("SET LOCAL session_replication_role = replica"))
            await db.execute(
                text(
                    "INSERT INTO installation_state_events (installation_id, link_id, source,"
                    " observed_state, recorded_at) VALUES (23, :l, 'refresh', :s,"
                    " clock_timestamp() - make_interval(secs => :ago))"
                ),
                {"l": link_id, "s": state, "ago": seconds_ago},
            )
            await db.commit()

        await observe("not_found", 5)
        await expect_pg(
            db,
            "SELECT akesis_uninstall_installation(23)",
            sqlstate=INTEGRITY,
            constraint="akesis_uninstall_evidence",
        )
        await observe("not_found", 90)
        await db.execute(text("SELECT akesis_uninstall_installation(23)"))
        await db.commit()
        (generation,) = await generations(db, 23)
        assert await scalar(db, "SELECT count(*) FROM github_installations") == 0
    assert generation["unlink_reason"] == "github_uninstalled"


# --- concurrency: only the expected unique-violation may lose a race -------------------------

_LINK_RACE_LOSS = ("uq_generations_active_installation", "github_installations_pkey")


async def _try_link(
    factory: async_sessionmaker[AsyncSession], installation_id: int, workspace: str, user: str
) -> bool:
    """True if linked. The only tolerated failure is the unique violation of a lost race; any
    other error (deadlock, lock timeout, other constraint) propagates and fails the test."""
    async with factory() as db:
        try:
            await db.execute(
                text(OLD_INSERT),
                {"i": installation_id, "w": workspace, "u": user, "t": datetime.now(UTC)},
            )
            await db.commit()
        except DBAPIError as exc:
            await db.rollback()
            error = pg_error(exc)
            if (error.sqlstate, error.constraint) not in {(UNIQUE, n) for n in _LINK_RACE_LOSS}:
                raise
            return False
        return True


@pytest.mark.asyncio
async def test_concurrent_double_link_has_one_winner_and_one_open_generation(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, other = await two_workspaces(database)
    results = await asyncio.gather(
        _try_link(database, 31, workspace, owner.user_id),
        _try_link(database, 31, other, owner.user_id),
    )
    assert sorted(results) == [False, True]
    async with database() as db:
        (generation,) = await generations(db, 31)
        assert generation["unlinked_at"] is None and not await orphans(db)


@pytest.mark.asyncio
async def test_concurrent_link_unlink_cycles_leave_consistent_generations(
    database: async_sessionmaker[AsyncSession],
) -> None:
    owner, workspace, other = await two_workspaces(database)

    async def cycle(target: str) -> int:
        linked = 0
        for _ in range(8):
            if await _try_link(database, 32, target, owner.user_id):
                linked += 1
                async with database() as db:
                    deleted = await db.execute(text(OLD_DELETE), {"i": 32, "w": target})
                    assert deleted.scalar_one() == 32
                    await db.commit()
        return linked

    linked = sum(await asyncio.gather(cycle(workspace), cycle(other)))
    async with database() as db:
        history = await generations(db, 32)
        assert len(history) == linked and linked >= 1
        assert all(g["unlinked_at"] is not None for g in history)
        assert len({g["link_id"] for g in history}) == len(history)
        assert not await orphans(db)


@pytest.mark.asyncio
async def test_link_of_an_already_linked_installation_is_a_unique_violation(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """What the application maps to `installation_already_linked` (409)."""
    owner, workspace, other = await two_workspaces(database)
    async with database() as db:
        await link_old_style(db, 33, workspace, owner.user_id)
        await expect_pg(
            db,
            OLD_INSERT,
            {"i": 33, "w": other, "u": owner.user_id, "t": datetime.now(UTC)},
            sqlstate=UNIQUE,
            constraint=_LINK_RACE_LOSS,
        )
        (generation,) = await generations(db, 33)
        assert generation["workspace_id"] == workspace and not await orphans(db)
