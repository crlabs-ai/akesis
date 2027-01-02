# Secure Development Lifecycle

How every Akesis feature moves from idea to merge. It complements `AGENTS.md` (authority and
stop conditions) and `docs/03-engineering/definition-of-done.md`; it does not replace them.

Passing every scanner and review below does not prove a change is secure. The process reduces
risk and leaves evidence; humans still own the decision.

## The workflow

| # | Step | Who / tool | Output |
|---|------|-----------|--------|
| 1 | Requirements | Project owner | Problem, non-goals, acceptance criteria |
| 2 | Architecture review | `pre-implementation-review` skill, `software-architect` agent | Design proposal |
| 3 | Threat model | `threat-modeling-template.md` | Trust boundaries, assets, threats |
| 4 | Abuse cases | same template | Attacker stories, each with a test |
| 5 | API and data contract | design proposal | Routes, models, response allow-lists |
| 6 | Database and migration plan | `database-migration-review` skill | Lock inventory, rollback plan |
| 7 | Performance expectations | `performance-review` skill | Budgets, query plans to check |
| 8 | Test strategy | `test-quality-review` skill | Test list mapped to criteria and abuse cases |
| 9 | **Human review of the design** | Project owner | Approval or changes — implementation waits for this |
| 10 | Implementation | Developer / Claude | Smallest change that meets the design |
| 11 | Automated scans | local: Ruff, MyPy, pytest, Semgrep; CI: all jobs | Results quoted exactly |
| 12 | Independent review | `independent-code-review` + `secure-code-review` skills, `security-auditor` / `test-reliability-engineer` agents, CodeRabbit (once connected) | Findings table |
| 13 | Pull-request CI | `.github/workflows/ci.yml`, `codeql.yml`, `security.yml` | Green required checks, reviewed reports |
| 14 | Merge approval | Human maintainer | Merge. Never automatic. |

Steps 2–8 can be one document for small changes; a one-line fix can skip to step 10 but never
skips 11–14. Anything touching auth, tenancy, GitHub/Slack integration, webhooks, tokens, the
executor, migrations or remediation gates gets the full workflow.

## Severity policy

| Severity | Meaning (examples) | Merge rule |
|---|---|---|
| Critical | Cross-tenant data access, auth bypass, secret exposure, remediation without the ADR-0010 release conditions, remote code execution | **Blocks merge.** Fix before merge. No acceptance path. |
| High | Exploitable with preconditions, missing authorization re-check, integrity weakening, unbounded resource use reachable by users, high/critical dependency CVE in a reachable path | Fix, **or** documented acceptance in the PR: owner, reason, compensating control, expiry date. Reviewer must agree explicitly. |
| Medium | Defence-in-depth gaps, information disclosure of low-value data, missing negative test | Fix or file a tracked issue linked from the PR. |
| Low / info | Hardening ideas, style | Optional. |

Scanner severities are inputs, not verdicts: a reviewer re-rates each finding for Akesis
(reachability, tenant impact). A downgrade needs a one-line reason in the PR.

## False positives and suppressions

A suppression is a reviewed code change, never a silent setting:

- **gitleaks**: one fingerprint per line in `.gitleaksignore`, with the reason in the header
  comment. Never path- or rule-wide.
- **Trivy**: one ID per line in `.trivyignore`, each preceded by `# <reason>, <reviewer>, expires
  <YYYY-MM-DD>`.
- **Semgrep**: `# nosemgrep: <rule-id> -- <reason>` on the line. Changing a rule's census
  (`paths.exclude`) needs the same review as code in that path.
- **CodeQL**: dismiss in the GitHub Security tab with reason "false positive" or "won't fix" and a
  comment; the dismissal is audited there.

Suppressions are re-checked at each `release-security-review`.

## Using the skills and agents

Skills live in `.claude/skills/`, agents in `.claude/agents/`; both load automatically in Claude
Code for this repository.

- Invoke a skill: type `/pre-implementation-review` (or any skill name), or ask "run a secure code
  review of this diff". Claude also selects them from their descriptions.
- Invoke an agent: ask "use the security-auditor agent to audit `git diff origin/main...HEAD`".
  Reviewers report; the author fixes.
- Permissions are partly enforced, partly instruction only:
  - **Enforced by the `tools:` list:** the six review agents (`security-auditor`, `software-architect`,
    `database-migration-reviewer`, `independent-code-reviewer`, `performance-engineer`,
    `test-reliability-engineer`) and `repository-inventory` have no Edit/Write tools.
  - **Not enforced:** those agents all have Bash, which can write, move or delete files. "Read-only" for
    them is an instruction in the agent file, not a technical restriction.
  - `implementation-engineer` and `documentation-assistant` have Edit and Write with no path limit.
    "Only `implementation-engineer` edits application code" and "`documentation-assistant` edits
    `docs/engineering/` only" are instructions, not enforced boundaries.
- Run agents in parallel only on tasks that should not write; never point two agents at the same
  files. Check `git status` after any agent run.

## Hooks

`.claude/settings.json` registers three deterministic hooks and some permission rules:

- **SessionStart** prints the branch, `origin/main` and `git status --short`.
- **PreToolUse (Bash)** runs `.claude/hooks/guard_bash.py`. It parses the command (chains, subshells,
  substitutions, wrappers, `sh -c`, `eval`) and judges each program call. It **denies** destroying
  uncommitted work, staging everything, merging, force pushes and pushes to `main`, reading secrets,
  destructive Docker actions on the development database, broad recursive deletes, and overwriting
  the hooks or `.git`. It **asks** before commits, pushes and GitHub changes, before settings or
  variables that make Git or `less` run a program, before archive or patch extraction that could
  overwrite protected files, for anything aimed at the development database port, and for commands it
  cannot analyze. Commands it does not recognise are allowed.
- **PreToolUse (Edit|Write|NotebookEdit)** runs `.claude/hooks/guard_edit.py`, which denies edits to
  the settings and hook files, following symlinks and hard links.
- **Permission rules** deny reading common secret files and editing the hook configuration.

Both hooks run with `python3 -I`, and a hook that crashes blocks the call. They are defence in depth
against mistakes, **not a security boundary**; the categories they do not cover are listed under
"Known limitations" in `assurance-progress.md`. Live enforcement has been confirmed for the Bash hook
only, in a headless session.

To turn the Bash guard off for one session, start with `AKESIS_DISABLE_BASH_GUARD=1 claude`. To turn a
hook off permanently, remove its entry from `.claude/settings.json`. Tests:
`tests/unit/test_claude_bash_guard.py`, `tests/unit/test_claude_edit_guard.py`.

Not added, deliberately: PostToolUse test reminders (noise on every edit; the skills and CI cover
it), Stop-stage blockers (can trap a session in a loop), and any scanner run from a hook (slow).
