"""ADR-0013 §5: every installation-scoped GitHub request is guarded by a database read."""

import uuid
from pathlib import Path

import pytest
import respx
from sqlalchemy import text

from src.packages.database.session import get_session_factory
from src.packages.sdk.github_http import InstallationInactive, installation_client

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


def test_only_the_guarded_module_builds_github_clients() -> None:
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
