"""Phase 3B schema integrity (ADR-0013 M2), against a disposable PostgreSQL.

Evidence and ownership records are immutable, ownership associations are all-or-nothing and tied
to a real link generation, and database-clock timestamps cannot be supplied or rewritten. Every
rejection is asserted by exact SQLSTATE and by the constraint or trigger that fired.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.support.pgdb import (
    CHECK,
    FOREIGN_KEY,
    INTEGRITY,
    UNIQUE,
    expect_pg,
    link_old_style,
    open_database,
    scalar,
    two_workspaces,
)

_STAMP_TOLERANCE = timedelta(minutes=1)
_FORGED = datetime(2001, 1, 1, tzinfo=UTC)

_DELIVERY = (
    "INSERT INTO webhook_events (delivery_id, payload_sha256, event_type, status, attempt_count,"
    " received_at, updated_at, installation_id, workspace_id, link_id)"
    " VALUES (:d, repeat('p3b0', 16), 'workflow_run', 'received', 0, now(), now(),"
    " :inst, :w, :link)"
)


@pytest.fixture
async def database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with open_database() as factory:
        yield factory


@dataclass(frozen=True)
class World:
    """Two workspaces, each owning one linked installation (51 in `ws`, 52 in `other`)."""

    user: str
    ws: str
    other: str
    link: str
    other_link: str

    def resolve(self, value: Any) -> Any:
        tokens = {
            "@ws": self.ws,
            "@other": self.other,
            "@link": self.link,
            "@other_link": self.other_link,
            "@user": self.user,
        }
        return tokens.get(value, value) if isinstance(value, str) else value


async def world(factory: async_sessionmaker[AsyncSession]) -> World:
    owner, ws, other = await two_workspaces(factory)
    async with factory() as db:
        link = await link_old_style(db, 51, ws, owner.user_id)
        other_link = await link_old_style(db, 52, other, owner.user_id)
    return World(owner.user_id, ws, other, link, other_link)


async def add_delivery(
    db: AsyncSession, delivery_id: str, w: World | None = None, *, installation: int | None = None
) -> None:
    owned = w is not None and installation is not None
    await db.execute(
        text(_DELIVERY),
        {
            "d": delivery_id,
            "inst": installation,
            "w": w.ws if owned and w else None,
            "link": w.link if owned and w else None,
        },
    )
    await db.commit()


# --- R2: webhook_events ownership ------------------------------------------------------------


@pytest.mark.asyncio
async def test_unassigned_and_validly_assigned_deliveries_are_accepted(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "legacy")  # fully unassigned, no installation
        await add_delivery(db, "known-installation", installation=51)  # unassigned, installation
        await add_delivery(db, "assigned", w, installation=51)  # valid association
        row = (
            await db.execute(
                text(
                    "SELECT workspace_id, link_id, installation_id FROM webhook_events"
                    " WHERE delivery_id = 'assigned'"
                )
            )
        ).one()
    assert tuple(row) == (w.ws, w.link, 51)


_INVALID_ASSOCIATIONS = [
    pytest.param(
        {"w": None, "link": "@link", "inst": 51},
        CHECK,
        "ck_webhook_events_owner_pair",
        id="link-without-workspace",
    ),
    pytest.param(
        {"w": "@ws", "link": None, "inst": 51},
        CHECK,
        "ck_webhook_events_owner_pair",
        id="workspace-without-link",
    ),
    pytest.param(
        {"w": "@ws", "link": "@link", "inst": None},
        CHECK,
        "ck_webhook_events_link_requires_installation",
        id="link-without-installation",
    ),
    pytest.param(
        {"w": "@other", "link": "@link", "inst": 51},
        FOREIGN_KEY,
        "fk_webhook_events_generation",
        id="workspace-does-not-own-the-link",
    ),
    pytest.param(
        {"w": "@ws", "link": "@link", "inst": 52},
        FOREIGN_KEY,
        "fk_webhook_events_generation",
        id="installation-is-not-the-links",
    ),
    pytest.param(
        {"w": "@ws", "link": "lnk_unknown", "inst": 51},
        FOREIGN_KEY,
        "fk_webhook_events_generation",
        id="unknown-link",
    ),
    pytest.param(
        {"w": "@other", "link": "@other_link", "inst": 51},
        FOREIGN_KEY,
        "fk_webhook_events_generation",
        id="consistent-owner-wrong-installation",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("values", "sqlstate", "constraint"), _INVALID_ASSOCIATIONS)
async def test_invalid_webhook_event_associations_are_rejected(
    database: async_sessionmaker[AsyncSession],
    values: dict[str, Any],
    sqlstate: str,
    constraint: str,
) -> None:
    w = await world(database)
    params = {key: w.resolve(value) for key, value in values.items()}
    async with database() as db:
        await expect_pg(
            db, _DELIVERY, {"d": "bad", **params}, sqlstate=sqlstate, constraint=constraint
        )
        assert await scalar(db, "SELECT count(*) FROM webhook_events WHERE delivery_id='bad'") == 0


@pytest.mark.asyncio
async def test_a_delivery_is_bound_once_and_never_rebound(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "late", installation=51)
        # Unassigned -> assigned is allowed once (admission resolves the link).
        await db.execute(
            text(
                "UPDATE webhook_events SET workspace_id = :w, link_id = :l WHERE delivery_id='late'"
            ),
            {"w": w.ws, "l": w.link},
        )
        await db.commit()
        for statement in (
            "UPDATE webhook_events SET workspace_id = :other WHERE delivery_id = 'late'",
            "UPDATE webhook_events SET workspace_id = NULL, link_id = NULL"
            " WHERE delivery_id = 'late'",
            "UPDATE webhook_events SET link_id = :other_link, workspace_id = :other,"
            " installation_id = 52 WHERE delivery_id = 'late'",
        ):
            await expect_pg(
                db,
                statement,
                {"other": w.other, "other_link": w.other_link},
                sqlstate=INTEGRITY,
                constraint="trg_webhook_events_before_update",
                contains="bound to its first resolved link generation",
            )


# --- database-clock stamps: supplied values are overwritten, then frozen ---------------------


@pytest.mark.asyncio
async def test_first_seen_at_is_stamped_by_the_database_and_never_edited(
    database: async_sessionmaker[AsyncSession],
) -> None:
    async with database() as db:
        await db.execute(
            text(
                "INSERT INTO webhook_events (delivery_id, payload_sha256, event_type, status,"
                " attempt_count, received_at, updated_at, first_seen_at)"
                " VALUES ('stamped', repeat('p3b0', 16), 'workflow_run', 'received', 0,"
                " now(), now(), :t)"
            ),
            {"t": _FORGED},
        )
        await db.commit()
        stamped = await scalar(
            db, "SELECT first_seen_at FROM webhook_events WHERE delivery_id = 'stamped'"
        )
        assert abs(datetime.now(UTC) - stamped) < _STAMP_TOLERANCE  # the forged value is gone
        await expect_pg(
            db,
            "UPDATE webhook_events SET first_seen_at = :t WHERE delivery_id = 'stamped'",
            {"t": _FORGED},
            sqlstate=INTEGRITY,
            constraint="trg_webhook_events_before_update",
            contains="first_seen_at is immutable",
        )


@pytest.mark.asyncio
async def test_a_legacy_row_never_gains_first_seen_at(
    database: async_sessionmaker[AsyncSession],
) -> None:
    async with database() as db:
        # A pre-existing row has no database-clock evidence; test-only replica insert models it.
        await db.execute(text("SET LOCAL session_replication_role = replica"))
        await db.execute(
            text(
                "INSERT INTO webhook_events (delivery_id, payload_sha256, event_type, status,"
                " attempt_count, received_at, updated_at)"
                " VALUES ('legacy-null', repeat('p3b0', 16),"
                " 'workflow_run', 'received', 0, now(), now())"
            )
        )
        await db.commit()
        assert await scalar(
            db, "SELECT first_seen_at IS NULL FROM webhook_events WHERE delivery_id='legacy-null'"
        )
        await expect_pg(
            db,
            "UPDATE webhook_events SET first_seen_at = now() WHERE delivery_id = 'legacy-null'",
            sqlstate=INTEGRITY,
            constraint="trg_webhook_events_before_update",
        )


@pytest.mark.asyncio
async def test_a_legacy_delivery_is_never_bound(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await db.execute(text("SET LOCAL session_replication_role = replica"))
        await add_delivery(db, "legacy-unbound", installation=51)  # no first_seen_at
        await expect_pg(
            db,
            "UPDATE webhook_events SET workspace_id = :w, link_id = :l"
            " WHERE delivery_id = 'legacy-unbound'",
            {"w": w.ws, "l": w.link},
            sqlstate=INTEGRITY,
            constraint="trg_webhook_events_before_update",
            contains="legacy delivery cannot be bound",
        )


# --- pipelines: nullable, all-or-nothing ownership -------------------------------------------

_PIPELINE = (
    "INSERT INTO pipelines (pipeline_id, incident_id, repository_owner, repository_name, run_id,"
    " commit_sha, installation_id, workspace_id, link_id)"
    " VALUES ('p3b-' || :p, 'p3b-' || :p, 'o', 'r', 1, repeat('a', 40), :inst, :w, :link)"
)


@pytest.mark.asyncio
async def test_pipeline_ownership_is_optional_but_all_or_nothing(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    inst: int | None
    async with database() as db:
        for pipeline, inst, ws, link in (
            ("legacy", 51, None, None),
            ("owned", 51, w.ws, w.link),
        ):
            await db.execute(text(_PIPELINE), {"p": pipeline, "inst": inst, "w": ws, "link": link})
            await db.commit()
        cases = [
            ("a", 51, None, w.link, CHECK, "ck_pipelines_owner_pair"),
            ("b", 51, w.ws, None, CHECK, "ck_pipelines_owner_pair"),
            ("c", None, w.ws, w.link, CHECK, "ck_pipelines_owner_installation"),
            ("d", 51, w.other, w.link, FOREIGN_KEY, "fk_pipelines_generation"),
            ("e", 52, w.ws, w.link, FOREIGN_KEY, "fk_pipelines_generation"),
        ]
        for pipeline, inst, ws, link, sqlstate, constraint in cases:
            await expect_pg(
                db,
                _PIPELINE,
                {"p": pipeline, "inst": inst, "w": ws, "link": link},
                sqlstate=sqlstate,
                constraint=constraint,
            )
        owned = await scalar(db, "SELECT count(*) FROM pipelines WHERE pipeline_id LIKE 'p3b-%'")
        assert owned == 2  # only the two valid rows; every invalid one was rejected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pipeline", "assignment"),
    [
        pytest.param("unowned", "workspace_id = :w, link_id = :l", id="adopt-unowned"),
        pytest.param(
            "owned",
            "workspace_id = :other, link_id = :other_link, installation_id = 52",
            id="move-owned",
        ),
        pytest.param("owned", "workspace_id = NULL, link_id = NULL", id="disown"),
        pytest.param("unowned", "installation_id = 52", id="change-installation"),
        pytest.param("anonymous", "installation_id = 51", id="adopt-installation"),
    ],
)
async def test_pipeline_ownership_is_immutable(
    database: async_sessionmaker[AsyncSession], pipeline: str, assignment: str
) -> None:
    w = await world(database)
    async with database() as db:
        for name, inst, ws, link in (
            ("anonymous", None, None, None),
            ("unowned", 51, None, None),
            ("owned", 51, w.ws, w.link),
        ):
            await db.execute(text(_PIPELINE), {"p": name, "inst": inst, "w": ws, "link": link})
        await db.commit()
        await expect_pg(
            db,
            f"UPDATE pipelines SET {assignment} WHERE pipeline_id = :p",  # noqa: S608
            {
                "p": f"p3b-{pipeline}",
                "w": w.ws,
                "l": w.link,
                "other": w.other,
                "other_link": w.other_link,
            },
            sqlstate=INTEGRITY,
            constraint="trg_pipelines_before_update",
            contains="ownership is immutable",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        pytest.param(
            "DELETE FROM pipelines WHERE pipeline_id = 'p3b-owned'",
            "trg_pipelines_no_delete",
            id="delete",
        ),
        pytest.param("TRUNCATE pipelines CASCADE", "trg_pipelines_no_truncate", id="truncate"),
        pytest.param(
            "UPDATE pipelines SET pipeline_id = 'p3b-renamed' WHERE pipeline_id = 'p3b-owned'",
            "trg_pipelines_before_update",
            id="rename-pipeline",
        ),
        pytest.param(
            "UPDATE pipelines SET incident_id = 'p3b-renamed' WHERE pipeline_id = 'p3b-owned'",
            "trg_pipelines_before_update",
            id="rename-incident",
        ),
        pytest.param(
            "INSERT INTO pipelines (pipeline_id, incident_id, repository_owner, repository_name,"
            " run_id, commit_sha) VALUES ('p3b-owned', 'p3b-owned', 'o', 'r', 1, repeat('a', 40))"
            " ON CONFLICT (pipeline_id) DO UPDATE SET workspace_id = NULL, link_id = NULL",
            "trg_pipelines_before_update",
            id="upsert",
        ),
    ],
)
async def test_a_pipeline_cannot_be_replaced_under_another_owner(
    database: async_sessionmaker[AsyncSession], statement: str, constraint: str
) -> None:
    w = await world(database)
    async with database() as db:
        await db.execute(text(_PIPELINE), {"p": "owned", "inst": 51, "w": w.ws, "link": w.link})
        await db.commit()
        await expect_pg(db, statement, sqlstate=INTEGRITY, constraint=constraint)
        if constraint == "trg_pipelines_no_delete":  # so the same ids cannot be re-inserted
            await expect_pg(
                db,
                _PIPELINE,
                {"p": "owned", "inst": 52, "w": w.other, "link": w.other_link},
                sqlstate=UNIQUE,
                constraint=("pipelines_pkey", "pipelines_incident_id_key"),
            )
        assert (
            await scalar(db, "SELECT workspace_id FROM pipelines WHERE pipeline_id = 'p3b-owned'")
            == w.ws
        )


# --- R1: installation_state_events is append-only evidence -----------------------------------

_STATE_EVENT = (
    "INSERT INTO installation_state_events (installation_id, link_id, source, observed_state,"
    " delivery_id, recorded_at) VALUES (:inst, :link, 'refresh', :state, :d, :t)"
    " RETURNING event_id"
)


async def add_state_event(
    db: AsyncSession,
    inst: int | None,
    link: str | None,
    state: str = "not_found",
    delivery: str | None = None,
    recorded_at: datetime | None = None,
) -> int:
    result = await db.execute(
        text(_STATE_EVENT),
        {"inst": inst, "link": link, "state": state, "d": delivery, "t": recorded_at},
    )
    event_id: int = result.scalar_one()
    await db.commit()
    return event_id


@pytest.mark.asyncio
async def test_state_event_timestamp_is_database_stamped(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        event_id = await add_state_event(db, 51, w.link, recorded_at=_FORGED)
        stamped = await scalar(
            db,
            "SELECT recorded_at FROM installation_state_events WHERE event_id = :e",
            {"e": event_id},
        )
    assert abs(datetime.now(UTC) - stamped) < _STAMP_TOLERANCE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statement", "constraint", "contains"),
    [
        pytest.param(
            "UPDATE installation_state_events SET recorded_at = recorded_at - interval '1 hour'",
            "trg_state_events_append_only",
            "UPDATE is not permitted",
            id="backdate-recorded-at",
        ),
        pytest.param(
            "UPDATE installation_state_events SET observed_state = 'active'",
            "trg_state_events_append_only",
            "UPDATE is not permitted",
            id="change-state",
        ),
        pytest.param(
            "UPDATE installation_state_events SET link_id = :other_link, installation_id = 52",
            "trg_state_events_append_only",
            "UPDATE is not permitted",
            id="reassign-link",
        ),
        pytest.param(
            "UPDATE installation_state_events SET delivery_id = NULL",
            "trg_state_events_append_only",
            "UPDATE is not permitted",
            id="direct-delivery-detach",
        ),
        pytest.param(
            "DELETE FROM installation_state_events",
            "trg_state_events_append_only",
            "DELETE is not permitted",
            id="delete",
        ),
        pytest.param(
            "TRUNCATE installation_state_events",
            "trg_state_events_no_truncate",
            "TRUNCATE is not permitted",
            id="truncate",
        ),
    ],
)
async def test_state_events_cannot_be_rewritten(
    database: async_sessionmaker[AsyncSession], statement: str, constraint: str, contains: str
) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "evidence-delivery")
        await add_state_event(db, 51, w.link, delivery="evidence-delivery")
        before = await scalar(db, "SELECT recorded_at FROM installation_state_events")
        await expect_pg(
            db,
            statement,
            {"other_link": w.other_link},
            sqlstate=INTEGRITY,
            constraint=constraint,
            contains=contains,
        )
        assert await scalar(db, "SELECT recorded_at FROM installation_state_events") == before


@pytest.mark.asyncio
async def test_forged_backdated_evidence_cannot_close_a_generation(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """D: two fresh observations cannot be aged into a 60-second gap after the fact."""
    w = await world(database)
    async with database() as db:
        await add_state_event(db, 51, w.link)
        await add_state_event(db, 51, w.link)
        await expect_pg(
            db,
            "UPDATE installation_state_events SET recorded_at = recorded_at - interval '10 min'"
            " WHERE event_id = (SELECT min(event_id) FROM installation_state_events)",
            sqlstate=INTEGRITY,
            constraint="trg_state_events_append_only",
        )
        await expect_pg(
            db,
            "SELECT akesis_uninstall_installation(51)",
            sqlstate=INTEGRITY,
            constraint="akesis_uninstall_evidence",
        )
        assert await scalar(db, "SELECT count(*) FROM github_installations") == 2


@pytest.mark.asyncio
async def test_a_temporary_table_cannot_forge_uninstall_evidence(
    database: async_sessionmaker[AsyncSession],
) -> None:
    await world(database)
    async with database() as db:
        await db.execute(
            text(
                "CREATE TEMP TABLE installation_state_events"
                " (LIKE public.installation_state_events) ON COMMIT DROP"
            )
        )
        await db.execute(
            text(
                "INSERT INTO pg_temp.installation_state_events (event_id, installation_id,"
                " link_id, source, observed_state, recorded_at)"
                " SELECT n, installation_id, link_id, 'refresh', 'not_found',"
                " now() - n * interval '2 minutes'"
                " FROM github_installations, generate_series(1, 2) AS n"
                " WHERE installation_id = 51"
            )
        )
        await expect_pg(
            db,
            "SELECT akesis_uninstall_installation(51)",
            sqlstate=INTEGRITY,
            constraint="akesis_uninstall_evidence",
        )


@pytest.mark.asyncio
async def test_a_nested_temporary_trigger_cannot_detach_evidence(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "kept")
        await add_state_event(db, 51, w.link, delivery="kept")
        for statement in (
            "CREATE TEMP TABLE detach (x int) ON COMMIT DROP",
            "CREATE FUNCTION pg_temp.detach() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN"
            " UPDATE public.installation_state_events SET delivery_id = NULL; RETURN NEW; END $$",
            "CREATE TRIGGER detach BEFORE INSERT ON detach"
            " FOR EACH ROW EXECUTE FUNCTION pg_temp.detach()",
        ):
            await db.execute(text(statement))
        await expect_pg(
            db,
            "INSERT INTO detach VALUES (1)",
            sqlstate=INTEGRITY,
            constraint="trg_state_events_append_only",
        )


@pytest.mark.asyncio
async def test_purging_a_delivery_may_only_detach_it_from_its_evidence(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "purged")
        event_id = await add_state_event(db, 51, w.link, delivery="purged")
        before = (
            await db.execute(
                text("SELECT recorded_at, observed_state FROM installation_state_events")
            )
        ).one()
        await db.execute(text("DELETE FROM webhook_events WHERE delivery_id = 'purged'"))
        await db.commit()
        after = (
            await db.execute(
                text(
                    "SELECT recorded_at, observed_state, delivery_id FROM installation_state_events"
                    " WHERE event_id = :e"
                ),
                {"e": event_id},
            )
        ).one()
    assert (after[0], after[1], after[2]) == (before[0], before[1], None)


# --- R1: composite (link_id, installation_id) foreign keys ------------------------------------


@pytest.mark.asyncio
async def test_state_events_and_refresh_jobs_must_name_their_links_installation(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    job = (
        "INSERT INTO installation_refresh_jobs (installation_id, link_id, kind, due_at)"
        " VALUES (:inst, :link, :kind, now())"
    )
    async with database() as db:
        await add_state_event(db, 51, w.link)  # valid
        await add_state_event(db, 51, None, state="active")  # an unresolved hint has no link yet
        await db.execute(text(job), {"inst": 51, "link": w.link, "kind": "state"})  # valid
        await db.commit()
        await expect_pg(
            db,
            _STATE_EVENT,
            {"inst": 52, "link": w.link, "state": "not_found", "d": None, "t": None},
            sqlstate=FOREIGN_KEY,
            constraint="fk_state_events_link_installation",
        )
        await expect_pg(
            db,
            job,
            {"inst": 52, "link": w.link, "kind": "repositories"},
            sqlstate=FOREIGN_KEY,
            constraint="fk_refresh_jobs_link_installation",
        )
        await expect_pg(  # a pending job per installation and kind is coalesced
            db,
            job,
            {"inst": 51, "link": w.link, "kind": "state"},
            sqlstate=UNIQUE,
            constraint="uq_refresh_jobs_coalesce",
        )


# --- R1: workflow_runs keeps identity, ownership, outcome and its database-clock stamp -------

_RUN = (
    "INSERT INTO workflow_runs (semantic_key, delivery_id, workspace_id, link_id, installation_id,"
    " event_repository_id, event_repository_name, run_id, run_attempt, conclusion, classification,"
    " provenance_level, recorded_at) VALUES (:key, :d, :w, :link, 51, 1, 'o/r', 7, 1, 'failure',"
    " :cls, 'verified', :t) RETURNING workflow_run_id"
)


async def add_run(
    db: AsyncSession, w: World, key: str, delivery: str, cls: str = "history", t: Any = None
) -> str:
    await add_delivery(db, delivery, w, installation=51)
    result = await db.execute(
        text(_RUN), {"key": key, "d": delivery, "w": w.ws, "link": w.link, "cls": cls, "t": t}
    )
    run_id: str = result.scalar_one()
    await db.commit()
    return run_id


@pytest.mark.asyncio
async def test_workflow_run_stamp_is_database_clock_and_frozen(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await add_run(db, w, "k1", "run-delivery", t=_FORGED)
        stamped = await scalar(db, "SELECT recorded_at FROM workflow_runs WHERE semantic_key='k1'")
    assert abs(datetime.now(UTC) - stamped) < _STAMP_TOLERANCE


_FROZEN_RUN_COLUMNS = [
    "recorded_at = recorded_at - interval '1 hour'",
    "workspace_id = :other",
    "link_id = :other_link",
    "installation_id = 52",
    "delivery_id = 'another-delivery'",
    "semantic_key = 'rewritten'",
    "workflow_run_id = 'wfr_rewritten'",
    "run_id = 8",
    "run_attempt = 2",
    "event_repository_id = 2",
    "conclusion = 'success'",
    "classification = 'incident'",
    "provenance_level = 'signed_claim'",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("assignment", _FROZEN_RUN_COLUMNS)
async def test_workflow_run_identity_ownership_and_outcome_are_immutable(
    database: async_sessionmaker[AsyncSession], assignment: str
) -> None:
    w = await world(database)
    async with database() as db:
        await add_run(db, w, "k2", "run-delivery")
        await expect_pg(
            db,
            f"UPDATE workflow_runs SET {assignment}",  # noqa: S608 - fixed constant list
            {"other": w.other, "other_link": w.other_link},
            sqlstate=INTEGRITY,
            constraint="trg_workflow_runs_guard",
            contains="immutable",
        )


@pytest.mark.asyncio
async def test_workflow_run_attention_is_mutable_and_pipeline_is_set_once(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await add_run(db, w, "k3", "incident-delivery", cls="incident")
        for pipeline in ("pipe-1", "pipe-2"):
            await db.execute(
                text(_PIPELINE), {"p": pipeline, "inst": 51, "w": w.ws, "link": w.link}
            )
        await db.commit()
        await db.execute(text("UPDATE workflow_runs SET attention = true"))
        await db.execute(text("UPDATE workflow_runs SET pipeline_id = 'p3b-pipe-1'"))
        await db.commit()
        assert await scalar(
            db, "SELECT attention AND pipeline_id = 'p3b-pipe-1' FROM workflow_runs"
        )
        for assignment in ("pipeline_id = 'p3b-pipe-2'", "pipeline_id = NULL"):
            await expect_pg(
                db,
                f"UPDATE workflow_runs SET {assignment}",  # noqa: S608 - fixed constants
                sqlstate=INTEGRITY,
                constraint="trg_workflow_runs_guard",
                contains="set once",
            )


# --- R1: a replay request is immutable; only its outcome moves, once -------------------------

_REPLAY = (
    "INSERT INTO webhook_replays (delivery_id, replay_number, replay_epoch, requested_by, reason,"
    " idempotency_key, requested_at) VALUES (:d, :n, 0, :u, 'operator retry', :k, :t)"
    " RETURNING replay_id"
)


async def add_replay(
    db: AsyncSession, w: World, delivery: str, number: int = 1, t: Any = None
) -> str:
    result = await db.execute(
        text(_REPLAY), {"d": delivery, "n": number, "u": w.user, "k": f"key-{number}", "t": t}
    )
    replay_id: str = result.scalar_one()
    await db.commit()
    return replay_id


@pytest.mark.asyncio
async def test_replay_request_stamp_is_database_clock(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "replayed")
        await add_replay(db, w, "replayed", t=_FORGED)
        stamped = await scalar(db, "SELECT requested_at FROM webhook_replays")
    assert abs(datetime.now(UTC) - stamped) < _STAMP_TOLERANCE


_FROZEN_REPLAY_COLUMNS = [
    "replay_id = 'rpl_rewritten'",
    "delivery_id = 'another-delivery'",
    "replay_number = 2",
    "replay_epoch = 5",
    "requested_by = 'someone-else'",
    "reason = 'rewritten reason'",
    "requested_at = requested_at - interval '1 hour'",
    "prior_failure_code = 'rewritten'",
    "idempotency_key = 'rewritten'",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("assignment", _FROZEN_REPLAY_COLUMNS)
async def test_replay_request_fields_are_immutable(
    database: async_sessionmaker[AsyncSession], assignment: str
) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "replayed")
        await add_replay(db, w, "replayed")
        await expect_pg(
            db,
            f"UPDATE webhook_replays SET {assignment}",  # noqa: S608 - fixed constant list
            sqlstate=INTEGRITY,
            constraint="trg_webhook_replays_guard",
            contains="immutable",
        )


@pytest.mark.asyncio
async def test_replay_outcome_moves_once_from_pending_to_final(
    database: async_sessionmaker[AsyncSession],
) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "replayed")
        await add_replay(db, w, "replayed")
        await db.execute(
            text(
                "UPDATE webhook_replays SET outcome = 'admitted', outcome_code = 'ok',"
                " completed_at = now()"
            )
        )
        await db.commit()
        for assignment in (
            "outcome = 'failed'",
            "outcome_code = 'changed'",
            "completed_at = completed_at + interval '1 hour'",
        ):
            await expect_pg(
                db,
                f"UPDATE webhook_replays SET {assignment}",  # noqa: S608 - fixed constants
                sqlstate=INTEGRITY,
                constraint="trg_webhook_replays_guard",
                contains="final once recorded",
            )
        assert await scalar(db, "SELECT outcome FROM webhook_replays") == "admitted"


@pytest.mark.asyncio
async def test_replay_limits_are_enforced(database: async_sessionmaker[AsyncSession]) -> None:
    w = await world(database)
    async with database() as db:
        await add_delivery(db, "replayed")
        await add_replay(db, w, "replayed", 1)
        params = {"d": "replayed", "u": w.user, "t": None}
        await expect_pg(
            db,
            _REPLAY,
            {**params, "n": 4, "k": "k4"},
            sqlstate=CHECK,
            constraint="ck_replay_max_three",
        )
        await expect_pg(
            db,
            _REPLAY,
            {**params, "n": 1, "k": "other-key"},
            sqlstate=UNIQUE,
            constraint="uq_replay_delivery_number",
        )
        await expect_pg(  # a second replay while one is still pending
            db,
            _REPLAY,
            {**params, "n": 2, "k": "k2"},
            sqlstate=UNIQUE,
            constraint="uq_replay_one_open",
        )
