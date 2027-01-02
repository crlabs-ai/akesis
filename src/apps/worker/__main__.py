"""Entry point: ``python -m src.apps.worker``.

Runs the durable retry worker until SIGTERM or SIGINT. The worker finishes the deliveries it has
already claimed, then exits without claiming more. It shares PostgreSQL with the API and keeps no
state in memory that a restart would lose.
"""

import asyncio
import signal

from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.packages.database.session import get_session_factory
from src.packages.shared.config import settings
from src.packages.shared.logging import configure_logging, get_logger
from src.packages.shared.webhook_worker import (
    ApprovalExecutionConfig,
    HeartbeatFile,
    LogRetrievalConfig,
    RetryWorker,
    WorkerConfig,
)
from src.packages.shared.workflow_logs import LogLimits

logger = get_logger("akesis.worker")


def build_config() -> WorkerConfig:
    return WorkerConfig(
        poll_seconds=settings.worker_poll_seconds,
        batch_size=settings.worker_batch_size,
        max_attempts=settings.webhook_retry_max_attempts,
        base_delay_seconds=settings.webhook_retry_base_delay_seconds,
        max_delay_seconds=settings.webhook_retry_max_delay_seconds,
        provider_ceiling_seconds=settings.webhook_retry_provider_delay_ceiling_seconds,
        db_backoff_max_seconds=settings.worker_db_backoff_max_seconds,
        verification_deadline_seconds=settings.webhook_verification_deadline_seconds,
        github_api_url=settings.github_api_url,
        github_app_id=settings.github_app_id,
        github_app_private_key=settings.github_app_private_key,
        log_retrieval=LogRetrievalConfig(
            max_attempts=settings.log_retrieval_max_attempts,
            deadline_seconds=settings.log_retrieval_deadline_seconds,
            lease_seconds=settings.log_retrieval_lease_seconds,
            limits=LogLimits.from_settings(),
        ),
        # Phase 1.14c: Slack-approved remediation runs here, behind the remediation hold.
        approval_execution=ApprovalExecutionConfig(
            max_attempts=settings.remediation_max_attempts,
            deadline_seconds=settings.remediation_deadline_seconds,
            lease_seconds=settings.remediation_lease_seconds,
        ),
    )


def require_worker_role() -> None:
    """In production the worker must load worker-role settings (executor caller, no API keys)."""
    if settings.environment.lower() in ("production", "prod") and settings.service_role != "worker":
        raise SystemExit("akesis-worker: SERVICE_ROLE=worker is required in production")


async def require_unprivileged_db_role(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Outside development and test, refuse any database login but an unprivileged akesis_worker."""
    if settings.environment.lower() in ("development", "test"):
        return
    async with sessions() as session:
        acceptable = await session.scalar(
            # session_user is the login: current_user alone is what `role=...` or SET ROLE
            # claims, and RESET ROLE would give the login's privileges back.
            text(
                "SELECT session_user = 'akesis_worker' AND current_user = 'akesis_worker' "
                "AND NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = session_user "
                "AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls)) "
                "AND NOT EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r "
                "ON r.oid = m.member WHERE r.rolname = session_user) "
                "AND NOT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = 'public' "
                "AND pg_has_role(session_user, tableowner, 'MEMBER'))"
            )
        )
    if not acceptable:
        raise SystemExit("akesis-worker: DATABASE_URL must use the unprivileged akesis_worker role")


async def run() -> None:
    require_worker_role()
    configure_logging(settings.log_level)
    try:
        await require_unprivileged_db_role(get_session_factory())
    except (OperationalError, InterfaceError, OSError) as error:
        # Driver messages are never logged; the supervisor restarts the worker.
        raise SystemExit(f"akesis-worker: database unavailable ({type(error).__name__})") from None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    heartbeat = HeartbeatFile(settings.worker_heartbeat_path)
    worker = RetryWorker(get_session_factory(), build_config())
    logger.info("webhook_worker_started", poll_seconds=settings.worker_poll_seconds)
    await worker.run_forever(stop, heartbeat.write)
    logger.info("webhook_worker_stopped")


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
