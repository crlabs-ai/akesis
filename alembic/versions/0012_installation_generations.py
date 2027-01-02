"""Immutable installation link generations (ADR-0013, Phase 3B M1).

Revision ID: 0012_installation_generations
Revises: 0011_slack_mapping_attestation

Every link of a GitHub App installation becomes an immutable generation. Generations are
maintained only by database triggers on github_installations, so the existing application (which
inserts and deletes mapping rows and knows nothing about generations), new code and manual SQL
all produce the same history:

* BEFORE INSERT on the mapping always creates the generation and assigns ``link_id``; a
  caller-supplied ``link_id`` is rejected.
* A generation cannot be closed in the transaction that created it (``created_txid``, stamped by
  trigger). An open generation without a mapping cannot commit, so SQL cannot manufacture a closed
  one within a single transaction. The insert guard also refuses a direct INSERT (trigger depth),
  but that is defence in depth only: any role that may create temporary triggers can nest an insert.
* BEFORE UPDATE on the mapping forbids moving it (installation, workspace or link).
* AFTER DELETE on the mapping closes its generation.
* A deferred constraint trigger enforces "a generation is open if and only if its mapping
  exists" at commit.
* Generations cannot be deleted, truncated or edited, except for the single open-to-closed
  transition, which is allowed only after the mapping is gone and, for ``github_uninstalled``,
  only with recorded uninstall evidence (the evidence function is a fail-closed stub here; M2
  replaces it once ``installation_state_events`` exists).

All timestamps that could be used as proof of ownership come from ``clock_timestamp()`` and
overwrite application-supplied values. ``claimed_linked_at`` keeps the application's value as
informational data only.

Existing mappings receive ``legacy_mapping`` generations. The migration locks
github_installations before it snapshots, so an old-code link or unlink cannot race with the
snapshot (it waits, then runs against the new triggers).

Every function pins ``search_path`` with ``pg_temp`` last, so a temporary table cannot shadow the
tables a guard reads.

Locking and deployment (read before running)
--------------------------------------------
**These migrations need a maintenance window.** This revision and 0013 take ACCESS EXCLUSIVE
locks (ALTER TABLE) on github_installations, pipelines and webhook_events, which block readers as
well as writers. Alembic's env.py runs every pending revision in ONE transaction, and this project
does not change that, so all of those locks, and the locks 0013 takes on the tables its new
foreign keys reference, are held until the combined transaction commits. Account linking, sign-in,
webhook intake and incident reads wait for that whole period.

Run it with a lock timeout so it fails fast instead of queueing behind long transactions::

    PGOPTIONS='-c lock_timeout=5s' alembic upgrade head

A lock timeout aborts the statement and rolls back the ENTIRE combined transaction: nothing from
0012 or 0013 is applied and ``alembic_version`` is unchanged, so the command can simply be
retried. A deadlock with an in-flight link or sign-in transaction is also resolved by rolling
back; retry.

``github_installations.link_id`` is made NOT NULL here: the BEFORE INSERT trigger fills it before
the constraint is checked, so old code that never supplies it keeps working.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012_installation_generations"
down_revision: str | None = "0011_slack_mapping_attestation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REASONS = "('unlinked', 'unlinked_legacy_client', 'github_uninstalled')"

_FUNCTIONS = r"""
-- Fail-closed stub: M2 replaces this once installation_state_events exists.
CREATE OR REPLACE FUNCTION akesis_uninstall_evidence_ok(p_link_id text) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp AS $$ SELECT false $$;

