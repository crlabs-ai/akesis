"""Least-privilege database role for the retry worker (ADR-0010 blocker #4).

Creates ``akesis_worker`` without LOGIN or a password: an operator enables login after migrating
(docs/deployment/README.md, Step 1). A new table or column grants nothing to this role until a
migration says so.

Revision ID: 0014_worker_role
Revises: 0013_phase3b_schema_foundations
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014_worker_role"
down_revision: str | None = "0013_phase3b_schema_foundations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# No DELETE anywhere. UPDATE is column-level, limited to what worker code paths write: the worker
# can never change a decision, nor what was approved (proposal, binding, repository, commit).
_GRANTS = (
    "SELECT ON webhook_events",
    # identity columns are written only by the API; semantic_key, pipeline_id, action and
    # verified_at are written by the worker's admission path.
    "UPDATE (status, attempt_count, next_retry_at, failure_code, last_error_code, action, "
    "semantic_key, pipeline_id, verified_at, processed_at, updated_at) ON webhook_events",
    "SELECT, INSERT ON pipelines",
    "UPDATE (status, failure_reason, mutation_id, pr_number, pr_url, log_status, log_attempts, "
    "log_next_attempt_at, log_failure_code, failure_context_json, updated_at) ON pipelines",
    # INSERT is further restricted to pending, undecided rows by the policy below.
    "SELECT, INSERT ON approvals",
    "UPDATE (execution_status, execution_attempts, execution_next_attempt_at, "
    "execution_failure_code, updated_at) ON approvals",
    "SELECT, INSERT ON mutations",
    "UPDATE (status, resulting_commit_sha, validation_status, pr_number, pr_url, failure_reason, "
    "updated_at) ON mutations",
    "SELECT ON workspace_memberships, github_installations",
    # For the inactive-generation gate (ADR-0013). workflow_runs, webhook_replays,
    # installation_state_events and installation_refresh_jobs: no worker code uses them yet.
    "SELECT ON installation_link_generations",
)

# Row-level security rather than column-level INSERT: the ORM sends every mapped column (NULLs and
# defaults included), so a column grant would refuse even a legitimate pending insert. The table
# owner (API, migrations) is not subject to these policies; any other non-owner role sees nothing.
# pipelines: the worker only inserts at admission (`failed` here, `received` in process_failure),
# never already bound to an approval or carrying something to approve. Nor may it assign an owner
# (workspace_id, link_id): no admission path does yet. When the ADR-0013 ingestion gate stamps
# ownership at admission, a later migration must relax this insert check (to an open link
# generation) and grant UPDATE (workspace_id, link_id) on webhook_events.
_POLICIES = (
    "CREATE POLICY akesis_worker_select ON pipelines FOR SELECT TO akesis_worker USING (true)",
    "CREATE POLICY akesis_worker_update ON pipelines FOR UPDATE TO akesis_worker "
    "USING (true) WITH CHECK (true)",
    "CREATE POLICY akesis_worker_insert ON pipelines FOR INSERT TO akesis_worker WITH CHECK ("
    "status IN ('received', 'failed') AND approval_id IS NULL AND proposal_id IS NULL "
    "AND mutation_id IS NULL AND proposal_json IS NULL AND validation_json IS NULL "
    "AND workspace_id IS NULL AND link_id IS NULL)",
    "CREATE POLICY akesis_worker_select ON approvals FOR SELECT TO akesis_worker USING (true)",
    "CREATE POLICY akesis_worker_update ON approvals FOR UPDATE TO akesis_worker "
    "USING (true) WITH CHECK (true)",
    "CREATE POLICY akesis_worker_insert ON approvals FOR INSERT TO akesis_worker WITH CHECK ("
    "status = 'pending' AND reviewer IS NULL AND reason IS NULL AND decided_at IS NULL "
    "AND execution_status IS NULL AND execution_attempts = 0 "
    "AND execution_next_attempt_at IS NULL AND execution_failure_code IS NULL)",
)

# State rules that column grants cannot express. They apply to every role, the owner included.
# The execution transitions are exactly those of record_decision, approval_jobs and requeue_held;
# completed and failed are final, so one human approval is never executed again.
_TRIGGERS = (
    """
    CREATE FUNCTION akesis_approval_execution_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp AS $$
    DECLARE
        was text := coalesce(OLD.execution_status, 'none');
        now_ text := coalesce(NEW.execution_status, 'none');
        delta integer := NEW.execution_attempts - OLD.execution_attempts;
    BEGIN
        IF (was = now_ AND delta = 0)
            OR (was = 'none' AND now_ = 'pending' AND NEW.execution_attempts = 0
                AND OLD.status = 'pending' AND NEW.status = 'approved')  -- record_decision
            OR (was IN ('pending', 'running') AND now_ = 'running' AND delta = 1)  -- claim
            OR (was IN ('pending', 'running') AND now_ = 'failed' AND delta = 0)
            OR (was = 'running' AND now_ IN ('completed', 'pending') AND delta = 0)
            OR (was = 'running' AND now_ = 'held' AND delta = -1
                AND NEW.execution_attempts >= 0)  -- hold refunds the attempt
            OR (was = 'held' AND now_ = 'pending' AND delta = 0)  -- requeue_held
        THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'illegal approval execution transition % -> % (attempts %)',
            was, now_, delta USING ERRCODE = 'check_violation';
    END $$
    """,
    "CREATE TRIGGER akesis_approval_execution_guard BEFORE UPDATE ON approvals "
    "FOR EACH ROW EXECUTE FUNCTION akesis_approval_execution_guard()",
    # rejected, exhausted and duplicate are final. verified may only be revoked to rejected.
    # The binding is written once, and so is the verification time as far as the worker goes:
    # provenance_recovery legitimately refreshes verified_at after re-verifying with GitHub.
    """
    CREATE FUNCTION akesis_webhook_event_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp AS $$
    BEGIN
        -- A future verification time would stay "fresh" past its window.
        IF NEW.verified_at > clock_timestamp() + interval '5 minutes' THEN
            IF TG_OP = 'INSERT' THEN
                RAISE EXCEPTION 'verified_at is in the future' USING ERRCODE = 'check_violation';
            ELSIF NEW.verified_at IS DISTINCT FROM OLD.verified_at THEN
                RAISE EXCEPTION 'verified_at is in the future' USING ERRCODE = 'check_violation';
            END IF;
        END IF;
        IF TG_OP = 'INSERT' THEN
            RETURN NEW;
        END IF;
        IF (OLD.status IN ('rejected', 'exhausted', 'duplicate') AND NEW.status <> OLD.status)
            OR (OLD.status = 'verified' AND NEW.status NOT IN ('verified', 'rejected'))
            OR (current_user = 'akesis_worker' AND OLD.verified_at IS NOT NULL
                AND NEW.verified_at IS DISTINCT FROM OLD.verified_at)
            OR (OLD.semantic_key IS NOT NULL
                AND NEW.semantic_key IS DISTINCT FROM OLD.semantic_key)
            OR (OLD.pipeline_id IS NOT NULL
                AND NEW.pipeline_id IS DISTINCT FROM OLD.pipeline_id)
        THEN
            RAISE EXCEPTION 'illegal change to a % webhook event', OLD.status
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END $$
    """,
    "CREATE TRIGGER akesis_webhook_event_guard BEFORE INSERT OR UPDATE ON webhook_events "
    "FOR EACH ROW EXECUTE FUNCTION akesis_webhook_event_guard()",
)

# Each ALTER runs only when needed, so a superuser who prepared the role beforehand lets a
# migration role without CREATEROLE still upgrade. The timeouts apply at login; worker statements
# are short (network work happens outside transactions).
_ROLE = """
DO $$
DECLARE r pg_roles%ROWTYPE;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'akesis_worker') THEN
        CREATE ROLE akesis_worker NOLOGIN NOINHERIT;
    END IF;
    SELECT * INTO r FROM pg_roles WHERE rolname = 'akesis_worker';
    IF r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolbypassrls THEN
        ALTER ROLE akesis_worker NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS;
    END IF;
    IF r.rolinherit THEN
        ALTER ROLE akesis_worker NOINHERIT;
    END IF;
    IF NOT coalesce(r.rolconfig, '{}') @> ARRAY['lock_timeout=10s', 'statement_timeout=60s'] THEN
        ALTER ROLE akesis_worker SET lock_timeout = '10s';
        ALTER ROLE akesis_worker SET statement_timeout = '60s';
    END IF;
