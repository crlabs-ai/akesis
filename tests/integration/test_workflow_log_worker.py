"""Phase 1.10 worker stage against disposable PostgreSQL: persisted provenance gates every request.

GitHub (API and the signed download host) is mocked with respx and DNS resolution is patched, so no
real network is used. The real worker claim, persisted-provenance check, App authentication,
retrieval, archive parsing and persistence run unchanged.
"""

import asyncio
import io
import json
import re
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select, update

from src.apps.worker import requeue_held
from src.packages.database import log_jobs, remediation_jobs
from src.packages.database.models import PipelineModel
from src.packages.database.session import get_session_factory
from src.packages.sdk import github_actions_logs
from src.packages.sdk.llm_client import GeminiClient
from src.packages.shared import webhook_worker
from src.packages.shared.approval_service import ApprovalService
from src.packages.shared.context_resolver import CodebaseContextResolver
from src.packages.shared.models import FailureContext, PipelineStatus
from src.packages.shared.mutation_service import GitMutationService
from src.packages.shared.persisted_provenance import ProvenanceRejected, verify_context_provenance
from src.packages.shared.prompt_builder import DiagnosticPromptBuilder
from src.packages.shared.remediation_orchestrator import RemediationOrchestrator
from src.packages.shared.webhook_admission import REMEDIATION_DISABLED_REASON
from src.packages.shared.webhook_worker import (
    ApprovalExecutionConfig,
    LogRetrievalConfig,
    RetryWorker,
    TickSummary,
    WorkerConfig,
)
from src.packages.shared.workflow_logs import LogLimits, retrieve_failure_signal
from tests.integration.seeding import Seeded, seed_incident

APP_ID = 123
SIGNED = "https://results-receiver.actions.githubusercontent.com/logs.zip?sig=SIGNEDSECRET"
LOG = (
    b"2026-11-19T10:00:01.0000000Z FAILED tests/test_calc.py::test_add - AssertionError: no\n"
    b"2026-11-19T10:00:01.0000000Z tests/test_calc.py:7: AssertionError\n"
    b"2026-11-19T10:00:02.0000000Z ##[error]Process completed with exit code 1.\n"
)


def _archive() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("test/2_Run tests.txt", LOG)
    return buffer.getvalue()


@pytest.fixture(scope="module")
def private_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolve(host: str) -> list[str]:
        return ["140.82.112.21"]

    monkeypatch.setattr(github_actions_logs, "resolve_host", resolve)


def _worker(private_key: str, *, max_attempts: int = 3) -> RetryWorker:
    config = WorkerConfig(
        poll_seconds=0.05,
        batch_size=20,
        max_attempts=5,
        base_delay_seconds=60,
        max_delay_seconds=900,
        provider_ceiling_seconds=86400,
        db_backoff_max_seconds=0.05,
        verification_deadline_seconds=60.0,
        github_api_url="https://api.github.com",
        github_app_id=APP_ID,
        github_app_private_key=private_key,
        log_retrieval=LogRetrievalConfig(
            max_attempts=max_attempts,
            deadline_seconds=30.0,
            lease_seconds=120,
            limits=LogLimits(
                max_compressed_bytes=1_000_000,
                max_entries=50,
                max_total_bytes=5_000_000,
                max_file_bytes=2_000_000,
                max_ratio=100,
                max_parse_chars=100_000,
                allowed_hosts=("actions.githubusercontent.com",),
            ),
        ),
    )
    return RetryWorker(get_session_factory(), config)


async def _only(seeded: Seeded) -> str:
    """The worker is database-wide: park every other pipeline so only this one is due."""
    pipeline_id = f"pipe_{seeded.context.incident_id}"
    async with get_session_factory()() as session:
        await session.execute(
            update(PipelineModel)
            .where(PipelineModel.pipeline_id != pipeline_id)
            .values(log_status="unavailable")
        )
        await session.commit()
    return pipeline_id


