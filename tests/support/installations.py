"""A linked installation for tests whose code calls GitHub: the guard refuses any other."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.packages.database.models import GitHubInstallationModel
from src.packages.database.session import get_session_factory
from tests.support.tenancy import link_installation, seed_team, seed_user


async def ensure_linked(
    installation_id: int, sessions: async_sessionmaker[AsyncSession] | None = None
) -> None:
    """Link the installation to a fresh team workspace, unless it is already linked."""
    async with (sessions or get_session_factory())() as db:
        linked = await db.scalar(
            select(GitHubInstallationModel.installation_id).where(
                GitHubInstallationModel.installation_id == installation_id
            )
        )
        if linked is None:
            # Installation IDs double as user IDs here, which keeps them unique across runs.
            owner = await seed_user(db, installation_id * 1000 + 7)
            await link_installation(db, await seed_team(db, owner), installation_id, owner.user_id)