CREATE OR REPLACE FUNCTION akesis_generation_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    -- Defence in depth only: this refuses a plain direct INSERT, but a temporary table's trigger
    -- also arrives nested. The real guard against forged history is created_txid, checked when a
    -- generation is closed.
    IF pg_trigger_depth() < 2 OR NEW.origin <> 'link' THEN
        RAISE EXCEPTION 'link generations are created only by linking an installation'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    IF NEW.unlinked_at IS NOT NULL OR NEW.unlink_reason IS NOT NULL OR NEW.unlinked_by IS NOT NULL
    THEN
        RAISE EXCEPTION 'a link generation must be created open'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    -- Database-assigned: any supplied value is overwritten.
    NEW.link_id := 'lnk_' || replace(gen_random_uuid()::text, '-', '');
    NEW.generation_recorded_at := clock_timestamp();
    NEW.created_txid := txid_current();
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION akesis_generation_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF OLD.unlinked_at IS NOT NULL THEN
        RAISE EXCEPTION 'a closed link generation is immutable'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    IF NEW.link_id IS DISTINCT FROM OLD.link_id
       OR NEW.installation_id IS DISTINCT FROM OLD.installation_id
       OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
       OR NEW.account_id IS DISTINCT FROM OLD.account_id
       OR NEW.account_login IS DISTINCT FROM OLD.account_login
       OR NEW.account_type IS DISTINCT FROM OLD.account_type
       OR NEW.linked_by IS DISTINCT FROM OLD.linked_by
       OR NEW.generation_recorded_at IS DISTINCT FROM OLD.generation_recorded_at
       OR NEW.claimed_linked_at IS DISTINCT FROM OLD.claimed_linked_at
       OR NEW.origin IS DISTINCT FROM OLD.origin
       OR NEW.created_txid IS DISTINCT FROM OLD.created_txid
    THEN
        RAISE EXCEPTION 'link generation identity is immutable'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    IF NEW.unlinked_at IS NULL THEN
        RAISE EXCEPTION 'an open link generation can only be closed'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    IF OLD.created_txid = txid_current() THEN
        RAISE EXCEPTION 'a link generation cannot close in the transaction that created it'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    IF EXISTS (SELECT 1 FROM github_installations WHERE link_id = OLD.link_id) THEN
        RAISE EXCEPTION 'a link generation closes only when its mapping is deleted'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    IF NEW.unlink_reason = 'github_uninstalled'
       AND NOT akesis_uninstall_evidence_ok(OLD.link_id) THEN
        RAISE EXCEPTION 'uninstall evidence is missing for this link generation'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    NEW.unlinked_at := clock_timestamp();
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION akesis_generation_forbid() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'link generations are append-only (% is not permitted)', TG_OP
        USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
END $$;

CREATE OR REPLACE FUNCTION akesis_mapping_forbid_truncate() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'github_installations cannot be truncated while link generations exist'
        USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
END $$;

CREATE OR REPLACE FUNCTION akesis_mapping_before_insert() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    new_link text;
BEGIN
    -- The mapping trigger alone creates the generation and assigns link_id. A caller-supplied
    -- link_id would let SQL pair a mapping with a hand-made generation, so it is refused.
    IF NEW.link_id IS NOT NULL THEN
        RAISE EXCEPTION 'link_id is assigned by the mapping trigger and cannot be supplied'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    INSERT INTO installation_link_generations
        (installation_id, workspace_id, account_id, account_login, account_type,
         linked_by, claimed_linked_at, origin)
    VALUES
        (NEW.installation_id, NEW.workspace_id, NEW.account_id, NEW.account_login,
         NEW.account_type, NEW.linked_by, NEW.linked_at, 'link')
    RETURNING link_id INTO new_link;
    NEW.link_id := new_link;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION akesis_mapping_before_update() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF NEW.installation_id IS DISTINCT FROM OLD.installation_id
       OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
       OR NEW.link_id IS DISTINCT FROM OLD.link_id THEN
        RAISE EXCEPTION 'an installation mapping cannot move between workspaces or generations'
            USING ERRCODE = 'integrity_constraint_violation', CONSTRAINT = TG_NAME;
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION akesis_mapping_after_delete() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    actor text := nullif(current_setting('akesis.actor_user_id', true), '');
    requested text := nullif(current_setting('akesis.unlink_reason', true), '');
    reason text;
BEGIN
    reason := coalesce(
        requested,
        CASE WHEN actor IS NULL THEN 'unlinked_legacy_client' ELSE 'unlinked' END
    );
    UPDATE installation_link_generations
       SET unlinked_at = clock_timestamp(), unlinked_by = actor, unlink_reason = reason
     WHERE link_id = OLD.link_id AND unlinked_at IS NULL;
    RETURN NULL;
END $$;

-- Deferred consistency check, evaluated at commit against the *final* state of one link_id:
-- a generation is open if and only if its mapping exists. It deliberately re-reads both rows
-- instead of trusting the NEW/OLD image captured when the event was queued, which may be stale
-- when the same transaction later closed the generation or deleted the mapping.
CREATE OR REPLACE FUNCTION akesis_check_link_consistency(p_link_id text) RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    mapped boolean;
    generation_found boolean;
    closed_at timestamptz;
BEGIN
    mapped := EXISTS (SELECT 1 FROM github_installations WHERE link_id = p_link_id);
    SELECT true, unlinked_at INTO generation_found, closed_at
      FROM installation_link_generations WHERE link_id = p_link_id;
    generation_found := coalesce(generation_found, false);
    IF mapped AND NOT generation_found THEN
        RAISE EXCEPTION 'installation mapping needs an open link generation'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'akesis_link_consistency';
    END IF;
    IF generation_found AND closed_at IS NULL AND NOT mapped THEN
        RAISE EXCEPTION 'open link generation % has no installation mapping', p_link_id
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'akesis_link_consistency';
    END IF;
    IF generation_found AND closed_at IS NOT NULL AND mapped THEN
        RAISE EXCEPTION 'closed link generation % still has an installation mapping', p_link_id
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'akesis_link_consistency';
    END IF;