async def _row(pipeline_id: str) -> PipelineModel:
    async with get_session_factory()() as session:
        return (
            await session.execute(
                select(PipelineModel).where(PipelineModel.pipeline_id == pipeline_id)
            )
        ).scalar_one()


def _mock_github(seeded: Seeded, *, logs_status: int = 302) -> dict[str, Any]:
    ctx = seeded.context
    recorded: dict[str, Any] = {}
    respx.get("https://api.github.com/app/installations/42").respond(
        200, json={"id": 42, "app_id": APP_ID, "suspended_at": None}
    )

    def token(request: httpx.Request) -> httpx.Response:
        recorded["scope"] = json.loads(request.content)
        expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        return httpx.Response(201, json={"token": "ghs_worker_test", "expires_at": expires})

    respx.post("https://api.github.com/app/installations/42/access_tokens").mock(side_effect=token)
    base = f"https://api.github.com/repos/crlabs-ai/akesis/actions/runs/{ctx.run_id}/attempts/1"
    respx.get(base).respond(
        200,
        json={
            "id": ctx.run_id,
            "run_attempt": 1,
            "head_sha": ctx.commit_sha,
            "repository": {"id": 1001},
            "head_repository": {"id": 1001},
        },
    )
    if logs_status == 302:
        respx.get(f"{base}/logs").respond(302, headers={"location": SIGNED})
    else:
        respx.get(f"{base}/logs").respond(logs_status)

    def download(request: httpx.Request) -> httpx.Response:
        recorded["download_auth"] = request.headers.get("authorization")
        return httpx.Response(200, content=_archive())

    respx.get(re.compile(r"https://results-receiver\.actions\.githubusercontent\.com/.*")).mock(
        side_effect=download
    )
    return recorded


@pytest.mark.asyncio
@respx.mock
async def test_verified_incident_logs_are_extracted_persisted_and_handed_to_gemini(
    private_key: str,
) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    recorded = _mock_github(seeded)

    summary = await _worker(private_key).tick()

    assert summary.counters.get("logs_extracted") == 1
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts, row.log_failure_code) == ("extracted", 1, None)
    assert recorded["scope"] == {
        "repository_ids": [1001],
        "permissions": {"actions": "read", "metadata": "read"},
    }
    assert recorded["download_auth"] is None  # the signed URL never receives the token
    stored = FailureContext.model_validate_json(row.failure_context_json or "")
    assert stored.signal.target_file == "tests/test_calc.py"
    assert (stored.signal.job_name, stored.signal.step_name) == ("test", "Run tests")
    assert stored.raw_log_excerpt == stored.signal.extracted_snippet
    # Provenance is untouched, so the persisted context still verifies for remediation.
    assert stored.provenance == seeded.context.provenance
    await verify_context_provenance(stored)
    prompt = DiagnosticPromptBuilder.build_user_prompt(stored)
    block = prompt[prompt.index("<untrusted_ci_log") :]
    assert "tests/test_calc.py" in block and "SIGNEDSECRET" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "historical",
        "unpersisted",
        "rejected_event",
        "unverified_event",
        "stale",
        "wrong_sha",
    ],
)
async def test_unverified_incident_makes_zero_workflow_log_requests(
    case: str, private_key: str
) -> None:
    seeded = await seed_incident(case)
    pipeline_id = await _only(seeded)
    # A scoped router: any request at all would be recorded, and nothing leaks to other tests.
    with respx.mock(assert_all_called=False) as router:
        route = router.route(host__regex=r".*").respond(500)
        summary = await _worker(private_key).tick()

    assert route.call_count == 0
    assert summary.counters.get("logs_rejected") == 1
    row = await _row(pipeline_id)
    assert row.log_status == "unavailable"
    assert (row.log_failure_code or "").startswith("provenance_")


