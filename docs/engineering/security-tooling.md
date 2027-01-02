# Security and Quality Tooling

What runs, where, why, and how to handle its findings. Workflow and severity policy:
[`secure-development-lifecycle.md`](secure-development-lifecycle.md).

No tool here proves the code is secure. Each covers a class of defects; manual review and
threat modelling cover the rest.

## Inventory

| Concern | Tool | Where | Status |
|---|---|---|---|
| Lint / format (Python) | Ruff | `ci.yml` → *Lint, Type Check & Test* | Existing, **required** |
| Types (Python) | MyPy strict on the whole repository (`mypy .`) | `ci.yml` | Existing, **required** |
| Unit, integration, DB, Docker sandbox tests + coverage | pytest, PostgreSQL 16, `alembic upgrade head` | `ci.yml` | Existing, **required** |
| Vertical-slice benchmarks | pytest | `ci.yml` | Existing, **required** |
| ADR-0010 gate census | `tests/unit/test_remediation_entry_points.py` | `ci.yml` | Existing, **required** |
| Frontend types, lint, unit, build, e2e, a11y, visual | `tsc`, oxlint, Vitest, Playwright + axe | `ci.yml` → *Frontend* | Existing, reported (not required) |
| SAST (Python, JS/TS, Actions) | CodeQL `security-extended` | `codeql.yml` | **New**, reported |
| Akesis policy rules | Semgrep, local rules only (`.semgrep/akesis.yml`) | `security.yml` → *akesis-policy* | **New**, reported |
| Secrets in Git history | gitleaks (redacted) | `security.yml` → *secrets* | **New**, reported |
| Dependency CVEs (uv.lock, package-lock.json), licences, IaC/Docker/compose/workflow config | Trivy fs | `security.yml` → *dependencies-and-config* | **New**, reported |
| Container image CVEs | Trivy image (validator image) | `security.yml` → *container-image* | **New**, reported |
| Mistake-catcher for destructive commands and common secret reads by Claude (defense-in-depth, not a security boundary; see "Known limitations" in `assurance-progress.md`) | `.claude/hooks/guard_bash.py` | local Claude Code | **New**; confirmed live in a headless session |
| Mistake-catcher for edits to the hook and settings files | `.claude/hooks/guard_edit.py`, permission rules | local Claude Code | **New**; unit-tested, not confirmed live |
| Independent PR review | CodeRabbit (`.coderabbit.yaml`) | GitHub App | **Prepared, not connected** |
| DAST | OWASP ZAP baseline (passive) | manual, authorized target only | **Documented, not enabled** |

## Why these tools, and not others

- **CodeQL** is the generic SAST engine: interprocedural taint tracking for Python and
  TypeScript (SQL injection, SSRF, path traversal, XSS, unsafe deserialization) plus GitHub
  Actions injection queries. Free for this public repository, results in the Security tab with an
  audited dismissal workflow.
- **Semgrep** runs only Akesis rules. They encode project decisions CodeQL cannot know: the
  ADR-0010 hold, the GitHub client boundary, `Scope`-based tenancy, transactions across HTTP,
  migration integrity. Registry rulesets (`p/python` etc.) are not enabled because they overlap
  CodeQL and add noise. Rules are AST patterns, not text grep, except where noted in the rule.
- **gitleaks** scans every commit, not just the working tree, and supports exact-fingerprint
  suppressions. Run as a CLI image because `gitleaks-action` needs a paid licence for
  organisation repositories.
- **Trivy** covers four needs in one pinned binary: Python and npm lockfile CVEs, licences,
  Dockerfile/compose/workflow misconfiguration and the built validator image. Its secret scanner
  is off (gitleaks owns secrets).

Not installed, deliberately:

| Tool | Reason |
|---|---|
| pip-audit / npm audit in CI | Trivy already scans both lockfiles from the GHSA/OSV data. Both remain useful as local cross-checks (commands below). |
| Semgrep registry rules | Overlap with CodeQL; reconsider after comparing CodeQL's first baseline. |
| Dependabot / Renovate | Would open upgrade PRs; dependency upgrades stay manual and reviewed. Dependabot *alerts* (no PRs) are a reasonable manual enable. |
| Bandit | Subset of CodeQL + Semgrep for this codebase. |
| ZAP in CI | No authorized staging target exists yet. |
| Mutation-testing framework (mutmut) | Slow on this suite; use targeted manual mutation in `test-quality-review` first. |
| Pre-commit framework | New dependency; Claude hook + CI cover the same checks. |

