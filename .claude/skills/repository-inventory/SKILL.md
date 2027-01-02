---
name: repository-inventory
description: Fast factual inventory of the repo or a subtree — layout, entry points, workflows, dependencies, tests, config files. Use for orientation or before a review; reports facts only, no judgement.
model: haiku
effort: low
---

# Repository inventory

Facts only, each with a path. Do not assess security or design; hand that to the review skills.

1. `git status --short`, `git log --oneline -5`, branch and upstream.
2. Layout: `ls` top level, `src/`, `web/src/`, `alembic/versions/` (latest revision), `tests/`.
3. Entry points: API app, workers, CLI, Dockerfiles, compose files.
4. CI: `.github/workflows/*.yml` — job names, triggers, declared permissions.
5. Dependencies: `pyproject.toml`, `uv.lock`, `web/package.json`, `web/package-lock.json`.
6. Tooling config: `.semgrep/`, `.coderabbit.yaml`, `.claude/`, ignore files.

Never read `.env` or credential files. Output a short table; mark anything not checked as "not checked".