@pytest.mark.asyncio
@respx.mock
async def test_transient_failure_is_retried_with_backoff_then_exhausted(private_key: str) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    _mock_github(seeded, logs_status=503)
    worker = _worker(private_key, max_attempts=2)

    await worker.tick()
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts, row.log_failure_code) == (
        "pending",
        1,
        "github_error",
    )
    assert row.log_next_attempt_at is not None and row.log_next_attempt_at > datetime.now(UTC)

    for expected_attempts in (2, 2):  # second attempt, then the budget is spent
        async with get_session_factory()() as session:
            await session.execute(
                update(PipelineModel)
                .where(PipelineModel.pipeline_id == pipeline_id)
                .values(log_next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()
        await worker.tick()
        assert (await _row(pipeline_id)).log_attempts == expected_attempts
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_failure_code) == ("unavailable", "log_retrieval_exhausted")


@pytest.mark.asyncio
@respx.mock
async def test_crashed_claim_is_recovered_only_after_its_lease(private_key: str) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    _mock_github(seeded)
    now = datetime.now(UTC)
    async with get_session_factory()() as session:
        async with session.begin():
            claims, _ = await log_jobs.claim_due(
                session, now=now, batch=5, lease_seconds=120, max_attempts=3
            )
    assert claims == [(pipeline_id, 1)]  # a worker claimed it and then crashed

    await _worker(private_key).tick()  # lease still live: not reclaimed
    assert (await _row(pipeline_id)).log_status == "fetching"

    async with get_session_factory()() as session:
        await session.execute(
            update(PipelineModel)
            .where(PipelineModel.pipeline_id == pipeline_id)
            .values(log_next_attempt_at=now - timedelta(seconds=1))
        )
        await session.commit()
    await _worker(private_key).tick()
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts) == ("extracted", 2)  # the reclaim counted


@pytest.mark.asyncio
async def test_unstarted_claim_is_released_and_stale_writes_are_refused() -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    async with get_session_factory()() as session:
        async with session.begin():
            claims, _ = await log_jobs.claim_due(
                session, now=datetime.now(UTC), batch=5, lease_seconds=120, max_attempts=3
            )
            assert claims == [(pipeline_id, 1)]
            stale = await log_jobs.complete(session, pipeline_id, 7, status="extracted")
            assert stale == log_jobs.LEASE_LOST
            assert await log_jobs.release_unstarted(session, pipeline_id, 1)
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts, row.log_next_attempt_at) == ("pending", 0, None)


# Phase 1.12: hard cancellation, lease expiry and concurrent workers.


def _gated_retrieval(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[int], asyncio.Event, asyncio.Event]:
    """Count retrievals; each one signals `started` and waits for `release` before running."""
    calls: list[int] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        started.set()
        await release.wait()
        return await real(*args, **kwargs)

    real = retrieve_failure_signal
    monkeypatch.setattr(webhook_worker, "retrieve_failure_signal", gated)
    return calls, started, release


async def _expire_lease(pipeline_id: str) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            update(PipelineModel)
            .where(PipelineModel.pipeline_id == pipeline_id)
            .values(log_next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()


@pytest.mark.asyncio
@respx.mock
async def test_hard_cancelled_retrieval_keeps_its_claim_until_the_lease_expires(
    private_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    _mock_github(seeded)
    calls, started, _ = _gated_retrieval(monkeypatch)

    task = asyncio.create_task(_worker(private_key).tick())
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts) == ("fetching", 1)
    assert row.log_next_attempt_at is not None and row.log_next_attempt_at > datetime.now(UTC)

    # The lease is live: another worker neither claims the row nor reaches GitHub.
    summary = await _worker(private_key).tick()
    assert len(calls) == 1 and not any(
        k.startswith("logs_") and v for k, v in summary.counters.items()
    )
    assert (await _row(pipeline_id)).log_attempts == 1

    # After the lease, recovery is a new, counted attempt that records the result.
    monkeypatch.setattr(webhook_worker, "retrieve_failure_signal", retrieve_failure_signal)
    await _expire_lease(pipeline_id)
    summary = await _worker(private_key).tick()
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts) == ("extracted", 2)
    assert summary.counters.get("logs_extracted") == 1


