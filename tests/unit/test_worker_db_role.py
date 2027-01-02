"""The akesis_worker privilege matrix and the worker's startup role check (no database)."""

from typing import Any

import pytest

from src.apps.worker import __main__ as worker
from src.packages.database.models import Base
from src.packages.shared.config import settings

# Every table needs a decision here. UPDATE is only ever column-level (UPDATE_COLUMNS).
EXPECTED: dict[str, set[str]] = {
    "webhook_events": {"SELECT"},
    "pipelines": {"SELECT", "INSERT"},
    "approvals": {"SELECT", "INSERT"},
    "mutations": {"SELECT", "INSERT"},
    "workspace_memberships": {"SELECT"},
    "github_installations": {"SELECT"},
    "users": set(),
    "auth_sessions": set(),
    "oauth_login_attempts": set(),
    "workspaces": set(),
    "workspace_invitations": set(),
    "workspace_repositories": set(),
    "installation_link_generations": {"SELECT"},
    "workflow_runs": set(),
    "webhook_replays": set(),
    "installation_state_events": set(),
    "installation_refresh_jobs": set(),
}
UPDATE_COLUMNS: dict[str, set[str]] = {
    "webhook_events": {
        "status",
        "attempt_count",
        "next_retry_at",
        "failure_code",
        "last_error_code",
        "action",
        "semantic_key",
        "pipeline_id",
        "verified_at",
        "processed_at",
        "updated_at",
    },
    "pipelines": {
        "status",
        "failure_reason",
        "mutation_id",
        "pr_number",
        "pr_url",
        "log_status",
        "log_attempts",
        "log_next_attempt_at",
        "log_failure_code",
        "failure_context_json",
        "remediation_status",
        "remediation_attempts",
        "remediation_next_attempt_at",
        "remediation_failure_code",
        "updated_at",
    },
    "approvals": {
        "execution_status",
        "execution_attempts",
        "execution_next_attempt_at",
        "execution_failure_code",
        "updated_at",
    },
    "mutations": {
        "status",
        "resulting_commit_sha",
        "validation_status",
        "pr_number",
        "pr_url",
        "failure_reason",
        "updated_at",
    },
}


def test_every_table_has_a_worker_privilege_decision() -> None:
    assert set(Base.metadata.tables) == set(EXPECTED)


class _Session:
    def __init__(self, acceptable: bool) -> None:
        self.acceptable = acceptable

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def scalar(self, statement: Any) -> bool:
        return self.acceptable


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["production", "prod", "staging"])
async def test_deployed_worker_refuses_an_unacceptable_role(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    monkeypatch.setattr(settings, "environment", environment)
    with pytest.raises(SystemExit, match="akesis_worker"):
        await worker.require_unprivileged_db_role(lambda: _Session(False))  # type: ignore[arg-type]
    await worker.require_unprivileged_db_role(lambda: _Session(True))  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["development", "test"])
async def test_role_check_is_skipped_locally(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    monkeypatch.setattr(settings, "environment", environment)
    await worker.require_unprivileged_db_role(None)  # type: ignore[arg-type]  # never touched
