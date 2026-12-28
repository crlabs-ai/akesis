# Engineering assurance — progress ledger

Status of the Engineering Assurance V1 work (branch `chore/engineering-assurance`, based on `5078e44`).
Last verified 2026-12-28. This is a summary: it records results and open risks, not the step-by-step
remediation history.

## What this adds

| Area | Files |
|---|---|
| Review skills and agents | 10 skills under `.claude/skills/`, 9 agents under `.claude/agents/` |
| Hooks | `.claude/settings.json` (SessionStart status; PreToolUse on `Bash` and on `Edit\|Write\|NotebookEdit`; read and edit deny rules), `.claude/hooks/guard_bash.py`, `.claude/hooks/guard_edit.py` |
| Hook tests | `tests/unit/test_claude_bash_guard.py`, `tests/unit/test_claude_edit_guard.py` |
| CI | `.github/workflows/codeql.yml`, `.github/workflows/security.yml` |
| Scanner and review config | `.semgrep/`, `.gitleaksignore`, `.trivyignore`, `.coderabbit.yaml` |
| Documents | `docs/engineering/` |

Both hooks are defence against mistakes. Neither is a security boundary.

## Verification (2026-12-28)

| SHA-256 prefix | File |
|---|---|
| `36992900` | `.claude/settings.json` |
| `d8519eb4` | `.claude/hooks/guard_bash.py` |
| `b8a2a062` | `.claude/hooks/guard_edit.py` |
| `a387dcdf` | `tests/unit/test_claude_bash_guard.py` |
| `5b339091` | `tests/unit/test_claude_edit_guard.py` |

### Automated tests

| Check | Result |
|---|---|
| `pytest -q -rs tests/` with a disposable `akesis_test` database (migrated to `0011`) and `AKESIS_REQUIRE_DOCKER_TESTS=1` | **2771 passed, 0 skipped**, 2 warnings. Includes integration and benchmark tests |
| `pytest -q tests/unit` without a database, Python 3.13 and 3.12 (before the move to `5078e44`) | 2318 passed, 11 skipped on each |
| Hook tests (part of the runs above) | Bash guard 984, Edit guard 99 |
| `ruff check .`, `ruff format --check .` | passed |
| `mypy .` (what CI and `AGENTS.md` run) | 149 files, no issues |
| `mypy src` | 64 files, no issues |
| `mypy --strict` on both hooks and their tests | 4 files, no issues |
| Bash guard verdicts, before vs after the last two hardening rounds, 839 commands | 171 stricter, 0 weaker, function and hook process agree |
| Slowest adversarial Bash hook input | 1.23 s against a 5 s timeout, on one machine |

A manual pattern search of the new files found no real credentials. It is not a scanner run.

### Live enforcement

One fresh headless Claude Code session (2.1.358, default permission mode, hook events on):

| Command | Bash hook decision | Outcome |
|---|---|---|
| `git status`, `git diff`, `git log -3` | none | executed |
| `git log` with a `LESS` value that asks `less` to run a command (harmless payload) | ask | not executed |

**Not verified live:** the interactive approval dialog, `auto` mode, and the Edit/Write/NotebookEdit
hook and permission rules.

### Runtime model routing (2026-12-10 and 2026-12-14)

`security-auditor` and `independent-code-reviewer` reported an Opus model at runtime. The other
agents, `model` and `effort` in skill frontmatter, and the `/tasks` display are not verified.

## History

| Date | Work | Outcome |
|---|---|---|
| 2026-12-10 | Initial verification of skills, agents, hooks and CI files | Local scanners not installed |
| 2026-12-14 | Bash guard rewritten from pattern matching to a command parser; pre-commit review | Reported gaps fixed with tests |
| 2026-12-22 | Further hardening passes, hook timeout fixes, Edit/Write guard | Reported gaps fixed with tests |
| 2026-12-23 | Independent security review | Findings fixed: files planted beside the hooks, commands that overwrite protected files, Git settings that run programs, secret read rules, symlinked edit paths, notebook edits |
| 2026-12-28 | Variables that make Git or `less` run a program; fixes applied; verification above | — |

## Known limitations

The Bash guard judges a command string. It does not cover these categories:

* What scripts, build tools, test runners and repository hooks do internally.
* Environment or option settings that change which program runs or which repository is used.
* Some Git features that launch other programs.
* File writes through tools or bulk copies it does not model.
* Indirect reads of secrets, and behaviour on remote machines.
* Platform differences: pager settings specific to macOS are not guarded (deferred, the target is
  Linux), and path matching assumes a case-sensitive filesystem.

The Edit guard covers only Claude Code's file tools. Neither hook covers MCP servers, editors or other
processes. A hook that times out is documented not to block the call (not verified here).

These hooks provide defence in depth, not isolation. Stronger protection requires operating-system
permissions, sandboxing and appropriate controls at external execution boundaries. Remote systems
require their own protections.

## Not run and open

* Secret, dependency, container and Semgrep scans. The two new workflows have never run on GitHub;
  the first run is the baseline.
* Live checks: the Edit/Write hook (check `/hooks`, then confirm a harmless edit to
  `.claude/settings.json` is denied), the approval dialog, `/status` and `/tasks`.
* ADR-0013 is accepted but not implemented on this branch; review rules that depend on it are marked
  pending.
* CodeRabbit is not connected (it sends source to a third party).

## Commit scope

Add files by explicit path, never `git add -A`: the files under "What this adds" and `.gitignore`.
`.claude/settings.local.json` is personal and ignored by the repository `.gitignore`.
