"""The real worker code paths run as ``akesis_worker``, and nothing else is allowed.

Seeding uses the owner connection; the code under test uses connections whose role is
``akesis_worker``. Requires the disposable database, migrated to head.
"""

import os
import time
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import respx
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.apps.worker.__main__ import require_unprivileged_db_role
from src.packages.database import approval_jobs, log_jobs
from src.packages.database import session as session_module
from src.packages.database.models import (
    ApprovalModel,
    MutationModel,
    PipelineModel,
    WebhookEventModel,
)
from src.packages.database.repositories import (
    ApprovalRepository,
    PipelineRepository,
)
from src.packages.database.webhook_events import WebhookEventRepository
from src.packages.shared import config as config_module
from src.packages.shared.approval_service import ApprovalService
from src.packages.shared.models import (
    ApprovalStatus,
    MutationStatus,
    PipelineStatus,
    RepositoryIdentity,
    ValidationStatus,
    WorkflowRunConclusion,
    WorkflowRunProvenance,
)
from src.packages.shared.mutation_service import GitMutationService
from src.packages.shared.persisted_provenance import verify_approval_provenance
from src.packages.shared.remediation_orchestrator import RemediationOrchestrator
from src.packages.shared.webhook_admission import admit_verified_delivery
from src.packages.shared.webhook_worker import (
    ApprovalExecutionConfig,
    LogRetrievalConfig,
    RetryWorker,
)
from src.packages.shared.workflow_logs import LogLimits
from tests.integration.seeding import SEEDED_INSTALLATION_ID, seed_incident
from tests.integration.test_retry_worker_postgres import (
    _config,
    _mock_successful_verification,
    _past,
    _seed,
    private_key,  # noqa: F401 - fixture
)
from tests.support.installations import ensure_linked
from tests.support.tenancy import reset_identity, seed_approver_workspace
from tests.unit.test_worker_db_role import EXPECTED, UPDATE_COLUMNS

APPROVER = "U12345"
_FAR = datetime(2999, 1, 1, tzinfo=UTC)
Sessions = async_sessionmaker[AsyncSession]

FORGERIES = (
    ("status", "'approved'"),
    ("reviewer", "'U1'"),
    ("reason", "'ok'"),
    ("decided_at", "now()"),
    ("execution_status", "'pending'"),
    ("execution_attempts", "1"),
)


def _forged_approval(column: str, value: str) -> str:
    return (
        f"INSERT INTO approvals (approval_id, incident_id, proposal_id, commit_sha, {column}) "
        f"VALUES ('forged', 'forged', 'forged', 'forged', {value})"
    )


