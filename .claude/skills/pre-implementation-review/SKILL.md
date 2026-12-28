---
name: pre-implementation-review
description: Design and threat-model an Akesis change before any application code is written. Use when starting a feature, phase (e.g. Phase 3B P2) or security-sensitive fix; produces a design proposal for human review.
model: opus
effort: high
---

# Pre-implementation review

Output is a design proposal, not code. Stop for human review when it is done
(`docs/engineering/secure-development-lifecycle.md`, steps 1–9).

## 1. Ground truth first

- Read `AGENTS.md` (authority order, §5 stop conditions) and the ADRs the change touches in
  `docs/06-decisions/`. ADR-0010 (remediation hold), ADR-0012 (identity, workspaces) and ADR-0013
  (installation-link generations; accepted, not yet implemented) bind almost every backend change.
  Do not assume ADR-0013 tables or triggers exist.
- `git fetch origin` and confirm what is actually merged. Never assume an unmerged branch or
  worktree is on `main`.
- Find what already exists before proposing anything new: `rg` for the concept, then read the
  module. Typical reuse points: `src/packages/database/tenancy.py` (`authorize`, `WorkspaceScope`),
  `src/apps/api/auth.py` (`Scope`, CSRF), `src/packages/shared/provenance.py`,
  `src/packages/sdk/github_app_auth.py`, worker claim loops in `src/packages/shared/webhook_worker.py`.

## 2. Problem and success criteria

State the problem in two sentences, the explicit non-goals, and measurable acceptance criteria.
Name the phase boundary and what is deliberately left to later phases.

## 3. Threat model

Fill `docs/engineering/threat-modeling-template.md`. At minimum:

- **Trust boundaries crossed**: browser → API, GitHub/Slack webhook → API, API/worker → GitHub,
  worker → executor socket, app → PostgreSQL, LLM output → patch validator.
- **Sensitive data**: session cookies, GitHub user tokens (Fernet), App private key, installation
  tokens, webhook secrets, CI logs (may contain secrets), source snapshots.
- **Abuse cases**: a non-member, a member of another workspace, a downgraded/removed member, a
  forged or replayed webhook, a relinked installation, a stale worker job, a hostile CI log.
- **Tenant isolation**: where does `workspace_id` come from? It must come from an authorized
  `WorkspaceScope` or an immutable installation-link generation (pending ADR-0013), never from payload content.

## 4. Data, concurrency and performance

- Tables, constraints and triggers touched; migration plan (use `database-migration-review`).
- Every transaction boundary; no transaction held across network I/O.
- Race windows (unlink during request, concurrent claims, retries after relink) and the lock or
  re-check that closes each one.
- Expected volume, query plan for each new query, timeouts, retry bounds.

## 5. Acceptance tests

List the tests that must exist before merge: happy path, each abuse case, each race, migration
upgrade/downgrade, and regressions (ADR-0010 census `tests/unit/test_remediation_entry_points.py`).
Database tests use a disposable PostgreSQL 16 (`AKESIS_DISPOSABLE_TEST_DATABASE_URL`), never the
dev database on port 5436.

## Output

`## Design proposal` with: problem, non-goals, reused components, interfaces, data flow, threat
model table, migration plan, concurrency plan, performance budget, test list, open questions.
Flag any point where an ADR would have to change — that is an AGENTS.md §5 stop.