@pytest.mark.asyncio
async def test_repeated_cancellation_is_bounded_by_the_attempt_budget(
    private_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    calls, started, _ = _gated_retrieval(monkeypatch)
    worker = _worker(private_key, max_attempts=2)
    for attempt in (1, 2):
        started.clear()
        task = asyncio.create_task(worker.tick())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await _row(pipeline_id)).log_attempts == attempt
        await _expire_lease(pipeline_id)
    summary = await worker.tick()
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_failure_code) == ("unavailable", "log_retrieval_exhausted")
    assert len(calls) == 2 and summary.counters.get("logs_exhausted") == 1


@pytest.mark.asyncio
@respx.mock
async def test_concurrent_workers_retrieve_a_row_once(
    private_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    _mock_github(seeded)
    calls, started, release = _gated_retrieval(monkeypatch)

    first = asyncio.create_task(_worker(private_key).tick())
    await asyncio.wait_for(started.wait(), 5)  # worker A holds a live claim mid-retrieval
    others = await asyncio.gather(*(_worker(private_key).tick() for _ in range(3)))
    release.set()
    summary = await first
    assert len(calls) == 1
    assert summary.counters.get("logs_extracted") == 1
    assert all(o.counters.get("logs_extracted") is None for o in others)
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts) == ("extracted", 1)


@pytest.mark.asyncio
async def test_a_claim_locked_by_another_transaction_is_skipped() -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    async with get_session_factory()() as holder:
        async with holder.begin():  # worker A has selected the row but not yet committed
            held, _ = await log_jobs.claim_due(
                holder, now=datetime.now(UTC), batch=5, lease_seconds=120, max_attempts=3
            )
            assert held == [(pipeline_id, 1)]
            async with get_session_factory()() as other:
                async with other.begin():
                    claimed, _ = await log_jobs.claim_due(
                        other, now=datetime.now(UTC), batch=5, lease_seconds=120, max_attempts=3
                    )
            assert claimed == []
    assert (await _row(pipeline_id)).log_attempts == 1


@pytest.mark.asyncio
@respx.mock
async def test_late_result_after_lease_expiry_is_refused_and_not_counted(
    private_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    _mock_github(seeded)
    calls, started, release = _gated_retrieval(monkeypatch)

    slow = asyncio.create_task(_worker(private_key).tick())  # attempt 1 stalls mid-retrieval
    await asyncio.wait_for(started.wait(), 5)
    await _expire_lease(pipeline_id)
    monkeypatch.setattr(webhook_worker, "retrieve_failure_signal", retrieve_failure_signal)
    recovered = await _worker(private_key).tick()  # attempt 2 reclaims and records
    assert recovered.counters.get("logs_extracted") == 1
    after_recovery = await _row(pipeline_id)

    release.set()
    late = await slow
    assert late.counters.get("logs_extracted") is None
    assert late.counters.get("logs_lease_lost") == 1
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts, row.failure_context_json) == (
        "extracted",
        2,
        after_recovery.failure_context_json,
    )
    assert len(calls) == 1


