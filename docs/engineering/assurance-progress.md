# Engineering assurance — progress ledger

Status of the Engineering Assurance V1 work (branch `chore/engineering-assurance`, based on `5078e44`).
Last verified 2026-12-29. This is a summary: it records results and open risks, not the step-by-step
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

## Verification (2026-12-29)

| SHA-256 prefix | File |
|---|---|
| `36992900` | `.claude/settings.json` |
| `b0d616b2` | `.claude/hooks/guard_bash.py` |
| `b8a2a062` | `.claude/hooks/guard_edit.py` |
| `99633f08` | `tests/unit/test_claude_bash_guard.py` |
| `5b339091` | `tests/unit/test_claude_edit_guard.py` |

### Automated tests

| Check | Result |
|---|---|
| `pytest -q -rs --cov=src tests/` with a disposable `akesis_test` database (migrated to `0011`) and `AKESIS_REQUIRE_DOCKER_TESTS=1` | **2824 passed, 0 skipped**, 2 warnings. Includes integration and benchmark tests |
| Hook tests (part of the run above) | Bash guard 1037, Edit guard 99 |
| `ruff check .`, `ruff format --check .` | passed |
| `mypy .` (what CI and `AGENTS.md` run) | 149 files, no issues |
| `mypy src` | 64 files, no issues |
| `mypy --strict` on both hooks and their tests | 4 files, no issues |
| Bash guard verdicts, before vs after the 2026-12-29 fixes, 1136 command strings from the tests | 38 stricter, 0 weaker |
| Slowest adversarial Bash hook input | about 0.9 s against a 5 s timeout, on one machine. The tests time the hook process against 2.5 s |

A manual pattern search of the new files found no real credentials. It is not a scanner run.

### Live enforcement

One fresh headless Claude Code session (2.1.358, default permission mode, hook events on), run
before the 2026-12-29 fixes and not repeated:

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
| 2026-12-28 | Variables that make Git or `less` run a program | Fixed with tests |
| 2026-12-28 | First CI run (PR #15) and an automated security review of the commit | See below |
| 2026-12-29 | Fixes for the review's seven findings and the five CI test failures; verification above | — |

## Known limitations

The Bash guard judges a command string. It does not cover these categories:

* What scripts, build tools, test runners and repository hooks do internally.
* Environment or option settings that change which program runs or which repository is used.
* Some Git features that launch other programs.
* File writes through tools or bulk copies it does not model.
* Code that an interpreter reads from a pipe or a script file, and commands embedded in the
  scripting language of text tools.
* Indirect reads of secrets, and behaviour on remote machines.
* Platform differences: pager settings specific to macOS are not guarded (deferred, the target is
  Linux), and path matching assumes a case-sensitive filesystem.

The Edit guard covers only Claude Code's file tools. Neither hook covers MCP servers, editors or other
processes. A hook that times out is documented not to block the call (not verified here).

These hooks provide defence in depth, not isolation. Stronger protection requires operating-system
permissions, sandboxing and appropriate controls at external execution boundaries. Remote systems
require their own protections.

## CI on PR #15 (first run, 2026-12-28, before these fixes)

| Check | Result |
|---|---|
| CodeQL, gitleaks (full history), Akesis Semgrep rules, Trivy validator image, frontend | passed |
| Lint, type check and test | 5 failed, 2766 passed. Four hook timing tests measured coverage tracing; one assumed Git's default pager is `less` (Debian and Ubuntu use `pager`). Both fixed |
| Trivy filesystem | failed: 8 high or critical findings in `uv.lock` and `web/package-lock.json`, which this branch does not change |

## Not run and open

* CI has not run on the 2026-12-29 fixes.
* The dependency findings above need an upgrade on `main`; they are not suppressed here.
* Live checks: the Edit/Write hook (check `/hooks`, then confirm a harmless edit to
  `.claude/settings.json` is denied), the approval dialog, `/status` and `/tasks`.
* ADR-0013 is accepted but not implemented on this branch; review rules that depend on it are marked
  pending.
* CodeRabbit is not connected (it sends source to a third party).

## Commit scope

Add files by explicit path, never `git add -A`: the files under "What this adds" and `.gitignore`.
`.claude/settings.local.json` is personal and ignored by the repository `.gitignore`.
