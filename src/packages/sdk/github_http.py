"""The only place that builds an HTTP client for the GitHub API (ADR-0013 §5).

An installation client re-reads the installation's mapping immediately before every request,
including the ones that mint its token. A mapping row exists exactly while a link generation is
open, so a request that starts after an unlink commits is refused. A request already authorized
may finish; whatever persists its result must check again.
"""

from collections.abc import Callable

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.packages.database.models import GitHubInstallationModel
from src.packages.database.session import get_session_factory
from src.packages.sdk.github_app_auth import GitHubAppAuthenticationError

GITHUB_API = "https://api.github.com"


class InstallationInactive(GitHubAppAuthenticationError):
    """The guard refused the request. Callers already handle authentication failures."""


def installation_client(
    installation_id: int,
    *,
    link_id: str | None = None,
    sessions: Callable[[], AsyncSession] | None = None,
    base_url: str = GITHUB_API,
    timeout: float = 30.0,
) -> httpx.AsyncClient:
    """A client for work on behalf of a linked installation.

    Pass `link_id` when the work belongs to one generation, so a relink does not revive it.
    """

    async def guard(request: httpx.Request) -> None:
        try:
            async with (sessions or get_session_factory())() as db:
                row = (
                    await db.execute(
                        select(
                            GitHubInstallationModel.link_id, GitHubInstallationModel.suspended_at
                        ).where(GitHubInstallationModel.installation_id == installation_id)
                    )
                ).first()
        except Exception:
            raise InstallationInactive(
                "Installation state could not be read",
                code="installation_guard_unavailable",
                retryable=True,
            ) from None
        if row is None or (link_id is not None and row.link_id != link_id):
            raise InstallationInactive("Installation is not linked", code="installation_unlinked")
        if row.suspended_at is not None:
            raise InstallationInactive("Installation is suspended", code="installation_suspended")

    return httpx.AsyncClient(base_url=base_url, timeout=timeout, event_hooks={"request": [guard]})


def account_client(*, base_url: str = GITHUB_API, timeout: float = 15.0) -> httpx.AsyncClient:
    """Unguarded, for calls made before any installation generation exists: sign-in, and the
    link flow that verifies an installation with the user's and the App's own authority."""
    return httpx.AsyncClient(base_url=base_url, timeout=timeout)
