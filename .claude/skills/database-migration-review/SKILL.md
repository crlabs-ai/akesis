---
name: database-migration-review
description: Review an Alembic migration or SQLAlchemy model change for PostgreSQL integrity, locking, duration, compatibility, rollback, backfill and tenant-ownership invariants. Use for any change under alembic/versions/ or src/packages/database/.
model: opus
effort: high
---

# Database migration review

Read the migration, the model diff and every query that touches the changed tables (`rg` the
table and column names in `src/`).

## Integrity

- Constraints live in the database: NOT NULL, CHECK, UNIQUE, FK (composite where ownership is a
  pair, e.g. `(link_id, installation_id)`), triggers for rules a constraint cannot express.
- Ownership and ordering timestamps come from `clock_timestamp()` in triggers, never from the
  application. Evidence tables are append-only.
- ADR-0013 (**pending:** accepted, not yet implemented; applies to migrations that add it): nothing may let a closed generation reopen, a mapping move between workspaces, or a
  caller choose `link_id`. `upgrade()` must not drop/disable triggers or `akesis_*` functions, or
  set `session_replication_role` (Semgrep `akesis-migration-weakens-integrity`).

## Locking and duration

- Alembic runs all pending revisions in ONE transaction (`alembic/env.py`): locks accumulate
  until the last revision commits. List each lock (ACCESS EXCLUSIVE for ADD COLUMN / ALTER TYPE,
  SHARE ROW EXCLUSIVE for FKs and triggers, SHARE for CREATE INDEX without CONCURRENTLY).
- Require the lock-timeout note: `PGOPTIONS='-c lock_timeout=5s' alembic upgrade head`.
- Large tables: FKs `NOT VALID` then `VALIDATE`; avoid table rewrites; backfills in bounded batches.
- Lock order must match the documented global order to avoid deadlocks with workers.

## Compatibility and rollback

- Old application code must keep working against the new schema during rollout (test it:
  `tests/integration/test_installation_generations_migration.py` is planned and **not available on
  this branch**).
- `downgrade()` exists and is honest: if data cannot be restored, say so in the docstring.
- Backfills: idempotent, deterministic, never assign ownership by guess (legacy rows stay
  unassigned unless an ADR says otherwise).

## Verification

```bash
# disposable PostgreSQL 16 only; never the dev DB on port 5436
docker run -d --rm --name akesis-mig-test -e POSTGRES_USER=akesis_test \
  -e POSTGRES_PASSWORD=akesis_test -e POSTGRES_DB=akesis_test -p 127.0.0.1:55451:5432 postgres:16-alpine
export DATABASE_URL=postgresql+asyncpg://akesis_test:akesis_test@127.0.0.1:55451/akesis_test
export AKESIS_DISPOSABLE_TEST_DATABASE_URL=$DATABASE_URL
uv run alembic upgrade head && uv run alembic downgrade -1 && uv run alembic upgrade head
uv run pytest -q tests/integration
```

Check new queries with `EXPLAIN (ANALYZE, BUFFERS)` on realistic row counts.

## Output

Findings table (severity, file:line, issue, evidence, fix) plus: lock inventory, estimated
duration, rollback plan, old-code compatibility result.
