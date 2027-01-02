"""Phase 3B additive schema foundations (ADR-0013, M2).

Revision ID: 0013_phase3b_schema_foundations
Revises: 0012_installation_generations

Schema only. Nothing here changes application behavior and nothing assigns ownership to legacy
records:

* github_installations: explicit current suspension state.
* webhook_events: ``first_seen_at`` (database clock, nullable, **never** set on existing rows),
  ``workspace_id``/``link_id`` (null together), ``replay_epoch``, ``consistency_attempts`` and
  allowlisted workflow identity fields.
* pipelines: nullable ``workspace_id``/``link_id`` (null together). Existing rows stay NULL, so
  legacy records remain unassigned and invisible to tenant ownership.
* New tables: workflow_runs, webhook_replays, installation_state_events,
  installation_refresh_jobs.
* ``akesis_uninstall_evidence_ok`` is replaced by the real evidence rule (two authoritative
  not_found observations at least 60 seconds apart, none alive in between).

Timestamps that could prove ownership or ordering are stamped by BEFORE INSERT triggers with
``clock_timestamp()`` and overwrite application-supplied values, and are then frozen:
installation_state_events is append-only, workflow_runs may change only ``attention`` and the
one-time ``pipeline_id`` assignment, and a webhook_replays request is immutable (only the outcome
fields move, once, from pending to a final state). There is deliberately no bypass setting.

Locking: **needs a maintenance window.** ACCESS EXCLUSIVE locks are taken on pipelines,
webhook_events and github_installations (ALTER TABLE), blocking readers and writers, and are held
until the combined Alembic transaction commits (see "Locking and deployment" in revision 0012).
The foreign keys onto existing tables are added NOT VALID and validated immediately; inside one
transaction this does not shorten any lock. Run with
``PGOPTIONS='-c lock_timeout=5s' alembic upgrade head``; a lock timeout rolls back the whole
combined transaction and the command can be retried.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op

revision: str = "0013_phase3b_schema_foundations"
down_revision: str | None = "0012_installation_generations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ID_DEFAULT = "'{prefix}_' || replace(gen_random_uuid()::text, '-', '')"
_CONCLUSIONS = (
    "('success', 'failure', 'timed_out', 'cancelled', 'action_required', "
    "'neutral', 'skipped', 'stale', 'unclassified')"
)

_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION akesis_stamp_recorded_at() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    NEW.recorded_at := clock_timestamp();
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION akesis_stamp_requested_at() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    NEW.requested_at := clock_timestamp();
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION akesis_stamp_first_seen() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    NEW.first_seen_at := clock_timestamp();
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION akesis_webhook_events_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    -- first_seen_at is database-clock evidence: never edited, and never set on a legacy row.
    IF NEW.first_seen_at IS DISTINCT FROM OLD.first_seen_at THEN
        RAISE EXCEPTION 'webhook_events.first_seen_at is immutable'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    -- A legacy delivery has no evidence of when it arrived, so it is never bound to anyone.
    IF OLD.first_seen_at IS NULL
       AND (NEW.link_id IS DISTINCT FROM OLD.link_id
            OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id) THEN
        RAISE EXCEPTION 'a legacy delivery cannot be bound to a link generation'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    -- A delivery is bound to the generation it first resolved to and is never re-resolved.
    IF OLD.link_id IS NOT NULL
       AND (NEW.link_id IS DISTINCT FROM OLD.link_id
            OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id) THEN
        RAISE EXCEPTION 'a delivery stays bound to its first resolved link generation'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    RETURN NEW;
END $$;

-- A pipeline's owner is fixed at admission: no move, and no later adoption of an unowned row.
-- Its identifiers are fixed too, and it cannot be deleted: renaming or deleting a row would free
-- pipeline_id/incident_id (which approvals and mutations follow) for a row with another owner.
CREATE OR REPLACE FUNCTION akesis_pipelines_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
       OR NEW.link_id IS DISTINCT FROM OLD.link_id
       OR NEW.installation_id IS DISTINCT FROM OLD.installation_id
       OR NEW.pipeline_id IS DISTINCT FROM OLD.pipeline_id
       OR NEW.incident_id IS DISTINCT FROM OLD.incident_id THEN
        RAISE EXCEPTION 'pipeline ownership is immutable'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION akesis_pipelines_forbid_delete() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'pipelines cannot be removed (% is not permitted)', TG_OP
        USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
END $$;

-- Append-only evidence. The single permitted change is the referential SET NULL that clears
-- delivery_id when a retained webhook delivery is purged: the delivery must already be gone (only
-- then has the foreign key's own action anything to clear) and nothing else may change. The depth
-- check is defence in depth only. There is no setting that disables this.
CREATE OR REPLACE FUNCTION akesis_state_events_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'UPDATE'
       AND pg_trigger_depth() > 1
       AND OLD.delivery_id IS NOT NULL AND NEW.delivery_id IS NULL
       AND (to_jsonb(NEW) - 'delivery_id') = (to_jsonb(OLD) - 'delivery_id')
       AND NOT EXISTS (SELECT 1 FROM webhook_events WHERE delivery_id = OLD.delivery_id) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'installation state events are append-only (% is not permitted)', TG_OP
        USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
END $$;

-- A recorded workflow run keeps its identity, ownership, outcome and database-clock stamp.
-- Only attention (an operator flag) and the one-time pipeline association may change.
CREATE OR REPLACE FUNCTION akesis_workflow_runs_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF (to_jsonb(NEW) - 'pipeline_id' - 'attention')
       IS DISTINCT FROM (to_jsonb(OLD) - 'pipeline_id' - 'attention') THEN
        RAISE EXCEPTION 'workflow run identity, ownership, outcome and recorded_at are immutable'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    IF OLD.pipeline_id IS NOT NULL AND NEW.pipeline_id IS DISTINCT FROM OLD.pipeline_id THEN
        RAISE EXCEPTION 'the pipeline association of a workflow run is set once'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    RETURN NEW;
END $$;

-- A replay request (delivery, actor, reason, epoch, stamp) is immutable. Only the outcome fields
-- move, and only once: from pending to a final state.
CREATE OR REPLACE FUNCTION akesis_webhook_replays_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF (to_jsonb(NEW) - 'outcome' - 'outcome_code' - 'completed_at')
       IS DISTINCT FROM (to_jsonb(OLD) - 'outcome' - 'outcome_code' - 'completed_at') THEN
        RAISE EXCEPTION 'a replay request is immutable; only its outcome may be recorded'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    IF OLD.outcome <> 'pending'
       AND ROW(NEW.outcome, NEW.outcome_code, NEW.completed_at)
           IS DISTINCT FROM ROW(OLD.outcome, OLD.outcome_code, OLD.completed_at) THEN
        RAISE EXCEPTION 'a replay outcome is final once recorded'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    RETURN NEW;
END $$;
"""