END $$;

CREATE OR REPLACE FUNCTION akesis_generation_check_mapping() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    PERFORM akesis_check_link_consistency(NEW.link_id);
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION akesis_mapping_check_generation() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM akesis_check_link_consistency(OLD.link_id);
    ELSE
        PERFORM akesis_check_link_consistency(NEW.link_id);
    END IF;
    RETURN NULL;
END $$;

-- Verified uninstall transition: the only way, besides an ordinary unlink, to remove a mapping
-- with reason github_uninstalled. The generation guard re-checks the evidence, so a forged
-- reason setting alone is refused.
CREATE OR REPLACE FUNCTION akesis_uninstall_installation(p_installation_id bigint)
RETURNS void LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    target text;
BEGIN
    SELECT link_id INTO target FROM github_installations WHERE installation_id = p_installation_id;
    IF target IS NULL THEN
        RAISE EXCEPTION 'installation % is not linked', p_installation_id
            USING ERRCODE = 'no_data_found';
    END IF;
    IF NOT akesis_uninstall_evidence_ok(target) THEN
        RAISE EXCEPTION 'uninstall evidence is missing for installation %', p_installation_id
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'akesis_uninstall_evidence';
    END IF;
    PERFORM set_config('akesis.unlink_reason', 'github_uninstalled', true);
    DELETE FROM github_installations WHERE installation_id = p_installation_id;
    PERFORM set_config('akesis.unlink_reason', '', true);