@pytest.fixture
async def owner() -> AsyncIterator[Sessions]:
    engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def restricted() -> AsyncIterator[Sessions]:
    engine = create_async_engine(
        os.environ["DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"server_settings": {"role": "akesis_worker"}},
    )
    yield async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    await engine.dispose()


async def test_grants_match_the_matrix_exactly(owner: Sessions) -> None:
    async with owner() as db:
        columns = (
            await db.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public'"
                )
            )
        ).all()
        assert {table for table, _ in columns} == set(EXPECTED) | {"alembic_version"}
        for table in {table for table, _ in columns}:
            for privilege in (
                "SELECT",
                "INSERT",
                "UPDATE",
                "DELETE",
                "TRUNCATE",
                "REFERENCES",
                "TRIGGER",
            ):
                held = await db.scalar(
                    text("SELECT has_table_privilege('akesis_worker', :t, :p)"),
                    {"t": table, "p": privilege},
                )
                assert held == (privilege in EXPECTED.get(table, set())), (table, privilege)
        for table, column in columns:
            for privilege in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
                held = await db.scalar(
                    text("SELECT has_column_privilege('akesis_worker', :t, :c, :p)"),
                    {"t": table, "c": column, "p": privilege},
                )
                allowed = privilege in EXPECTED.get(table, set()) or (
                    privilege == "UPDATE" and column in UPDATE_COLUMNS.get(table, set())
                )
                assert held == allowed, (table, column, privilege)


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO users DEFAULT VALUES",
        "INSERT INTO auth_sessions DEFAULT VALUES",
        "INSERT INTO workspaces DEFAULT VALUES",
        "INSERT INTO workspace_memberships DEFAULT VALUES",
        "INSERT INTO github_installations DEFAULT VALUES",
        "INSERT INTO webhook_events DEFAULT VALUES",
        "UPDATE approvals SET status = 'approved'",
        "UPDATE approvals SET reviewer = 'U1'",
        "UPDATE approvals SET decided_at = now()",
        *(_forged_approval(column, value) for column, value in FORGERIES),
        "UPDATE pipelines SET approval_id = 'x'",
        "UPDATE pipelines SET proposal_id = 'x'",
        "UPDATE pipelines SET proposal_json = '{}'",
        "UPDATE pipelines SET validation_json = '{}'",
        "UPDATE pipelines SET installation_id = 1",
        "UPDATE pipelines SET repository_owner = 'x'",
        "UPDATE pipelines SET repository_name = 'x'",
        "UPDATE pipelines SET commit_sha = 'x'",
        "UPDATE mutations SET approval_id = 'x'",
        "UPDATE mutations SET repository_name = 'x'",
        *(
            f"UPDATE webhook_events SET {column} = NULL"
            for column in (
                "installation_id",
                "event_repository_id",
                "source_repository_id",
                "source_sha",
                "source_branch",
                "run_id",
                "run_attempt",
                "payload_sha256",
            )
        ),
        "SELECT * FROM auth_sessions",
        "SELECT * FROM workspace_repositories",
        "SELECT * FROM workflow_runs",
        "INSERT INTO installation_link_generations DEFAULT VALUES",
        "UPDATE pipelines SET workspace_id = NULL, link_id = NULL",
        "UPDATE webhook_events SET workspace_id = NULL, link_id = NULL",
        "UPDATE webhook_events SET first_seen_at = NULL",
        *(f"DELETE FROM {table}" for table in EXPECTED),
    ],
)
async def test_everything_else_is_refused(restricted: Sessions, statement: str) -> None:
    async with restricted() as db:
        assert await db.scalar(text("SELECT current_user")) == "akesis_worker"
        with pytest.raises(DBAPIError) as refused:
            await db.execute(text(statement))
    assert getattr(refused.value.orig, "sqlstate", None) == "42501"


@pytest.mark.parametrize(
    ("setup", "accepted"),
    [
        (["SET LOCAL SESSION AUTHORIZATION akesis_worker"], True),
        ([], False),  # the superuser that owns the disposable database
        (
            [
                "CREATE ROLE akesis_tmp_owner NOLOGIN",
                "ALTER TABLE mutations OWNER TO akesis_tmp_owner",
                "SET LOCAL SESSION AUTHORIZATION akesis_tmp_owner",
            ],
            False,
        ),
        (
            [
                "ALTER TABLE mutations OWNER TO akesis_worker",
                "SET LOCAL SESSION AUTHORIZATION akesis_worker",
            ],
            False,
        ),
        (
            [
                "GRANT postgres TO akesis_worker WITH INHERIT FALSE",
                "SET LOCAL SESSION AUTHORIZATION akesis_worker",
            ],
            False,
        ),
        (
            [
                "ALTER ROLE akesis_worker CREATEROLE",
                "SET LOCAL SESSION AUTHORIZATION akesis_worker",
            ],
            False,
        ),
        (
            ["ALTER ROLE akesis_worker BYPASSRLS", "SET LOCAL SESSION AUTHORIZATION akesis_worker"],
            False,
        ),
        (
            ["ALTER ROLE akesis_worker CREATEDB", "SET LOCAL SESSION AUTHORIZATION akesis_worker"],
            False,
        ),
        (
            [
                "CREATE ROLE akesis_tmp_broad NOLOGIN",
                "GRANT SELECT, DELETE ON users TO akesis_tmp_broad",
                "GRANT akesis_tmp_broad TO akesis_worker",
                "SET LOCAL SESSION AUTHORIZATION akesis_worker",
            ],
            False,
        ),
    ],
    ids=[
        "worker",
        "superuser",
        "table-owner",
        "worker-owns",
        "noinherit-member",
        "createrole",
        "rls",
        "createdb",
        "broad-member",
    ],
)
async def test_startup_role_check(
    owner: Sessions, monkeypatch: pytest.MonkeyPatch, setup: list[str], accepted: bool
) -> None:
    """Every role change lives in one transaction that is rolled back."""
    monkeypatch.setattr(config_module.settings, "environment", "staging")
    async with owner() as db:
        for statement in setup:
            await db.execute(text(statement))
        check = require_unprivileged_db_role(lambda: nullcontext(db))  # type: ignore[arg-type]
        if accepted:
            await check
        else:
            with pytest.raises(SystemExit):
                await check
        await db.rollback()