END $$
"""


def upgrade() -> None:
    op.execute(_ROLE)
    op.execute("GRANT USAGE ON SCHEMA public TO akesis_worker")
    for grant in _GRANTS:
        op.execute(f"GRANT {grant} TO akesis_worker")
    for table in ("approvals", "pipelines"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    for statement in (*_POLICIES, *_TRIGGERS):
        op.execute(statement)
    op.execute(
        "CREATE UNIQUE INDEX uq_pipelines_approval_id ON pipelines (approval_id) "
        "WHERE approval_id IS NOT NULL"
    )


def downgrade() -> None:
    """Revoke the grants and policies. The role itself persists, possibly with LOGIN and a
    password, because roles are cluster-wide; drop it by hand if it is no longer wanted."""
    op.execute("DROP INDEX uq_pipelines_approval_id")
    for table, guard in (
        ("approvals", "akesis_approval_execution_guard"),
        ("webhook_events", "akesis_webhook_event_guard"),
    ):
        op.execute(f"DROP TRIGGER {guard} ON {table}")
        op.execute(f"DROP FUNCTION {guard}()")
    for table in ("approvals", "pipelines"):
        for name in ("select", "update", "insert"):
            op.execute(f"DROP POLICY akesis_worker_{name} ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    # A table-level REVOKE also removes the column-level grants. USAGE on public is left to PUBLIC.
    op.execute(
        "REVOKE ALL ON webhook_events, pipelines, approvals, mutations, "
        "workspace_memberships, github_installations, installation_link_generations "
        "FROM akesis_worker"
    )
    op.execute("REVOKE USAGE ON SCHEMA public FROM akesis_worker")
