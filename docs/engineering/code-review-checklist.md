# Code Review Checklist

For human reviewers, Claude's `independent-code-review` / `secure-code-review` skills and
CodeRabbit. Read the diff, not the summary. Tests passing is necessary, never sufficient.

## Scope

- [ ] Every changed file belongs to the PR's stated purpose; no hidden scope expansion.
- [ ] Base is current `origin/main`; nothing assumes an unmerged branch.
- [ ] No unrelated formatting or refactoring.

## Akesis invariants (blocking)

- [ ] `require_verified_provenance()` is still a docstring plus one unconditional raise; nothing
      catches, replaces or bypasses it; `tests/unit/test_remediation_entry_points.py` unchanged
      or tightened (ADR-0010).
- [ ] Every tenant-facing query is scoped by an authorized `WorkspaceScope` (`Scope` dependency /
      `tenancy.authorize()`); non-member 404, insufficient role 403.
- [ ] No `workspace_id` taken from a request body, query string or webhook payload.
- [ ] *(Pending ADR-0013 implementation)* Historical installation ownership comes from the immutable installation-link generation
      (ADR-0013), not from the mutable `github_installations` row.
- [ ] Installation tokens are minted only inside the approved GitHub client boundary; every
      generation-bound GitHub request goes through the guarded client (once Phase 3B P2 lands).
- [ ] No database transaction is held across network I/O.
- [ ] No secret, token, cookie, signed URL, raw payload or private key in logs, errors,
      responses or CI artifacts.
- [ ] No automatic merge or deployment path.
- [ ] No migration weakens immutable ownership or integrity triggers.

## Correctness

- [ ] Empty, None, zero, maximum and malformed inputs handled.
- [ ] Errors fail closed; exceptions are not swallowed.
- [ ] Retries are bounded and idempotent; timeouts on every network call.
- [ ] Concurrency: check-then-act protected by a lock, unique constraint or re-check; claims use
      `FOR UPDATE SKIP LOCKED`; lock order matches the documented order.
- [ ] All callers of a changed function still correct.

## Security

- [ ] Authorization checked on every object id in the path, not only the workspace.
- [ ] Pydantic request models have explicit fields; responses use allow-listed models.
- [ ] SQL only with bound parameters.
- [ ] State-changing routes keep CSRF protection.
- [ ] Outbound URLs allow-listed (SSRF); no redirects followed to unvetted hosts.
- [ ] No `eval`, `pickle`, `yaml.load`, `shell=True` on untrusted data; archive limits kept.
- [ ] Frontend: no `dangerouslySetInnerHTML` on untrusted data; no credentials in browser storage.

## Database

- [ ] Constraints in the database, not only in Python.
- [ ] Migration reviewed with `database-migration-review` (locks, duration, rollback, old code).

## Tests

- [ ] Each acceptance criterion and abuse case has a test that fails without the change.
- [ ] Negative tests assert the exact error (status + code, SQLSTATE + constraint).
- [ ] No sleeps for ordering; no shared state between tests; DB tests on a disposable database.
- [ ] Exact test results quoted (counts, Python and PostgreSQL versions, skips explained).

## CI and release

- [ ] Required checks green; security jobs reviewed (new findings fixed or suppressed with review).
- [ ] New workflow steps: least-privilege `permissions`, actions pinned to SHAs, no secrets on
      `pull_request`, no `pull_request_target` with PR code.
- [ ] Dependency changes only via reviewed lockfile updates.