async def test_startup_check_refuses_a_privileged_login_acting_as_the_worker(
    restricted: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`role=akesis_worker` on a superuser login can be undone with RESET ROLE."""
    monkeypatch.setattr(config_module.settings, "environment", "staging")
    with pytest.raises(SystemExit):
        await require_unprivileged_db_role(restricted)


async def test_role_is_hardened(owner: Sessions) -> None:
    async with owner() as db:
        row = (
            await db.execute(
                text(
                    "SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolinherit, "
                    "rolconfig FROM pg_roles WHERE rolname = 'akesis_worker'"
                )
            )
        ).one()
    assert row[:5] == (False, False, False, False, False)
    assert {"lock_timeout=10s", "statement_timeout=60s"} <= set(row.rolconfig)


async def test_admission_duplicate_and_conflict_writes(
    owner: Sessions, restricted: Sessions
) -> None:
    await _park_leftovers(owner)
    run_id = time.time_ns() // 1000
    repo = RepositoryIdentity(id=101, full_name="base/repo")
    results = []
    for index, sha in enumerate(("a" * 40, "a" * 40, "b" * 40)):
        delivery_id = f"admit-{run_id}-{index}"
        await _seed(owner, delivery_id, run_id=run_id, status="verifying", attempt_count=1)
        provenance = WorkflowRunProvenance(
            delivery_id=delivery_id,
            event_repository=repo,
            source_repository=repo,
            head_sha=sha,
            head_branch="feature",
            run_id=run_id,
            run_attempt=2,
            installation_id=404,
            verified_at=datetime.now(UTC),
        )
        # _seed persists a fork source; the duplicate path compares the source identity.
        async with owner() as db:
            await db.execute(
                update(WebhookEventModel)
                .where(WebhookEventModel.delivery_id == delivery_id)
                .values(source_repository_id=101, source_repository_name="base/repo")
            )
            await db.commit()
        async with restricted() as db:
            outcome = await admit_verified_delivery(
                db,
                delivery_id=delivery_id,
                attempt_number=1,
                provenance=provenance,
                workflow_name="CI",
                run_url="",
                conclusion=WorkflowRunConclusion.FAILURE,
            )
        results.append(outcome.result)
    assert results == ["verified", "duplicate", "conflict"]


async def _refused(sessions: Sessions, statement: str, sqlstate: str, **params: Any) -> None:
    async with sessions() as db:
        with pytest.raises(DBAPIError) as refused:
            await db.execute(text(statement), params)
    assert getattr(refused.value.orig, "sqlstate", None) == sqlstate, statement


async def test_a_finished_approval_cannot_be_replayed(
    owner: Sessions, restricted: Sessions
) -> None:
    await _park_leftovers(owner)
    seeded = await seed_incident("valid")
    approval_id = seeded.approval.approval_id
    where = f"WHERE approval_id = '{approval_id}'"
    async with owner() as db:
        await ApprovalRepository(db).record_decision(approval_id, ApprovalStatus.APPROVED, "U1")
    async with restricted() as db:
        claim: dict[str, Any] = {"batch": 5, "lease_seconds": 60, "max_attempts": 3}
        await approval_jobs.claim_due(db, now=datetime.now(UTC), **claim)
        # Refunding an attempt without parking the job is not a transition either.
        await db.commit()
        await _refused(restricted, f"UPDATE approvals SET execution_attempts = 0 {where}", "23514")
        assert await approval_jobs.complete(db, approval_id, 1, status="completed") == "recorded"
        await db.commit()
    for change in (
        "execution_status = 'pending', execution_attempts = 0",
        "execution_status = 'pending'",
        "execution_status = NULL",
    ):
        await _refused(restricted, f"UPDATE approvals SET {change} {where}", "23514")


async def test_temp_type_cannot_shadow_the_guard(owner: Sessions, restricted: Sessions) -> None:
    """The guard declares `text` variables; a temp type of that name must not redirect them."""
    await _park_leftovers(owner)
    seeded = await seed_incident("valid")
    approval_id = seeded.approval.approval_id
    async with owner() as db:
        await ApprovalRepository(db).record_decision(approval_id, ApprovalStatus.APPROVED, "U1")
    async with restricted() as db:
        claim: dict[str, Any] = {"batch": 5, "lease_seconds": 60, "max_attempts": 3}
        await approval_jobs.claim_due(db, now=datetime.now(UTC), **claim)
        assert await approval_jobs.complete(db, approval_id, 1, status="completed") == "recorded"
        await db.commit()
    async with restricted() as db:
        for statement in (
            "CREATE TYPE pg_temp.text AS ENUM ('pending')",
            "CREATE FUNCTION pg_temp.shadow(varchar) RETURNS pg_temp.text LANGUAGE sql "
            "AS $$ SELECT 'pending'::pg_temp.text $$",
            "CREATE CAST (varchar AS pg_temp.text) WITH FUNCTION pg_temp.shadow(varchar) "
            "AS ASSIGNMENT",
        ):
            await db.execute(text(statement))
        with pytest.raises(DBAPIError) as refused:
            await db.execute(
                text(
                    "UPDATE approvals SET execution_status = 'pending' "
                    f"WHERE approval_id = '{approval_id}'"
                )
            )
        assert getattr(refused.value.orig, "sqlstate", None) == "23514"
        await db.rollback()


async def test_verification_cannot_be_refreshed_or_reversed(
    owner: Sessions, restricted: Sessions
) -> None:
    stamp = datetime.now(UTC)
    seeded = await seed_incident("valid")
    for status, change in (
        ("verified", "verified_at = now()"),
        ("verified", "pipeline_id = NULL"),
        ("verified", "semantic_key = 'x'"),
        ("verified", "status = 'verifying'"),
        ("rejected", "status = 'verified'"),
        ("exhausted", "status = 'received'"),
        ("duplicate", "status = 'verified'"),
    ):
        delivery_id = f"guard-{time.time_ns()}"
        await _seed(
            owner,
            delivery_id,
            status=status,
            verified_at=stamp,
            semantic_key=delivery_id,
            pipeline_id=f"pipe_{seeded.context.incident_id}",
        )
        await _refused(
            restricted,
            f"UPDATE webhook_events SET {change} WHERE delivery_id = '{delivery_id}'",
            "23514",
        )


async def test_verification_time_cannot_be_in_the_future(
    owner: Sessions, restricted: Sessions
) -> None:
    delivery_id = f"future-{time.time_ns()}"
    await _seed(owner, delivery_id, status="verifying")
    where = f"WHERE delivery_id = '{delivery_id}'"
    for sessions in (owner, restricted):
        await _refused(
            sessions,
            f"UPDATE webhook_events SET verified_at = now() + interval '1 hour' {where}",
            "23514",
        )
    await _refused(
        owner,
        "INSERT INTO webhook_events (delivery_id, payload_sha256, event_type, status, "
        "verified_at) VALUES ('future', 'x', 'workflow_run', 'verified', now() + interval '1 day')",
        "23514",
    )


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("approval_id", "'x'"),
        ("proposal_id", "'x'"),
        ("mutation_id", "'x'"),
        ("proposal_json", "'{}'"),
        ("validation_json", "'{}'"),
        ("status", "'awaiting_approval'"),
        ("link_id", "'x'"),
        ("workspace_id", "'x'"),
    ],
)
async def test_worker_cannot_insert_a_pre_bound_pipeline(
    restricted: Sessions, column: str, value: str
) -> None:
    values = {"status": "'received'", column: value}
    await _refused(
        restricted,
        f"INSERT INTO pipelines (pipeline_id, incident_id, repository_owner, repository_name, "
        f"run_id, commit_sha, {', '.join(values)}) "
        f"VALUES ('forged', 'forged', 'o', 'r', 1, 'c', {', '.join(values.values())})",
        "42501",
    )


async def test_one_approval_binds_one_pipeline(owner: Sessions) -> None:
    seeded = await seed_incident("valid")
    await _refused(
        owner,
        "INSERT INTO pipelines (pipeline_id, incident_id, repository_owner, repository_name, "
        "run_id, commit_sha, status, approval_id) "
        "VALUES (:id, :id, 'o', 'r', 1, 'c', 'received', :approval)",
        "23505",
        id=f"dup-{time.time_ns()}",
        approval=seeded.approval.approval_id,
    )


async def _park_leftovers(owner: Sessions) -> None:
    """The worker is database-wide: leave only this test's work due."""
    async with owner() as db:
        await db.execute(delete(WebhookEventModel))
        await db.execute(update(PipelineModel).values(log_status=log_jobs.UNAVAILABLE))
        await db.execute(update(ApprovalModel).values(execution_next_attempt_at=_FAR))
        await db.commit()


@respx.mock
async def test_a_worker_tick_verifies_admits_fetches_logs_and_holds(
    owner: Sessions,
    restricted: Sessions,
    private_key: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _park_leftovers(owner)
    await ensure_linked(SEEDED_INSTALLATION_ID)
    seeded = await seed_incident("valid")
    approval_id = seeded.approval.approval_id
    async with owner() as db:
        await db.execute(delete(WebhookEventModel))  # only the delivery below is verified
        await db.execute(update(PipelineModel).values(log_status=log_jobs.UNAVAILABLE))
        await db.execute(
            update(ApprovalModel)
            .where(ApprovalModel.approval_id == approval_id)
            .values(status="approved", execution_status="pending")
        )
        await db.commit()
    run_id = time.time_ns() // 1000
    delivery_id = f"role-{run_id}"
    await _seed(
        owner,
        delivery_id,
        installation_id=7101,
        run_id=run_id,
        status="retryable_error",
        attempt_count=1,
        next_retry_at=_past(),
    )
    _mock_successful_verification(7101, run_id)
    respx.route().respond(404)  # everything else, including the log requests
    monkeypatch.setattr(session_module, "_session_factory", restricted)

    config = _config(
        private_key,
        log_retrieval=LogRetrievalConfig(
            max_attempts=3,
            deadline_seconds=30.0,
            lease_seconds=60,
            limits=LogLimits.from_settings(),
        ),
        approval_execution=ApprovalExecutionConfig(
            max_attempts=3, deadline_seconds=30.0, lease_seconds=120
        ),
    )
    summary = await RetryWorker(restricted, config).tick()

    assert summary.verified == 1
    assert summary.counters.get("logs_unavailable") == 1, summary.counters
    assert summary.counters.get("remediation_held") == 1, summary.counters


async def test_retry_claim_and_requeue_transitions(owner: Sessions, restricted: Sessions) -> None:
    await _park_leftovers(owner)
    now = datetime.now(UTC)
    delivery_id = f"role-{time.time_ns()}"
    await _seed(owner, delivery_id, status="retryable_error", next_retry_at=_past())
    async with restricted() as db:
        repo = WebhookEventRepository(db)
        assert [row.delivery_id for row in await repo.select_due(5)] == [delivery_id]
        assert await repo.claim(delivery_id, 5)
        assert await repo.release_unstarted(delivery_id, 1)
        assert await repo.claim(delivery_id, 5)
        assert await repo.record_attempt_failure(
            delivery_id, 1, retryable=True, failure_code="x", next_retry_at=now, max_attempts=5
        )
        assert await repo.exhaust(delivery_id, 0)
        await db.commit()

    seeded = await seed_incident("valid")
    approval_id = seeded.approval.approval_id
    pipeline_id = f"pipe_{seeded.context.incident_id}"
    async with owner() as db:
        await db.execute(
            update(PipelineModel)
            .where(PipelineModel.pipeline_id == pipeline_id)
            .values(log_status=log_jobs.PENDING)
        )
        await db.execute(
            update(ApprovalModel)
            .where(ApprovalModel.approval_id == approval_id)
            .values(status="approved", execution_status="pending")
        )
        await db.commit()

    async with restricted() as db:
        claim_log: dict[str, Any] = {"batch": 5, "lease_seconds": 0, "max_attempts": 2}
        claims, _ = await log_jobs.claim_due(db, now=now, **claim_log)
        assert claims == [(pipeline_id, 1)]
        assert await log_jobs.release_unstarted(db, pipeline_id, 1)
        await log_jobs.claim_due(db, now=now, **claim_log)
        assert await log_jobs.complete(db, pipeline_id, 1, status=log_jobs.PENDING) == "recorded"
        await db.execute(
            update(PipelineModel)
            .where(PipelineModel.pipeline_id == pipeline_id)
            .values(log_attempts=2)
        )
        assert (await log_jobs.claim_due(db, now=now, **claim_log))[1] == 1
        # The extracted outcome also rewrites the stored context.
        await db.execute(
            update(PipelineModel)
            .where(PipelineModel.pipeline_id == pipeline_id)
            .values(log_status=log_jobs.FETCHING)
        )
        context_json = seeded.context.model_dump_json()
        stored = await db.scalar(
            select(PipelineModel.failure_context_json).where(
                PipelineModel.pipeline_id == pipeline_id
            )
        )
        assert (
            await log_jobs.complete(
                db,
                pipeline_id,
                2,
                status=log_jobs.EXTRACTED,
                failure_context_json=context_json,
                expected_context_json=stored,
            )
            == "recorded"
        )
        await PipelineRepository(db).update_pipeline_state(
            pipeline_id, PipelineStatus.REJECTED, failure_reason="rejected by reviewer"
        )

        claims, _ = await approval_jobs.claim_due(db, now=now, **claim_log)
        assert claims == [(approval_id, 1)]
        assert await approval_jobs.hold(db, approval_id, 1) == "recorded"
        assert await approval_jobs.requeue_held(db, [approval_id]) == [approval_id]
        for attempt in (1, 2):
            claims, _ = await approval_jobs.claim_due(db, now=now, **claim_log)
            assert claims == [(approval_id, attempt)]
            await approval_jobs.complete(db, approval_id, attempt, status="pending")
        assert (await approval_jobs.claim_due(db, now=now, **claim_log))[1] == 1
        await db.commit()


async def test_post_hold_remediation_paths(
    owner: Sessions, restricted: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The code behind the hold: approver check, pipeline and mutation writes, approval insert."""
    monkeypatch.setattr(config_module.settings, "slack_approver_user_ids", [APPROVER])
    async with owner() as db:
        await reset_identity(db)
        await seed_approver_workspace(db, SEEDED_INSTALLATION_ID, APPROVER)
    seeded = await seed_incident("valid")
    approval_id = seeded.approval.approval_id
    async with owner() as db:
        await ApprovalRepository(db).record_decision(approval_id, ApprovalStatus.APPROVED, APPROVER)
        await db.execute(
            update(PipelineModel)
            .where(PipelineModel.approval_id == approval_id)
            .values(
                proposal_json=seeded.proposal.model_dump_json(),
                validation_json=seeded.validation.model_dump_json(),
            )
        )
        await db.commit()
    monkeypatch.setattr(session_module, "_session_factory", restricted)

    class Mutation:
        """Real record creation and updates; no GitHub."""

        async def create_pull_request(
            self, context: Any, proposal: Any, validation: Any, approval: Any
        ) -> Any:
            service = GitMutationService()
            await service._claim_record(context, proposal, approval, "akesis/fix/a")
            record = await service._claim_record(context, proposal, approval, "akesis/fix/a")
            async with service.repository_factory() as (_, mutations):
                await mutations.update_status(
                    record.mutation_id,
                    MutationStatus.PR_CREATED,
                    resulting_commit_sha=proposal.commit_sha,
                    validation_status=ValidationStatus.PASSED,
                    pr_number=1,
                    pr_url="u",
                    failure_reason="none",
                )
            return SimpleNamespace(mutation_id=record.mutation_id, pr_number=1, pr_url="u")

    await verify_approval_provenance(approval_id)
    orchestrator = RemediationOrchestrator(mutation_service=Mutation())
    done = await orchestrator._resume_approval_unchecked(approval_id)
    assert done.status == PipelineStatus.COMPLETED, done.failure_reason

    incident_id = f"{seeded.context.incident_id}_new"
    context = seeded.context.model_copy(update={"incident_id": incident_id})
    proposal = seeded.proposal.model_copy(
        update={"incident_id": incident_id, "proposal_id": f"prop_{incident_id}"}
    )
    now = datetime.now(UTC)
    async with restricted() as db:
        pipelines = PipelineRepository(db)
        await pipelines.create_pipeline(
            done.model_copy(
                update={
                    "pipeline_id": f"pipe_{incident_id}",
                    "incident_id": incident_id,
                    "approval_id": None,
                    "proposal_id": None,
                    "mutation_id": None,
                    "proposal_json": None,
                    "validation_json": None,
                    "status": PipelineStatus.RECEIVED,
                    "created_at": now,
                    "updated_at": now,
                }
            )
        )

    class Slack:
        async def post_approval_card(self, **kwargs: Any) -> dict[str, str]:
            return {"channel_id": "C1", "message_ts": "1"}

    service = ApprovalService(slack_client=Slack())  # type: ignore[arg-type]
    approval = await service._request_approval_unchecked(context, proposal, seeded.validation)
    async with restricted() as db:
        assert await db.get(ApprovalModel, approval.approval_id) is not None
        mutation = await db.scalar(
            select(MutationModel).where(MutationModel.approval_id == approval_id)
        )
    assert mutation is not None and mutation.status == MutationStatus.PR_CREATED.value