## Supply-chain controls for the tooling itself

- Third-party actions are pinned to full commit SHAs, with the version in a comment.
- Scanner images are pinned by digest. Trivy is pinned to 0.76.2, not the newest release: Trivy's
  release channels were compromised in March 2026, so versions are updated only after they have
  been public for at least a week and the digest has been reviewed.
- Workflows use `permissions: contents: read` by default; only CodeQL gets
  `security-events: write`. No workflow uses repository secrets, `pull_request_target`, or
  uploads results to a third party. Checkouts use `persist-credentials: false`.
- The existing `ci.yml` still references actions by tag; pinning them is recommended as a
  separate, reviewed change.

## CI jobs

| Workflow | Job | Fails when |
|---|---|---|
| `codeql.yml` | CodeQL (python / javascript-typescript / actions) | Never fails the build on findings; alerts appear in Security → Code scanning |
| `security.yml` | Secrets (gitleaks, full history) | Any finding not in `.gitleaksignore` |
| `security.yml` | Dependencies, licences & config (Trivy fs) | Any HIGH/CRITICAL vulnerability, misconfiguration or licence finding not in `.trivyignore` |
| `security.yml` | Validator image (Trivy image) | Any fixable HIGH/CRITICAL vulnerability in the image |
| `security.yml` | Akesis policy rules (Semgrep) | A rule fixture fails, or any rule matches |

Triggers: pull requests to `main`, pushes to `main`, weekly schedule (new CVEs against unchanged
code), manual dispatch.

### Becoming required

The ruleset *Protect main* currently requires only `Lint, Type Check & Test`. After the first
clean baseline on `main` (all findings fixed or suppressed with review), make these required, in
this order:

1. `Akesis policy rules (Semgrep)` and `Secrets (gitleaks, full history)` — deterministic, near
   zero noise.
2. `Frontend (types, lint, unit, e2e, a11y, visual)` — already exists, not yet required.
3. `Dependencies, licences & config (Trivy fs)` — once `.trivyignore` holds the reviewed baseline.
4. CodeQL — via a code-scanning merge-protection rule for high/critical alerts.

`Validator image (Trivy image)` stays informational: base-image CVEs appear without any change
in this repository and would block unrelated PRs; review it weekly instead.

## Running locally

```bash
# Akesis rules (test fixtures, then scan)
uvx semgrep==1.188.0 --test --metrics=off .semgrep/
uvx semgrep==1.188.0 scan --metrics=off --config .semgrep/akesis.yml --error

# Secrets in history (values redacted). In a git worktree, also mount the main .git directory.
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/repo:ro" zricethezav/gitleaks:v8.30.1 \
  git /repo --redact --gitleaks-ignore-path /repo/.gitleaksignore
# Staged changes before a commit
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/repo:ro" zricethezav/gitleaks:v8.30.1 \
  git /repo --pre-commit --staged --redact

# Dependencies, licences, config
docker run --rm -v "$PWD:/src:ro" aquasec/trivy:0.76.2 fs \
  --scanners vuln,misconfig,license --severity HIGH,CRITICAL --ignorefile /src/.trivyignore /src

# Cross-checks (query public advisory databases with package names and versions only)
uv export --frozen --no-hashes --all-groups --no-emit-project > /tmp/akesis-req.txt
uvx pip-audit -r /tmp/akesis-req.txt --no-deps --disable-pip
(cd web && npm audit --package-lock-only)

# Claude hook tests
uv run pytest -q tests/unit/test_claude_bash_guard.py tests/unit/test_claude_edit_guard.py
```

None of these upgrades dependencies. A fix is a reviewed lockfile change in its own PR.

## Akesis policy rules

`.semgrep/akesis.yml`, fixtures in `.semgrep/akesis.py` (`semgrep --test` runs them in CI first).

