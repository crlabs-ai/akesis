"""Durable remediation claims on pipelines. Mirrors `approval_jobs`.

States: pending -> running -> completed | failed, and held. `log_jobs` queues a `received`
pipeline when its log outcome becomes final. While running, remediation_next_attempt_at is the
claim lease; a reclaim after it counts as an attempt. Every write after a claim is guarded by
(status, attempt), so a superseded worker writes nothing.

`held`: the remediation hold refused the attempt. The attempt is refunded, the pipeline stays
`received` with the hold reason recorded, and the row is never claimed again until an operator runs
`requeue_held`.
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.packages.database.models import PipelineModel
from src.packages.shared.models import PipelineStatus

PENDING, RUNNING, COMPLETED, FAILED, HELD = "pending", "running", "completed", "failed", "held"
RECORDED, LEASE_LOST = "recorded", "lease_lost"
HOLD_CODE = "remediation_hold"
# Pipeline states that only a live remediation can move on from. A terminal job failure closes
# them; a pipeline already awaiting approval (or later) is left for its approval flow.
_UNFINISHED = tuple(
    status.value
    for status in (
        PipelineStatus.RECEIVED,
        PipelineStatus.DIAGNOSING,
        PipelineStatus.PROPOSING,
        PipelineStatus.VALIDATING,
    )
)


def _failed_values(code: str) -> dict[str, Any]:
    unfinished = PipelineModel.status.in_(_UNFINISHED)
    return {
        "remediation_status": FAILED,
        "remediation_failure_code": code,
        "remediation_next_attempt_at": None,
        "status": case((unfinished, PipelineStatus.FAILED.value), else_=PipelineModel.status),
        "failure_reason": case(
            (unfinished, f"Remediation failed: {code}"), else_=PipelineModel.failure_reason
        ),
    }


async def claim_due(
    session: AsyncSession, *, now: datetime, lease_seconds: int, max_attempts: int
) -> tuple[tuple[str, int] | None, int]:
    """Claim at most one due job. Returns ((pipeline_id, attempt) or None, number exhausted)."""
    row = (
        await session.execute(
            select(PipelineModel.pipeline_id, PipelineModel.remediation_attempts)
            .where(
                PipelineModel.remediation_status.in_((PENDING, RUNNING)),
                or_(
                    PipelineModel.remediation_next_attempt_at.is_(None),
                    PipelineModel.remediation_next_attempt_at <= now,
                ),
            )
            .order_by(PipelineModel.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).first()
    if row is None:
        return None, 0
    pipeline_id, attempts = row
    target = update(PipelineModel).where(PipelineModel.pipeline_id == pipeline_id)
    if attempts >= max_attempts:
        await session.execute(target.values(**_failed_values("remediation_retries_exhausted")))
        return None, 1
    await session.execute(
        target.values(
            remediation_status=RUNNING,
            remediation_attempts=attempts + 1,
            remediation_next_attempt_at=now + timedelta(seconds=lease_seconds),
        )
    )
    return (pipeline_id, attempts + 1), 0


def _claim(pipeline_id: str, attempt: int) -> list[ColumnElement[bool]]:
    return [
        PipelineModel.pipeline_id == pipeline_id,
        PipelineModel.remediation_status == RUNNING,
        PipelineModel.remediation_attempts == attempt,
    ]


async def _write(
    session: AsyncSession, pipeline_id: str, attempt: int, values: dict[str, Any]
) -> str:
    result = await session.execute(
        update(PipelineModel).where(*_claim(pipeline_id, attempt)).values(**values)
    )
    return RECORDED if getattr(result, "rowcount", 0) else LEASE_LOST


async def complete(
    session: AsyncSession,
    pipeline_id: str,
    attempt: int,
    *,
    status: str,
    code: str | None = None,
    next_attempt_at: datetime | None = None,
) -> str:
    """Record one claimed attempt's outcome: RECORDED, or LEASE_LOST if the claim is not ours."""
    if status == FAILED:
        return await _write(session, pipeline_id, attempt, _failed_values(code or "unknown"))
    return await _write(
        session,
        pipeline_id,
        attempt,
        {
            "remediation_status": status,
            "remediation_failure_code": code,
            "remediation_next_attempt_at": next_attempt_at,
        },
    )


async def hold(session: AsyncSession, pipeline_id: str, attempt: int, *, reason: str) -> str:
    """The hold refused this attempt: park the job and refund the attempt (nothing ran)."""
    return await _write(
        session,
        pipeline_id,
        attempt,
        {
            "remediation_status": HELD,
            "remediation_attempts": attempt - 1,
            "remediation_next_attempt_at": None,
            "remediation_failure_code": HOLD_CODE,
            "failure_reason": reason,
        },
    )


async def requeue_held(session: AsyncSession, pipeline_ids: list[str] | None = None) -> list[str]:
    """Operator action: move held jobs back to pending. Returns exactly those pipeline IDs."""
    guards = [PipelineModel.remediation_status == HELD]
    if pipeline_ids is not None:
        guards.append(PipelineModel.pipeline_id.in_(pipeline_ids))
    result = await session.execute(
        update(PipelineModel)
        .where(*guards)
        .values(
            remediation_status=PENDING,
            remediation_next_attempt_at=None,
            remediation_failure_code=None,
            failure_reason=None,
        )
        .returning(PipelineModel.pipeline_id)
    )
    return sorted(result.scalars().all())
