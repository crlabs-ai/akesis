"""Durable claims for workflow-log retrieval on pipelines (Phase 1.10).

States: pending -> fetching -> extracted | unavailable. While fetching, ``log_next_attempt_at`` is
the claim lease: a crashed worker's claim is reclaimed after it expires, and that counts as an
attempt. Every completion is guarded by (status, attempt), so a superseded worker cannot overwrite a
newer outcome.
"""

from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.packages.database.models import PipelineModel
from src.packages.database.remediation_jobs import PENDING as REMEDIATION_PENDING
from src.packages.shared.models import PipelineStatus

PENDING, FETCHING, EXTRACTED, UNAVAILABLE = "pending", "fetching", "extracted", "unavailable"
# Results of `complete`.
RECORDED, LEASE_LOST, CONTEXT_CHANGED = "recorded", "lease_lost", "context_changed"


def _queue_remediation(now: object, *verified: ColumnElement[bool]) -> dict[str, object]:
    """A final log outcome queues remediation, in the same UPDATE. Only a `received` pipeline
    that was never queued: a held or failed job can never return to pending from here."""
    queue = and_(
        PipelineModel.status == PipelineStatus.RECEIVED.value,
        PipelineModel.remediation_status.is_(None),
        *verified,
    )
    return {
        "remediation_status": case(
            (queue, REMEDIATION_PENDING), else_=PipelineModel.remediation_status
        ),
        "remediation_next_attempt_at": case(
            (queue, now), else_=PipelineModel.remediation_next_attempt_at
        ),
    }


def _close_unqueued(code: str, *declined: ColumnElement[bool]) -> dict[str, object]:
    """A `received` pipeline that will never be queued is marked failed in the same UPDATE, so it
    does not look like it is still running."""
    close = and_(
        PipelineModel.status == PipelineStatus.RECEIVED.value,
        PipelineModel.remediation_status.is_(None),
        *declined,
    )
    return {
        "status": case((close, PipelineStatus.FAILED.value), else_=PipelineModel.status),
        "failure_reason": case((close, code), else_=PipelineModel.failure_reason),
    }


def _provenance_rejected(code: str | None) -> bool:
    """`run_mismatch` is GitHub contradicting the verified run attempt."""
    return code is not None and (code.startswith("provenance_") or code == "run_mismatch")


async def claim_due(
    session: AsyncSession, *, now: datetime, batch: int, lease_seconds: int, max_attempts: int
) -> tuple[list[tuple[str, int]], int]:
    """Claim due pipelines. Returns (claims as (pipeline_id, attempt), number exhausted)."""
    rows = (
        await session.execute(
            select(PipelineModel.pipeline_id, PipelineModel.log_attempts)
            .where(
                PipelineModel.log_status.in_((PENDING, FETCHING)),
                or_(
                    PipelineModel.log_next_attempt_at.is_(None),
                    PipelineModel.log_next_attempt_at <= now,
                ),
            )
            .order_by(PipelineModel.created_at)
            .limit(batch)
            .with_for_update(skip_locked=True)
        )
    ).all()
    claims: list[tuple[str, int]] = []
    exhausted = 0
    for pipeline_id, attempts in rows:
        if attempts >= max_attempts:
            await session.execute(
                update(PipelineModel)
                .where(PipelineModel.pipeline_id == pipeline_id)
                .values(
                    log_status=UNAVAILABLE,
                    log_next_attempt_at=None,
                    log_failure_code="log_retrieval_exhausted",
                    # A recorded retry proves an earlier attempt passed the provenance check.
                    **_queue_remediation(now, PipelineModel.log_failure_code.is_not(None)),
                    **_close_unqueued(
                        "log_retrieval_exhausted", PipelineModel.log_failure_code.is_(None)
                    ),
                )
            )
            exhausted += 1
            continue
        await session.execute(
            update(PipelineModel)
            .where(PipelineModel.pipeline_id == pipeline_id)
            .values(
                log_status=FETCHING,
                log_attempts=attempts + 1,
                log_next_attempt_at=now + timedelta(seconds=lease_seconds),
            )
        )
        claims.append((pipeline_id, attempts + 1))
    return claims, exhausted


async def complete(
    session: AsyncSession,
    pipeline_id: str,
    attempt: int,
    *,
    status: str,
    code: str | None = None,
    failure_context_json: str | None = None,
    next_attempt_at: datetime | None = None,
    expected_context_json: str | None = None,
) -> str:
    """Record one claimed attempt's outcome: RECORDED, LEASE_LOST or CONTEXT_CHANGED.

    LEASE_LOST: the row is no longer this attempt's claim (reclaimed after the lease, exhausted, or
    finished), so nothing is written. CONTEXT_CHANGED: the claim is still this attempt's, but the
    stored context is no longer the one the worker read, so a concurrent change to the incident is
    never overwritten; the claim is left as it is, its lease expires and the row is retried as a
    new attempt against the current context.
    """
    values: dict[str, object] = {
        "log_status": status,
        "log_failure_code": code,
        "log_next_attempt_at": next_attempt_at,
    }
    if failure_context_json is not None:
        values["failure_context_json"] = failure_context_json
    if code is not None and _provenance_rejected(code):
        if status == UNAVAILABLE:
            values.update(_close_unqueued(code))
    elif status in (EXTRACTED, UNAVAILABLE):
        values.update(_queue_remediation(func.now()))
    claim = [
        PipelineModel.pipeline_id == pipeline_id,
        PipelineModel.log_status == FETCHING,
        PipelineModel.log_attempts == attempt,
    ]
    guards = list(claim)
    if failure_context_json is not None:
        guards.append(PipelineModel.failure_context_json == expected_context_json)
    result = await session.execute(update(PipelineModel).where(*guards).values(**values))
    if getattr(result, "rowcount", 0):
        return RECORDED
    # Refused. Only the reason is read here; the row is not changed. If the claim is still this
    # attempt's, the context guard refused the write. A reclaim between the two statements
    # reports LEASE_LOST, which is then also true.
    still_claimed = await session.scalar(select(func.count()).where(*claim))
    return CONTEXT_CHANGED if still_claimed else LEASE_LOST


async def release_unstarted(session: AsyncSession, pipeline_id: str, attempt: int) -> bool:
    """Return a claim that was never started, without consuming its attempt."""
    result = await session.execute(
        update(PipelineModel)
        .where(
            PipelineModel.pipeline_id == pipeline_id,
            PipelineModel.log_status == FETCHING,
            PipelineModel.log_attempts == attempt,
        )
        .values(log_status=PENDING, log_attempts=attempt - 1, log_next_attempt_at=None)
    )
    return bool(getattr(result, "rowcount", 0))
