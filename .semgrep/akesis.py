# Fixtures for `semgrep --test .semgrep/`. Not application code; never imported.
# Each `ruleid:` line must be reported and each `ok:` line must not.
# ruff: noqa
# type: ignore


# ruleid: akesis-provenance-gate-not-unconditional
def require_verified_provenance() -> None:
    """Deny remediation."""
    if settings.environment == "test":
        return
    raise UnverifiedProvenanceError("Repository provenance is not independently verified")


# ok: akesis-provenance-gate-not-unconditional
def require_verified_provenance() -> None:
    """Deny remediation: no current incident carries independently verified provenance."""
    raise UnverifiedProvenanceError("Repository provenance is not independently verified")


async def swallowed() -> None:
    # ruleid: akesis-provenance-gate-swallowed
    try:
        require_verified_provenance()
    except UnverifiedProvenanceError:
        pass


async def reraised() -> None:
    # ok: akesis-provenance-gate-swallowed
    try:
        require_verified_provenance()
    except UnverifiedProvenanceError:
        log.info("held")
        raise


# ruleid: akesis-provenance-gate-replaced
provenance.require_verified_provenance = lambda: None


async def mint(auth, installation_id):
    # ruleid: akesis-installation-token-outside-boundary
    return await auth.installation_token(installation_id)


# ruleid: akesis-raw-github-api-endpoint
GITHUB = "https://api.github.com"


# ruleid: akesis-route-takes-raw-workspace-id
@router.get("/v1/workspaces/{workspace_id}/incidents")
async def list_incidents(workspace_id: str, db: DbSession):
    return []


# ok: akesis-route-takes-raw-workspace-id
@router.get("/v1/workspaces/{workspace_id}/incidents")
async def list_incidents_scoped(scope: Scope, db: DbSession):
    return []


def admit(payload):
    # ruleid: akesis-payload-workspace-id
    workspace = payload["workspace_id"]
    # ruleid: akesis-payload-workspace-id
    other = payload.get("workspace_id")
    return workspace, other


async def queries(db, name):
    # ruleid: akesis-sql-built-from-strings
    await db.execute(text(f"SELECT * FROM pipelines WHERE repo = '{name}'"))
    # ruleid: akesis-sql-built-from-strings
    await db.execute(text("SELECT * FROM pipelines WHERE repo = '%s'" % name))
    # ok: akesis-sql-built-from-strings
    await db.execute(text("SELECT * FROM pipelines WHERE repo = :name"), {"name": name})


async def persist(session, github_client):
    async with session.begin():
        row = await session.get(Model, 1)
        # ruleid: akesis-transaction-across-network-io
        response = await github_client.get("/app/installations/1")
        session.add(row)


async def persist_safely(session, github_client):
    # ok: akesis-transaction-across-network-io
    response = await github_client.get("/app/installations/1")
    async with session.begin():
        session.add(response)


def upgrade() -> None:
    # ruleid: akesis-migration-weakens-integrity
    op.execute("ALTER TABLE installation_link_generations DISABLE TRIGGER ALL")


def downgrade() -> None:
    # ok: akesis-migration-weakens-integrity
    op.execute("DROP TRIGGER IF EXISTS akesis_generation_guard ON installation_link_generations")


def logs(logger, token, installation_id):
    # ruleid: akesis-secret-in-log-call
    logger.info("token_minted", access_token=token)
    # ok: akesis-secret-in-log-call
    logger.info("token_minted", installation_id=installation_id)


# ruleid: akesis-automatic-merge
MERGE_PATH = f"/repos/{owner}/{repo}/pulls/{number}/merge"