# SQL-language functions are validated at creation, so this runs after the table exists.
_EVIDENCE = r"""
CREATE OR REPLACE FUNCTION akesis_uninstall_evidence_ok(p_link_id text) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp AS $$
    SELECT coalesce(
        count(*) >= 2 AND max(recorded_at) - min(recorded_at) >= interval '60 seconds',
        false
    )
    FROM installation_state_events
    WHERE link_id = p_link_id
      AND observed_state = 'not_found'
      AND source IN ('refresh', 'reconcile')
      AND recorded_at > coalesce(
          (SELECT max(recorded_at) FROM installation_state_events
            WHERE link_id = p_link_id
              AND observed_state IN ('active', 'suspended')
              AND source IN ('refresh', 'reconcile')),
          '-infinity'::timestamptz
      )
$$;
"""

_TRIGGERS = """
CREATE TRIGGER trg_webhook_events_first_seen
    BEFORE INSERT ON webhook_events
    FOR EACH ROW EXECUTE FUNCTION akesis_stamp_first_seen();
CREATE TRIGGER trg_webhook_events_before_update
    BEFORE UPDATE ON webhook_events
    FOR EACH ROW EXECUTE FUNCTION akesis_webhook_events_before_update();
CREATE TRIGGER trg_pipelines_before_update
    BEFORE UPDATE ON pipelines
    FOR EACH ROW EXECUTE FUNCTION akesis_pipelines_before_update();
CREATE TRIGGER trg_pipelines_no_delete
    BEFORE DELETE ON pipelines
    FOR EACH ROW EXECUTE FUNCTION akesis_pipelines_forbid_delete();
CREATE TRIGGER trg_pipelines_no_truncate
    BEFORE TRUNCATE ON pipelines
    FOR EACH STATEMENT EXECUTE FUNCTION akesis_pipelines_forbid_delete();
CREATE TRIGGER trg_workflow_runs_recorded_at
    BEFORE INSERT ON workflow_runs
    FOR EACH ROW EXECUTE FUNCTION akesis_stamp_recorded_at();
CREATE TRIGGER trg_installation_state_events_recorded_at
    BEFORE INSERT ON installation_state_events
    FOR EACH ROW EXECUTE FUNCTION akesis_stamp_recorded_at();
CREATE TRIGGER trg_webhook_replays_requested_at
    BEFORE INSERT ON webhook_replays
    FOR EACH ROW EXECUTE FUNCTION akesis_stamp_requested_at();
CREATE TRIGGER trg_state_events_append_only
    BEFORE UPDATE OR DELETE ON installation_state_events
    FOR EACH ROW EXECUTE FUNCTION akesis_state_events_guard();
CREATE TRIGGER trg_state_events_no_truncate
    BEFORE TRUNCATE ON installation_state_events
    FOR EACH STATEMENT EXECUTE FUNCTION akesis_state_events_guard();
CREATE TRIGGER trg_workflow_runs_guard
    BEFORE UPDATE ON workflow_runs
    FOR EACH ROW EXECUTE FUNCTION akesis_workflow_runs_guard();
CREATE TRIGGER trg_webhook_replays_guard
    BEFORE UPDATE ON webhook_replays
    FOR EACH ROW EXECUTE FUNCTION akesis_webhook_replays_guard();
"""

