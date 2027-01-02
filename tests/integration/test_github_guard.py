"""ADR-0013 §5: every installation-scoped GitHub request is guarded by a database read."""

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import respx
from fastapi import HTTPException
from sqlalchemy import text

from src.apps.api import workspaces
from src.packages.database.session import get_session_factory
from src.packages.sdk.github_app_auth import GitHubAppAuth
from src.packages.sdk.github_http import InstallationInactive, installation_client
from src.packages.shared import workspace_service
from src.packages.shared.mutation_service import GitMutationService
from src.packages.shared.source_snapshot import SnapshotService

pytestmark = pytest.mark.asyncio


async def link_installation() -> int:
    """A linked installation, as the console would leave it."""
    uid = uuid.uuid4().hex[:12]
    installation_id = uuid.uuid4().int % (2**40) + 1
    async with get_session_factory()() as db:
        await db.execute(
            text(
                "INSERT INTO users (user_id, github_user_id, github_login, created_at, updated_at) "
                "VALUES (:u, :g, :u, now(), now())"
            ),
            {"u": f"usr_{uid}", "g": installation_id},
        )
        await db.execute(
            text(
                "INSERT INTO workspaces (workspace_id, kind, name, slug, created_by, created_at, "
                "updated_at) VALUES (:w, 'team', :w, :w, :u, now(), now())"
            ),
            {"w": f"ws_{uid}", "u": f"usr_{uid}"},
        )
        await db.execute(
            text(
                "INSERT INTO github_installations (installation_id, workspace_id, account_id, "
                "account_login, account_type, linked_by, linked_at) "
                "VALUES (:i, :w, 1, 'acme', 'Organization', :u, now())"
            ),
            {"i": installation_id, "w": f"ws_{uid}", "u": f"usr_{uid}"},
        )
        await db.commit()
    return installation_id


async def run_sql(statement: str, **params: object) -> None:
    async with get_session_factory()() as db:
        await db.execute(text(statement), params)
        await db.commit()


async def get(installation_id: int) -> None:
    async with installation_client(installation_id) as client:
        await client.get("/installation/repositories")


async def denied(installation_id: int) -> str:
    with respx.mock(assert_all_called=False) as router:
        route = router.route(host="api.github.com").respond(200)
        with pytest.raises(InstallationInactive) as refused:
            await get(installation_id)
        assert route.call_count == 0
    assert refused.value.retryable is False
    return refused.value.code


@respx.mock
async def test_a_linked_installation_may_call_github() -> None:
    installation_id = await link_installation()
    route = respx.get("https://api.github.com/installation/repositories").respond(200)
    await get(installation_id)
    assert route.call_count == 1


async def test_an_unlinked_installation_makes_no_request() -> None:
    assert await denied(987_654_321) == "installation_unlinked"


async def test_a_suspended_installation_makes_no_request() -> None:
    installation_id = await link_installation()
    await run_sql(
        "UPDATE github_installations SET suspended_at = now(), suspension_source = 'refresh' "
        "WHERE installation_id = :i",
        i=installation_id,
    )
    assert await denied(installation_id) == "installation_suspended"


@respx.mock
async def test_the_guard_runs_before_every_request_not_once_per_client() -> None:
    installation_id = await link_installation()
    route = respx.get("https://api.github.com/installation/repositories").respond(200)
    async with installation_client(installation_id) as client:
        await client.get("/installation/repositories")
        await run_sql(
            "DELETE FROM github_installations WHERE installation_id = :i", i=installation_id
        )
        with pytest.raises(InstallationInactive):
            await client.get("/installation/repositories")
    assert route.call_count == 1


async def test_a_relink_does_not_revive_work_bound_to_the_old_generation() -> None:
    installation_id = await link_installation()
    with pytest.raises(InstallationInactive) as refused:
        async with installation_client(installation_id, link_id="lnk_previous") as client:
            await client.get("/installation/repositories")
    assert refused.value.code == "installation_unlinked"


async def test_a_failed_guard_read_denies_and_is_retryable() -> None:
    def broken() -> None:
        raise OSError("connection refused")

    with respx.mock(assert_all_called=False) as router:
        route = router.route(host="api.github.com").respond(200)
        with pytest.raises(InstallationInactive) as refused:
            async with installation_client(1, sessions=broken) as client:  # type: ignore[arg-type]
                await client.get("/installation/repositories")
        assert route.call_count == 0
    assert (refused.value.code, refused.value.retryable) == ("installation_guard_unavailable", True)


async def test_only_the_guarded_module_builds_github_clients() -> None:
    """Census: every other `httpx.AsyncClient(` talks to a host that is not the GitHub API."""
    elsewhere = {
        "packages/sdk/github_http.py",
        "packages/sdk/llm_client.py",
        "packages/sdk/slack_client.py",
        "packages/sdk/github_actions_logs.py",  # signed log download host, without credentials
        "packages/sdk/remote_sandbox_runner.py",  # the local validation executor
    }
    src = Path(__file__).parents[2] / "src"
    found = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "httpx.AsyncClient(" in path.read_text()
    }
    assert found == elsewhere


async def test_sync_holds_no_transaction_while_calling_github(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard needs a connection of its own; holding one meanwhile exhausts the pool."""
    installation_id = await link_installation()
    held: list[bool] = []
    async with get_session_factory()() as db:
        workspace_id = await db.scalar(
            text("SELECT workspace_id FROM github_installations WHERE installation_id = :i"),
            {"i": installation_id},
        )
        await db.commit()

        async def listing(*args: object, **kwargs: object) -> list[dict[str, object]]:
            held.append(db.in_transaction())
            return []

        monkeypatch.setattr(workspaces, "_repositories", listing)
        scope = SimpleNamespace(role="owner", workspace_id=workspace_id)
        with pytest.raises(HTTPException):  # an empty listing is refused afterwards
            await workspaces.sync_installation(installation_id, None, scope, db)  # type: ignore[arg-type]
    assert held == [False]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("installation_unlinked", 404),
        ("installation_suspended", 409),
        ("installation_guard_unavailable", 503),
    ],
)
async def test_a_refusal_while_listing_repositories_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch, code: str, status: int
) -> None:
    async def refuse(*args: object) -> None:
        raise InstallationInactive("refused", code=code)

    async def mint(self: object, *args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(token="t")

    monkeypatch.setattr(GitHubAppAuth, "installation_token", mint)
    monkeypatch.setattr(workspace_service, "installation_repositories", refuse)
    app_settings = SimpleNamespace(github_app_id=1, github_app_private_key="key")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=app_settings)))
    with pytest.raises(HTTPException) as failed:
        await workspaces._repositories(request, 5, linked=True)  # type: ignore[arg-type]
    assert failed.value.status_code == status


@pytest.mark.parametrize("service", [GitMutationService, SnapshotService])
async def test_the_default_clients_of_repository_work_are_guarded(service: type) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.route(host="api.github.com").respond(200)
        async with service()._client(987_654_321) as client:
            with pytest.raises(InstallationInactive):
                await client.get("/repositories/1")


async def test_only_sign_in_and_the_link_flow_use_the_unguarded_client() -> None:
    src = Path(__file__).parents[2] / "src"
    users = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "account_client(" in path.read_text()
    }
    assert users == {"packages/sdk/github_http.py", "apps/api/auth.py", "apps/api/workspaces.py"}