| Rule | Invariant |
|---|---|
| `akesis-provenance-gate-not-unconditional` | `require_verified_provenance()` is a docstring plus one raise (ADR-0010) |
| `akesis-provenance-gate-swallowed` | The hold is never caught and ignored |
| `akesis-provenance-gate-replaced` | The hold is never rebound or monkeypatched in `src/` |
| `akesis-installation-token-outside-boundary` | `installation_token()` only at today's census of call sites; Phase 3B P2 shrinks this to the guarded client |
| `akesis-raw-github-api-endpoint` | The GitHub API host is referenced only by approved client modules |
| `akesis-route-takes-raw-workspace-id` | Routes take `scope: Scope`, never a raw `workspace_id` |
| `akesis-payload-workspace-id` | `workspace_id` is never read from a payload dict |
| `akesis-sql-built-from-strings` | SQL uses bound parameters |
| `akesis-transaction-across-network-io` | No HTTP or token minting inside `async with session.begin()` |
| `akesis-migration-weakens-integrity` | `upgrade()` never drops/disables triggers, `akesis_*` functions or constraints |
| `akesis-secret-in-log-call` | No secret-named keyword argument passed to a logger |
| `akesis-automatic-merge` | No GitHub merge endpoint in application code |

Not automated (reviewed by checklist): historical ownership read from the generation snapshot
rather than the mapping (needs Phase 3B P2 code to anchor a rule), secrets in CI artifacts, and
tenant-scoping of queries that do not pass through a route. Existing pytest guards stay
authoritative for runtime behaviour: the ADR-0010 census, `test_read_api_security.py`,
`test_webhook_security.py`.

## CodeRabbit

`.coderabbit.yaml` is ready and inert. It sets an assertive profile with severity/evidence/test
instructions per path, disables every automated-change feature (unit-test generation, autofix,
CI fix, merge-conflict resolution, auto-approval), and disables its Ruff/Semgrep/gitleaks runs
that CI already covers.

Connecting it is a manual decision for a repository admin, because CodeRabbit is a third party
that reads the code and PR content: install the CodeRabbit GitHub App from
`https://github.com/apps/coderabbitai`, choose *Only select repositories* → `crlabs-ai/akesis`,
then open a PR and confirm it picked up `.coderabbit.yaml` (its walkthrough shows the config).
Do not make its status a required check until its signal-to-noise has been reviewed on a few PRs.

## OWASP ZAP (prepared, not enabled)

Only against a target the project owner has authorized in writing, never production or a third
party. Passive baseline only (spiders and observes, sends no attack payloads):

```bash
# Local example: API and console served same-site on http://127.0.0.1:8080
docker run --rm --network host -v "$PWD/zap:/zap/wrk:rw" zaproxy/zap-stable:2.17.1 \
  zap-baseline.py -t http://127.0.0.1:8080 -r zap-baseline.html -I
```

`-I` reports without failing. Authenticated scanning needs a dedicated test account and session;
add it with the staging definition. A CI job is added only once a staging URL, its owner and the
authorization are documented here.

Manual testing that scanners cannot replace: cross-tenant access with two real accounts (every
`/v1/workspaces/{id}/...` route with the other tenant's ids), role downgrade and removal mid-
session, CSRF on every state-changing route, installation unlink/relink while jobs are in flight,
forged and replayed GitHub/Slack webhooks, hostile CI logs (prompt injection, archive bombs),
and executor socket access from a non-allowlisted UID.

## Baseline status: first CI run, findings open

The first GitHub run was on PR #15 on 2026-12-28
([security](https://github.com/crlabs-ai/akesis/actions/runs/52352796561),
[CodeQL](https://github.com/crlabs-ai/akesis/actions/runs/52352796778)); summary in
[`assurance-progress.md`](assurance-progress.md):

| Item | Status |
|---|---|
| GitHub jobs | CodeQL (actions, javascript-typescript, python), gitleaks (full history), Akesis Semgrep rules and Trivy validator image passed. Trivy filesystem failed |
| Findings | 8 high or critical dependency findings in `uv.lock` and `web/package-lock.json`, to be fixed by upgrade, not suppressed |
| Local scanners | Semgrep, gitleaks, Trivy and pip-audit were **not installed** at the last check, so no local scan has run, including `semgrep --test` of the rule fixtures |
| Verified statically | Workflow and rule YAML parses; actions pinned to commit SHAs; scanner images pinned by digest; workflow permissions inspected; Semgrep path census matches today's `src/` call sites |

Triage each finding (fix, or suppress with review) before any job becomes required.