_STUB = """
CREATE OR REPLACE FUNCTION akesis_uninstall_evidence_ok(p_link_id text) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp AS $$ SELECT false $$;
"""


def _statements(sql: str) -> list[str]:
    """Split a script into statements; ``$$`` bodies may contain semicolons."""
    statements: list[str] = []
    current: list[str] = []
    in_body = False
    for line in sql.splitlines():
        if not current and (not line.strip() or line.strip().startswith("--")):
            continue
        current.append(line)
        if line.count("$$") % 2 == 1:
            in_body = not in_body
        if not in_body and line.rstrip().endswith(";"):
            statements.append("\n".join(current))
            current = []
    if current:
        raise ValueError("unterminated statement in migration script")
    return statements


def _run(sql: str) -> None:
    bind = op.get_bind()
    for statement in _statements(sql):
        bind.execute(sa.text(statement))


def _ts(name: str, *, nullable: bool = True) -> sa.Column[Any]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _db_ts(name: str) -> sa.Column[Any]:
    """Required timestamp stamped by a BEFORE INSERT trigger; the default only documents it."""
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("clock_timestamp()"),
    )


def _add_fk_not_valid(table: str, name: str, columns: str, target: str) -> None:
    op.execute(
        f"ALTER TABLE {table} ADD CONSTRAINT {name} FOREIGN KEY ({columns}) "
        f"REFERENCES {target} ON DELETE RESTRICT NOT VALID"
    )
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def upgrade() -> None:
    _run(_FUNCTIONS)

    # Target of the composite (link_id, installation_id) foreign keys below: evidence and jobs
    # cannot name an installation that is not the one the link generation belongs to.
    op.create_unique_constraint(
        "uq_generation_link_installation",
        "installation_link_generations",
        ["link_id", "installation_id"],
    )

    # --- github_installations: explicit current suspension state -------------------------------
    op.add_column("github_installations", _ts("suspended_at"))
    op.add_column("github_installations", _ts("github_suspended_at"))
    op.add_column("github_installations", _ts("state_checked_at"))
    op.add_column("github_installations", sa.Column("suspension_source", sa.String(24)))
    op.create_check_constraint(
        "ck_installations_suspension_source",
        "github_installations",
        "(suspended_at IS NULL OR suspension_source IS NOT NULL) AND "
        "(suspension_source IS NULL OR "
        "suspension_source IN ('refresh', 'reconcile', 'token_error'))",
    )

    # --- webhook_events ------------------------------------------------------------------------
    # first_seen_at: nullable, no default, no backfill. Existing rows stay NULL ("no database-clock
    # evidence"); the BEFORE INSERT trigger stamps new rows.
    op.add_column("webhook_events", _ts("first_seen_at"))
    op.add_column("webhook_events", sa.Column("workspace_id", sa.String(40)))
    op.add_column("webhook_events", sa.Column("link_id", sa.String(40)))
    op.add_column(
        "webhook_events",
        sa.Column("replay_epoch", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "webhook_events",
        sa.Column("consistency_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("webhook_events", sa.Column("workflow_id", sa.BigInteger()))
    op.add_column("webhook_events", sa.Column("trigger_event", sa.String(32)))
    op.add_column("webhook_events", sa.Column("run_number", sa.Integer()))
    op.add_column("webhook_events", _ts("run_started_at"))
    op.add_column("webhook_events", _ts("run_completed_at"))
    op.create_check_constraint(
        "ck_webhook_events_owner_pair",
        "webhook_events",
        "(workspace_id IS NULL) = (link_id IS NULL)",
    )
    # The composite foreign key below is MATCH SIMPLE and is skipped when installation_id is NULL,
    # so a link must require its installation (pipelines has the same rule).
    op.create_check_constraint(
        "ck_webhook_events_link_requires_installation",
        "webhook_events",
        "link_id IS NULL OR installation_id IS NOT NULL",
    )
    _add_fk_not_valid(
        "webhook_events",
        "fk_webhook_events_generation",
        "link_id, workspace_id, installation_id",
        "installation_link_generations (link_id, workspace_id, installation_id)",
    )

    # --- pipelines: nullable ownership, never backfilled here ----------------------------------
    op.add_column("pipelines", sa.Column("workspace_id", sa.String(40)))
    op.add_column("pipelines", sa.Column("link_id", sa.String(40)))
    op.create_check_constraint(
        "ck_pipelines_owner_pair", "pipelines", "(workspace_id IS NULL) = (link_id IS NULL)"
    )
    op.create_check_constraint(
        "ck_pipelines_owner_installation",
        "pipelines",
        "link_id IS NULL OR installation_id IS NOT NULL",
    )
    _add_fk_not_valid(
        "pipelines",
        "fk_pipelines_generation",
        "link_id, workspace_id, installation_id",
        "installation_link_generations (link_id, workspace_id, installation_id)",
    )
    op.create_index(
        "uq_pipelines_pipeline_link", "pipelines", ["pipeline_id", "link_id"], unique=True
    )

    # --- supporting tables ---------------------------------------------------------------------
    op.create_table(
        "webhook_replays",
        sa.Column(
            "replay_id",
            sa.String(40),
            primary_key=True,
            server_default=sa.text(_ID_DEFAULT.format(prefix="rpl")),
        ),
        sa.Column(
            "delivery_id",
            sa.String(128),
            sa.ForeignKey("webhook_events.delivery_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("replay_number", sa.SmallInteger(), nullable=False),
        sa.Column("replay_epoch", sa.Integer(), nullable=False),
        sa.Column(
            "requested_by",
            sa.String(40),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(500), nullable=False),
        _db_ts("requested_at"),
        sa.Column("prior_failure_code", sa.String(64)),
        sa.Column("outcome", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("outcome_code", sa.String(64)),
        _ts("completed_at"),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.UniqueConstraint("delivery_id", "replay_number", name="uq_replay_delivery_number"),
        sa.UniqueConstraint("delivery_id", "idempotency_key", name="uq_replay_idempotency"),
        sa.CheckConstraint("replay_number BETWEEN 1 AND 3", name="ck_replay_max_three"),
        sa.CheckConstraint("length(btrim(reason)) > 0", name="ck_replay_reason_required"),
        sa.CheckConstraint(
            "outcome IN ('pending', 'admitted', 'duplicate', 'rejected', 'failed')",
            name="ck_replay_outcome",
        ),
        sa.CheckConstraint(
            "(outcome = 'pending') = (completed_at IS NULL)", name="ck_replay_completed_pair"
        ),
    )
    op.create_index(
        "uq_replay_one_open",
        "webhook_replays",
        ["delivery_id"],
        unique=True,
        postgresql_where=sa.text("outcome = 'pending'"),
    )

    op.create_table(
        "workflow_runs",
        sa.Column(
            "workflow_run_id",
            sa.String(40),
            primary_key=True,
            server_default=sa.text(_ID_DEFAULT.format(prefix="wfr")),
        ),
        sa.Column("semantic_key", sa.String(64), nullable=False, unique=True),
        sa.Column(
            "delivery_id",
            sa.String(128),
            sa.ForeignKey("webhook_events.delivery_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("workspace_id", sa.String(40), nullable=False),
        sa.Column("link_id", sa.String(40), nullable=False),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("event_repository_id", sa.BigInteger(), nullable=False),
        sa.Column("event_repository_name", sa.String(255), nullable=False),
        sa.Column("source_repository_id", sa.BigInteger()),
        sa.Column("source_repository_name", sa.String(255)),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("run_attempt", sa.Integer(), nullable=False),
        sa.Column("run_number", sa.Integer()),
        sa.Column("workflow_id", sa.BigInteger()),
        sa.Column("workflow_name", sa.String(255)),
        sa.Column("trigger_event", sa.String(32)),
        sa.Column("head_sha", sa.String(40)),
        sa.Column("head_branch", sa.String(255)),
        sa.Column("conclusion", sa.String(32), nullable=False),
        sa.Column("conclusion_raw", sa.String(32)),
        sa.Column("classification", sa.String(16), nullable=False),
        sa.Column("attention", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("incident_ineligible_reason", sa.String(32)),
        sa.Column("provenance_level", sa.String(16), nullable=False),
        _ts("run_started_at"),
        _ts("run_completed_at"),
        sa.Column("run_url", sa.String(512)),
        sa.Column("pipeline_id", sa.String(64), unique=True),
        sa.Column(
            "replay_id",
            sa.String(40),
            sa.ForeignKey("webhook_replays.replay_id", ondelete="RESTRICT"),
        ),
        _db_ts("recorded_at"),
        sa.ForeignKeyConstraint(
            ["link_id", "workspace_id", "installation_id"],
            [
                "installation_link_generations.link_id",
                "installation_link_generations.workspace_id",
                "installation_link_generations.installation_id",
            ],
            name="fk_workflow_runs_generation",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["pipeline_id", "link_id"],
            ["pipelines.pipeline_id", "pipelines.link_id"],
            name="fk_workflow_runs_pipeline_generation",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(f"conclusion IN {_CONCLUSIONS}", name="ck_workflow_runs_conclusion"),
        sa.CheckConstraint(
            "classification IN ('incident', 'history', 'unclassified')",
            name="ck_workflow_runs_classification",
        ),
        sa.CheckConstraint(
            "provenance_level IN ('verified', 'signed_claim')", name="ck_workflow_runs_provenance"
        ),
        # signed_claim history is never verified provenance and never incident/remediation input.
        sa.CheckConstraint(
            "provenance_level = 'verified' OR "
            "(classification <> 'incident' AND pipeline_id IS NULL)",
            name="ck_workflow_runs_signed_claim_not_incident",
        ),
        sa.CheckConstraint(
            "pipeline_id IS NULL OR classification = 'incident'",
            name="ck_workflow_runs_pipeline_is_incident",
        ),
        sa.CheckConstraint(
            "conclusion_raw IS NULL OR conclusion_raw ~ '^[a-z_]{1,32}$'",
            name="ck_workflow_runs_conclusion_raw",
        ),
        sa.CheckConstraint(
            "incident_ineligible_reason IS NULL OR incident_ineligible_reason IN ('no_branch')",
            name="ck_workflow_runs_ineligible_reason",
        ),
        sa.CheckConstraint(
            r"run_url IS NULL OR run_url ~ '^https://github\.com/'", name="ck_workflow_runs_run_url"
        ),
    )
    op.create_index(
        "ix_workflow_runs_workspace_recorded", "workflow_runs", ["workspace_id", "recorded_at"]
    )
    op.create_index(
        "ix_workflow_runs_attempts",
        "workflow_runs",
        ["workspace_id", "event_repository_id", "run_id", sa.text("run_attempt DESC")],
    )
    op.create_index("ix_workflow_runs_delivery", "workflow_runs", ["delivery_id"])

    op.create_table(
        "installation_state_events",
        sa.Column("event_id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("link_id", sa.String(40)),
        sa.Column("source", sa.String(24), nullable=False),
        sa.Column("observed_state", sa.String(16), nullable=False),
        sa.Column("action_opaque", sa.String(40)),
        sa.Column(
            "delivery_id",
            sa.String(128),
            sa.ForeignKey("webhook_events.delivery_id", ondelete="SET NULL"),
        ),
        _db_ts("recorded_at"),
        # link_id may be NULL (a hint not yet resolved to a link); when present, the installation
        # must be the generation's own.
        sa.ForeignKeyConstraint(
            ["link_id", "installation_id"],
            [
                "installation_link_generations.link_id",
                "installation_link_generations.installation_id",
            ],
            name="fk_state_events_link_installation",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "source IN ('webhook_hint', 'refresh', 'reconcile', 'token_error')",
            name="ck_state_events_source",
        ),
        sa.CheckConstraint(
            "observed_state IN ('active', 'suspended', 'not_found', 'error')",
            name="ck_state_events_state",
        ),
        sa.CheckConstraint(
            "action_opaque IS NULL OR action_opaque ~ '^[a-z_]{1,40}$'",
            name="ck_state_events_action_opaque",
        ),
    )
    op.create_index(
        "ix_state_events_link_recorded", "installation_state_events", ["link_id", "recorded_at"]
    )
    op.create_index(
        "ix_state_events_installation_recorded",
        "installation_state_events",
        ["installation_id", "recorded_at"],
    )

    op.create_table(
        "installation_refresh_jobs",
        sa.Column(
            "job_id",
            sa.String(40),
            primary_key=True,
            server_default=sa.text(_ID_DEFAULT.format(prefix="job")),
        ),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("link_id", sa.String(40), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        _ts("due_at", nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        _ts("claimed_at"),
        _db_ts("created_at"),
        sa.ForeignKeyConstraint(
            ["link_id", "installation_id"],
            [
                "installation_link_generations.link_id",
                "installation_link_generations.installation_id",
            ],
            name="fk_refresh_jobs_link_installation",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("kind IN ('state', 'repositories')", name="ck_refresh_jobs_kind"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'done', 'failed')", name="ck_refresh_jobs_status"
        ),
    )
    op.create_index(
        "uq_refresh_jobs_coalesce",
        "installation_refresh_jobs",
        ["installation_id", "kind"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )
    op.create_index("ix_refresh_jobs_due", "installation_refresh_jobs", ["status", "due_at"])

    _run(_EVIDENCE)
    _run(_TRIGGERS)


def downgrade() -> None:
    """Destructive, and ownership data is lost: export first.

    Drops the tables installation_refresh_jobs, installation_state_events, workflow_runs and
    webhook_replays, and the columns pipelines.workspace_id and link_id; webhook_events
    first_seen_at, workspace_id, link_id, replay_epoch, consistency_attempts, workflow_id,
    trigger_event, run_number, run_started_at and run_completed_at; and github_installations
    suspended_at, github_suspended_at, state_checked_at and suspension_source. Upgrading again
    does not restore any of it: existing rows come back unassigned, without first_seen_at.
    """
    _run(
        """
        DROP TRIGGER IF EXISTS trg_webhook_replays_guard ON webhook_replays;
        DROP TRIGGER IF EXISTS trg_workflow_runs_guard ON workflow_runs;
        DROP TRIGGER IF EXISTS trg_state_events_no_truncate ON installation_state_events;
        DROP TRIGGER IF EXISTS trg_state_events_append_only ON installation_state_events;
        DROP TRIGGER IF EXISTS trg_webhook_replays_requested_at ON webhook_replays;
        DROP TRIGGER IF EXISTS trg_installation_state_events_recorded_at
            ON installation_state_events;
        DROP TRIGGER IF EXISTS trg_workflow_runs_recorded_at ON workflow_runs;
        DROP TRIGGER IF EXISTS trg_webhook_events_before_update ON webhook_events;
        DROP TRIGGER IF EXISTS trg_webhook_events_first_seen ON webhook_events;
        DROP TRIGGER IF EXISTS trg_pipelines_before_update ON pipelines;
        DROP TRIGGER IF EXISTS trg_pipelines_no_delete ON pipelines;
        DROP TRIGGER IF EXISTS trg_pipelines_no_truncate ON pipelines;
        """
    )
    op.drop_table("installation_refresh_jobs")
    op.drop_table("installation_state_events")
    op.drop_table("workflow_runs")
    op.drop_table("webhook_replays")

    op.drop_index("uq_pipelines_pipeline_link", table_name="pipelines")
    op.drop_constraint("fk_pipelines_generation", "pipelines", type_="foreignkey")
    op.drop_constraint("ck_pipelines_owner_installation", "pipelines", type_="check")
    op.drop_constraint("ck_pipelines_owner_pair", "pipelines", type_="check")
    op.drop_column("pipelines", "link_id")
    op.drop_column("pipelines", "workspace_id")

    op.drop_constraint("fk_webhook_events_generation", "webhook_events", type_="foreignkey")
    op.drop_constraint(
        "ck_webhook_events_link_requires_installation", "webhook_events", type_="check"
    )
    op.drop_constraint("ck_webhook_events_owner_pair", "webhook_events", type_="check")
    for column in (
        "run_completed_at",
        "run_started_at",
        "run_number",
        "trigger_event",
        "workflow_id",
        "consistency_attempts",
        "replay_epoch",
        "link_id",
        "workspace_id",
        "first_seen_at",
    ):
        op.drop_column("webhook_events", column)

    op.drop_constraint(
        "uq_generation_link_installation", "installation_link_generations", type_="unique"
    )
    op.drop_constraint("ck_installations_suspension_source", "github_installations", type_="check")
    for column in ("suspension_source", "state_checked_at", "github_suspended_at", "suspended_at"):
        op.drop_column("github_installations", column)

    _run(_STUB)
    for name in (
        "akesis_webhook_replays_guard()",
        "akesis_workflow_runs_guard()",
        "akesis_state_events_guard()",
        "akesis_webhook_events_before_update()",
        "akesis_pipelines_before_update()",
        "akesis_pipelines_forbid_delete()",
        "akesis_stamp_first_seen()",
        "akesis_stamp_requested_at()",
        "akesis_stamp_recorded_at()",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {name}")