END $$;
"""


def _statements(sql: str) -> list[str]:
    """Split a script into statements; ``$$`` bodies may contain semicolons.

    The asyncpg driver prepares one statement at a time, so scripts cannot be run whole.
    """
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


def upgrade() -> None:
    bind = op.get_bind()
    # Old-code link/unlink block here until this transaction commits, then run against the new
    # triggers. The ADD COLUMN below upgrades this to ACCESS EXCLUSIVE, which blocks readers too.
    bind.execute(sa.text("LOCK TABLE github_installations IN SHARE ROW EXCLUSIVE MODE"))

    op.create_table(
        "installation_link_generations",
        sa.Column(
            "link_id",
            sa.String(40),
            primary_key=True,
            server_default=sa.text("'lnk_' || replace(gen_random_uuid()::text, '-', '')"),
        ),
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "workspace_id",
            sa.String(40),
            sa.ForeignKey("workspaces.workspace_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("account_login", sa.String(39), nullable=False),
        sa.Column("account_type", sa.String(16), nullable=False),
        sa.Column(
            "linked_by",
            sa.String(40),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "generation_recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column("claimed_linked_at", sa.DateTime(timezone=True)),
        sa.Column("unlinked_at", sa.DateTime(timezone=True)),
        sa.Column(
            "unlinked_by",
            sa.String(40),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        ),
        sa.Column("unlink_reason", sa.String(32)),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column(
            "created_txid",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("txid_current()"),
        ),
        sa.UniqueConstraint(
            "link_id", "workspace_id", "installation_id", name="uq_generation_identity"
        ),
        sa.CheckConstraint("origin IN ('link', 'legacy_mapping')", name="ck_generation_origin"),
        sa.CheckConstraint(
            "unlinked_at IS NULL OR unlinked_at >= generation_recorded_at",
            name="ck_generation_time_order",
        ),
        sa.CheckConstraint(
            "(unlinked_at IS NULL) = (unlink_reason IS NULL)", name="ck_generation_closed_reason"
        ),
        sa.CheckConstraint(
            f"unlink_reason IS NULL OR unlink_reason IN {_REASONS}",
            name="ck_generation_unlink_reason",
        ),
        sa.CheckConstraint(
            "unlinked_at IS NOT NULL OR unlinked_by IS NULL", name="ck_generation_open_no_actor"
        ),
    )
    op.create_index(
        "uq_generations_active_installation",
        "installation_link_generations",
        ["installation_id"],
        unique=True,
        postgresql_where=sa.text("unlinked_at IS NULL"),
    )
    op.create_index("ix_generations_workspace", "installation_link_generations", ["workspace_id"])

    op.add_column("github_installations", sa.Column("link_id", sa.String(40)))
    _run(_FUNCTIONS)

    # Snapshot existing mappings, before the mapping guards exist (they would refuse the link_id
    # update below). claimed_linked_at keeps the application's value, informationally.
    bind.execute(
        sa.text(
            """
            INSERT INTO installation_link_generations
                (installation_id, workspace_id, account_id, account_login, account_type,
                 linked_by, claimed_linked_at, origin)
            SELECT installation_id, workspace_id, account_id, account_login, account_type,
                   linked_by, linked_at, 'legacy_mapping'
              FROM github_installations
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE github_installations AS m
               SET link_id = g.link_id
              FROM installation_link_generations AS g
             WHERE g.installation_id = m.installation_id AND g.unlinked_at IS NULL
            """
        )
    )
    op.alter_column("github_installations", "link_id", nullable=False)
    op.create_unique_constraint(
        "uq_github_installations_link_id", "github_installations", ["link_id"]
    )
    op.create_foreign_key(
        "fk_github_installations_generation",
        "github_installations",
        "installation_link_generations",
        ["link_id", "workspace_id", "installation_id"],
        ["link_id", "workspace_id", "installation_id"],
        ondelete="RESTRICT",
    )

    _run(
        """
            CREATE TRIGGER trg_generation_before_insert
                BEFORE INSERT ON installation_link_generations
                FOR EACH ROW EXECUTE FUNCTION akesis_generation_before_insert();
            CREATE TRIGGER trg_generation_before_update
                BEFORE UPDATE ON installation_link_generations
                FOR EACH ROW EXECUTE FUNCTION akesis_generation_before_update();
            CREATE TRIGGER trg_generation_no_delete
                BEFORE DELETE ON installation_link_generations
                FOR EACH ROW EXECUTE FUNCTION akesis_generation_forbid();
            CREATE TRIGGER trg_generation_no_truncate
                BEFORE TRUNCATE ON installation_link_generations
                FOR EACH STATEMENT EXECUTE FUNCTION akesis_generation_forbid();
            CREATE CONSTRAINT TRIGGER trg_generation_open_iff_mapped
                AFTER INSERT OR UPDATE ON installation_link_generations
                DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW EXECUTE FUNCTION akesis_generation_check_mapping();

            CREATE TRIGGER trg_mapping_before_insert
                BEFORE INSERT ON github_installations
                FOR EACH ROW EXECUTE FUNCTION akesis_mapping_before_insert();
            CREATE TRIGGER trg_mapping_before_update
                BEFORE UPDATE ON github_installations
                FOR EACH ROW EXECUTE FUNCTION akesis_mapping_before_update();
            CREATE TRIGGER trg_mapping_after_delete
                AFTER DELETE ON github_installations
                FOR EACH ROW EXECUTE FUNCTION akesis_mapping_after_delete();
            CREATE TRIGGER trg_mapping_no_truncate
                BEFORE TRUNCATE ON github_installations
                FOR EACH STATEMENT EXECUTE FUNCTION akesis_mapping_forbid_truncate();
            CREATE CONSTRAINT TRIGGER trg_mapping_has_open_generation
                AFTER INSERT OR UPDATE OR DELETE ON github_installations
                DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW EXECUTE FUNCTION akesis_mapping_check_generation();
        """
    )


def downgrade() -> None:
    """Destructive for link history: export installation_link_generations first (ADR-0013)."""
    bind = op.get_bind()
    bind.execute(sa.text("LOCK TABLE github_installations IN SHARE ROW EXCLUSIVE MODE"))
    _run(
        """
            DROP TRIGGER IF EXISTS trg_mapping_has_open_generation ON github_installations;
            DROP TRIGGER IF EXISTS trg_mapping_no_truncate ON github_installations;
            DROP TRIGGER IF EXISTS trg_mapping_after_delete ON github_installations;
            DROP TRIGGER IF EXISTS trg_mapping_before_update ON github_installations;
            DROP TRIGGER IF EXISTS trg_mapping_before_insert ON github_installations;
        """
    )
    op.drop_constraint(
        "fk_github_installations_generation", "github_installations", type_="foreignkey"
    )
    op.drop_constraint("uq_github_installations_link_id", "github_installations", type_="unique")
    op.drop_column("github_installations", "link_id")
    op.drop_table("installation_link_generations")
    for name in (
        "akesis_uninstall_installation(bigint)",
        "akesis_mapping_check_generation()",
        "akesis_check_link_consistency(text)",
        "akesis_generation_check_mapping()",
        "akesis_mapping_after_delete()",
        "akesis_mapping_before_update()",
        "akesis_mapping_before_insert()",
        "akesis_mapping_forbid_truncate()",
        "akesis_generation_forbid()",
        "akesis_generation_before_update()",
        "akesis_generation_before_insert()",
        "akesis_uninstall_evidence_ok(text)",
    ):
        bind.execute(sa.text(f"DROP FUNCTION IF EXISTS {name}"))