@pytest.mark.asyncio
@respx.mock
async def test_context_changed_during_retrieval_is_refused_and_not_counted(
    private_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    _mock_github(seeded)
    _, started, release = _gated_retrieval(monkeypatch)

    task = asyncio.create_task(_worker(private_key).tick())
    await asyncio.wait_for(started.wait(), 5)
    changed = seeded.context.model_copy(update={"workflow_name": "changed"}).model_dump_json()
    async with get_session_factory()() as session:
        await session.execute(
            update(PipelineModel)
            .where(PipelineModel.pipeline_id == pipeline_id)
            .values(failure_context_json=changed)
        )
        await session.commit()
    release.set()
    summary = await task
    assert summary.counters.get("logs_extracted") is None
    assert summary.counters.get("logs_context_changed") == 1
    row = await _row(pipeline_id)
    # Still this attempt's claim: retried after the lease, against the current context.
    assert (row.log_status, row.log_attempts, row.failure_context_json) == ("fetching", 1, changed)


# ---- Remediation queue: log completion hands the to the gated orchestrator ------------


class _Orchestrator:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.error = error
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.release.set()

    async def process_failure(self, context: FailureContext) -> None:
        self.calls.append(context.incident_id)
        self.started.set()
        await self.release.wait()
        if self.error is not None:
            raise self.error


def _remediation_worker(orchestrator: Any = None, max_attempts: int = 3) -> RetryWorker:
    config = replace(
        _worker("unused")._config,
        log_retrieval=None,
        approval_execution=ApprovalExecutionConfig(
            max_attempts=max_attempts, deadline_seconds=30.0, lease_seconds=120
        ),
    )
    return RetryWorker(get_session_factory(), config, orchestrator=orchestrator)


async def _remediate(worker: RetryWorker) -> dict[str, int]:
    summary = TickSummary()
    await worker._remediation_stage(None, None, summary)
    return summary.counters


async def _set(pipeline_id: str, **values: Any) -> None:
    async with get_session_factory()() as session:
        await session.execute(
            update(PipelineModel).where(PipelineModel.pipeline_id == pipeline_id).values(**values)
        )
        await session.commit()


async def _queued(**values: Any) -> tuple[Seeded, str]:
    """One `received` pipeline with final logs and a queued job; every other job is parked."""
    seeded = await seed_incident("valid")
    pipeline_id = f"pipe_{seeded.context.incident_id}"
    async with get_session_factory()() as session:
        await session.execute(update(PipelineModel).values(remediation_status=None))
        await session.commit()
    await _set(
        pipeline_id,
        **{
            "status": "received",
            "approval_id": None,
            "log_status": "unavailable",
            "remediation_status": "pending",
            **values,
        },
    )
    return seeded, pipeline_id


def _job(row: PipelineModel) -> tuple[str, str | None, int, str | None]:
    return (
        row.status,
        row.remediation_status,
        row.remediation_attempts,
        row.remediation_failure_code,
    )


@pytest.mark.asyncio
@respx.mock
async def test_log_completion_queues_remediation_in_the_same_write(private_key: str) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    await _set(pipeline_id, status="received")
    _mock_github(seeded)

    await _worker(private_key).tick()

    row = await _row(pipeline_id)
    assert (row.log_status, row.remediation_status) == ("extracted", "pending")
    assert row.remediation_next_attempt_at is not None


@pytest.mark.asyncio
async def test_only_a_final_outcome_of_a_received_pipeline_queues_remediation() -> None:
    for status, outcome, expected in (
        ("received", "pending", None),  # a log retry is not final
        ("received", "unavailable", "pending"),
        ("failed", "unavailable", None),
    ):
        seeded = await seed_incident("valid")
        pipeline_id = await _only(seeded)
        await _set(pipeline_id, status=status, log_status="fetching", log_attempts=1)
        async with get_session_factory()() as session:
            async with session.begin():
                await log_jobs.complete(session, pipeline_id, 1, status=outcome)
        assert (await _row(pipeline_id)).remediation_status == expected, (status, outcome)

    # The exhausted-budget path queues only if an earlier attempt recorded a retry, which
    # happens only after provenance verified.
    for earlier, expected in (("github_error", "pending"), (None, None)):
        seeded = await seed_incident("valid")
        pipeline_id = await _only(seeded)
        await _set(pipeline_id, status="received", log_attempts=3, log_failure_code=earlier)
        async with get_session_factory()() as session:
            async with session.begin():
                await log_jobs.claim_due(
                    session, now=datetime.now(UTC), batch=5, lease_seconds=120, max_attempts=3
                )
        row = await _row(pipeline_id)
        assert row.remediation_status == expected, earlier
        assert (row.status, row.failure_reason) == (
            ("received", None) if earlier else ("failed", "log_retrieval_exhausted")
        )


@pytest.mark.asyncio
async def test_concurrent_workers_claim_a_remediation_once() -> None:
    seeded, pipeline_id = await _queued()
    orchestrator = _Orchestrator()
    orchestrator.release.clear()

    first = asyncio.create_task(_remediate(_remediation_worker(orchestrator)))
    await asyncio.wait_for(orchestrator.started.wait(), 5)
    assert await _remediate(_remediation_worker(orchestrator)) == {}
    orchestrator.release.set()

    assert await first == {"pipeline_remediation_completed": 1}
    assert orchestrator.calls == [seeded.context.incident_id]
    assert _job(await _row(pipeline_id)) == ("received", "completed", 1, None)


@pytest.mark.asyncio
async def test_a_lost_remediation_lease_writes_nothing() -> None:
    _, pipeline_id = await _queued()
    orchestrator = _Orchestrator()
    orchestrator.release.clear()
    slow = asyncio.create_task(_remediate(_remediation_worker(orchestrator)))
    await asyncio.wait_for(orchestrator.started.wait(), 5)
    await _set(pipeline_id, remediation_attempts=2)  # another worker reclaimed the job

    orchestrator.release.set()

    assert await slow == {"pipeline_remediation_lease_lost": 1}
    assert _job(await _row(pipeline_id)) == ("received", "running", 2, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "closed_as"),
    [
        ("diagnosing", "failed"),
        ("validating", "failed"),
        ("awaiting_approval", "awaiting_approval"),  # the card may exist: leave its flow alone
    ],
)
async def test_reclaim_past_received_is_terminal_and_never_reruns(
    status: str, closed_as: str
) -> None:
    _, pipeline_id = await _queued(
        status=status,
        remediation_status="running",
        remediation_attempts=1,
        remediation_next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    orchestrator = _Orchestrator()

    assert await _remediate(_remediation_worker(orchestrator)) == {"pipeline_remediation_failed": 1}

    assert orchestrator.calls == []
    assert _job(await _row(pipeline_id)) == (closed_as, "failed", 2, "remediation_state_unknown")


@pytest.mark.asyncio
async def test_rejected_provenance_and_spent_budget_close_the_pipeline() -> None:
    _, pipeline_id = await _queued()
    orchestrator = _Orchestrator(ProvenanceRejected("no", code="stale"))
    await _remediate(_remediation_worker(orchestrator))
    row = await _row(pipeline_id)
    assert _job(row) == ("failed", "failed", 1, "provenance_stale")

    _, pipeline_id = await _queued(remediation_attempts=3)
    assert await _remediate(_remediation_worker(orchestrator)) == {
        "pipeline_remediation_exhausted": 1
    }
    assert _job(await _row(pipeline_id))[:2] == ("failed", "failed")


@pytest.mark.asyncio
async def test_the_real_hold_parks_the_job_without_side_effects_or_spent_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def forbid(owner: type, name: str) -> None:
        async def refuse(*args: Any, **kwargs: Any) -> None:
            seen.append(f"{owner.__name__}.{name}")
            raise AssertionError("side effect under the hold")

        monkeypatch.setattr(owner, name, refuse)

    forbid(GeminiClient, "generate_structured")
    forbid(CodebaseContextResolver, "resolve_context")
    forbid(ApprovalService, "request_approval")
    forbid(GitMutationService, "create_pull_request")
    forbid(httpx.AsyncClient, "send")
    _, pipeline_id = await _queued()
    worker = _remediation_worker()  # the real, gated RemediationOrchestrator

    assert await _remediate(worker) == {"pipeline_remediation_held": 1}

    row = await _row(pipeline_id)
    assert _job(row) == ("received", "held", 0, "remediation_hold")
    assert row.failure_reason == REMEDIATION_DISABLED_REASON
    assert await _remediate(worker) == {}  # never claimed again on its own

    approvals, pipelines = await requeue_held.requeue([pipeline_id])
    assert (approvals, pipelines) == ([], [pipeline_id])
    row = await _row(pipeline_id)
    assert _job(row) == ("received", "pending", 0, None) and row.failure_reason is None
    assert await _remediate(worker) == {"pipeline_remediation_held": 1}
    assert seen == []


@pytest.mark.asyncio
async def test_the_orchestrator_proceeds_only_from_received() -> None:
    orchestrator = RemediationOrchestrator(context_resolver=cast(Any, None))
    seeded, pipeline_id = await _queued(status="diagnosing")

    record = await orchestrator._process_failure_unchecked(seeded.context)
    assert record.status == PipelineStatus.DIAGNOSING

    await _set(pipeline_id, status="received")
    record = await orchestrator._process_failure_unchecked(seeded.context)
    # It proceeded on the existing row (and stopped at the absent resolver), no second pipeline.
    assert (record.pipeline_id, record.status) == (pipeline_id, PipelineStatus.FAILED)


@pytest.mark.asyncio
async def test_provenance_rejected_rows_are_never_queued() -> None:
    seeded = await seed_incident("stale")
    pipeline_id = await _only(seeded)
    await _set(pipeline_id, status="received")
    with respx.mock(assert_all_called=False):
        await _worker("unused").tick()
    row = await _row(pipeline_id)
    assert row.log_failure_code == "provenance_stale" and row.remediation_status is None
    assert (row.status, row.failure_reason) == ("failed", "provenance_stale")

    for code in ("provenance_mismatch", "run_mismatch"):
        await _set(
            pipeline_id,
            status="received",
            failure_reason=None,
            log_status="fetching",
            log_attempts=1,
        )
        async with get_session_factory()() as session:
            async with session.begin():
                await log_jobs.complete(session, pipeline_id, 1, status="unavailable", code=code)
        row = await _row(pipeline_id)
        assert (row.status, row.failure_reason, row.remediation_status) == ("failed", code, None)

    # A later status is never touched.
    await _set(
        pipeline_id,
        status="awaiting_approval",
        failure_reason=None,
        log_status="fetching",
        log_attempts=1,
    )
    async with get_session_factory()() as session:
        async with session.begin():
            await log_jobs.complete(
                session, pipeline_id, 1, status="unavailable", code="provenance_stale"
            )
    row = await _row(pipeline_id)
    assert (row.status, row.failure_reason) == ("awaiting_approval", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("job", ["held", "failed", "completed"])
async def test_a_log_reset_never_requeues_an_existing_job(job: str) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)
    await _set(
        pipeline_id,
        status="received",
        remediation_status=job,
        log_status="fetching",
        log_attempts=1,
    )
    async with get_session_factory()() as session:
        async with session.begin():
            await log_jobs.complete(session, pipeline_id, 1, status="extracted")
    assert (await _row(pipeline_id)).remediation_status == job


@pytest.mark.asyncio
async def test_approved_work_runs_first_and_one_remediation_per_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    def record(name: str) -> None:
        async def stage(*args: Any) -> None:
            order.append(name)

        monkeypatch.setattr(RetryWorker, name, stage)

    _, first = await _queued()
    other = await seed_incident("valid")
    second = f"pipe_{other.context.incident_id}"
    await _set(second, status="received", remediation_status="pending")
    orchestrator = _Orchestrator()
    worker = _remediation_worker(orchestrator)
    assert await _remediate(worker) == {"pipeline_remediation_completed": 1}
    assert len(orchestrator.calls) == 1
    statuses = {(await _row(first)).remediation_status, (await _row(second)).remediation_status}
    assert statuses == {"completed", "pending"}

    record("_approval_stage")
    record("_remediation_stage")
    await worker.tick()
    assert order == ["_approval_stage", "_remediation_stage"]


@pytest.mark.asyncio
async def test_deadline_is_terminal_and_keeps_its_cause() -> None:
    _, pipeline_id = await _queued()

    class Slow:
        async def process_failure(self, context: FailureContext) -> None:
            await _set(pipeline_id, status="diagnosing")  # cut off mid-orchestration
            await asyncio.sleep(30)

    worker = _remediation_worker(Slow())
    worker._config = replace(
        worker._config,
        approval_execution=ApprovalExecutionConfig(
            max_attempts=3, deadline_seconds=0.5, lease_seconds=120
        ),
    )
    assert await _remediate(worker) == {"pipeline_remediation_failed": 1}
    row = await _row(pipeline_id)
    assert _job(row) == ("failed", "failed", 1, "remediation_deadline_exceeded")
    assert row.failure_reason == "Remediation failed: remediation_deadline_exceeded"


@pytest.mark.asyncio
async def test_unexpected_error_is_retried_with_backoff() -> None:
    _, pipeline_id = await _queued()
    worker = _remediation_worker(_Orchestrator(RuntimeError("secret detail")))
    assert await _remediate(worker) == {"pipeline_remediation_retry": 1}
    row = await _row(pipeline_id)
    assert _job(row) == ("received", "pending", 1, "remediation_error")
    assert row.remediation_next_attempt_at is not None
    assert row.remediation_next_attempt_at > datetime.now(UTC)
    assert await _remediate(worker) == {}  # not due yet


@pytest.mark.asyncio
async def test_unavailable_provenance_is_retried_not_closed() -> None:
    _, pipeline_id = await _queued()
    worker = _remediation_worker(_Orchestrator(ProvenanceRejected("db", code="unavailable")))
    assert await _remediate(worker) == {"pipeline_remediation_retry": 1}
    row = await _row(pipeline_id)
    assert _job(row) == ("received", "pending", 1, "provenance_unavailable")


@pytest.mark.asyncio
async def test_unavailable_provenance_check_leaves_the_log_claim_open(
    private_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = await seed_incident("valid")
    pipeline_id = await _only(seeded)

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        raise ProvenanceRejected("db", code="unavailable")

    monkeypatch.setattr("src.packages.shared.webhook_worker.verify_context_provenance", unavailable)
    summary = await _worker(private_key).tick()

    assert summary.counters.get("logs_provenance_unavailable") == 1
    row = await _row(pipeline_id)
    assert (row.log_status, row.log_attempts, row.failure_reason) == ("fetching", 1, None)


@pytest.mark.asyncio
async def test_malformed_persisted_context_is_terminal() -> None:
    _, pipeline_id = await _queued(failure_context_json="{}")
    orchestrator = _Orchestrator()
    await _remediate(_remediation_worker(orchestrator))
    assert orchestrator.calls == []
    assert _job(await _row(pipeline_id)) == ("failed", "failed", 1, "malformed_context")


@pytest.mark.asyncio
async def test_a_second_connection_skips_a_locked_claim() -> None:
    _, first = await _queued()
    other = await seed_incident("valid")
    second = f"pipe_{other.context.incident_id}"

    async def claim(session: Any) -> Any:
        claimed, _ = await remediation_jobs.claim_due(
            session, now=datetime.now(UTC), lease_seconds=120, max_attempts=3
        )
        return claimed

    async with get_session_factory()() as holder:
        async with holder.begin():  # the row stays locked until this block commits
            assert await claim(holder) == (first, 1)
            async with get_session_factory()() as contender:
                async with contender.begin():
                    assert await asyncio.wait_for(claim(contender), 5) is None
            await _set(second, status="received", remediation_status="pending")
            async with get_session_factory()() as contender:
                async with contender.begin():
                    assert await asyncio.wait_for(claim(contender), 5) == (second, 1)


@pytest.mark.asyncio
async def test_a_hold_after_a_lost_lease_writes_nothing() -> None:
    _, pipeline_id = await _queued(remediation_status="running", remediation_attempts=2)
    async with get_session_factory()() as session:
        async with session.begin():
            result = await remediation_jobs.hold(session, pipeline_id, 1, reason="held")
    assert result == remediation_jobs.LEASE_LOST
    row = await _row(pipeline_id)
    assert _job(row) == ("received", "running", 2, None) and row.failure_reason is None
