# Model routing

Claude Code is set up so each task uses the model that fits it. Aliases only (`opus`, `sonnet`,
`haiku`); no version IDs are pinned. The routing policy itself lives in
`.claude/skills/task-model-routing/SKILL.md`.

## Main session

The repository does not set a main-session model. Sonnet is the recommended default. To keep a
personal choice, set `"model"` in `.claude/settings.local.json`, which the repository `.gitignore`
excludes.

Switch any time: `/model opus`, `/model sonnet`, `/model haiku`, `/model opusplan` (Opus plans,
Sonnet executes; check it appears in your `/model` picker for the installed version).

## Skills

Invoke with `/<name>`.

| Skill | Model | Effort | Purpose |
|---|---|---|---|
| `pre-implementation-review` | opus | high | Design + threat model before code |
| `secure-code-review` | opus | high | Security review of a diff |
| `database-migration-review` | opus | high | Alembic/PostgreSQL integrity and rollback |
| `independent-code-review` | opus | high | Adversarial diff review |
| `release-security-review` | opus | high | Go/no-go release report |
| `performance-review` | sonnet | high | Queries, workers, resources |
| `test-quality-review` | sonnet | high | Would the tests fail if the code were wrong |
| `task-model-routing` | sonnet | medium | Pick a model for a task |
| `repository-inventory` | haiku | low | Facts about repo layout |
| `documentation-assistant` | haiku | low | Mechanical doc upkeep |

## Agents (`.claude/agents/`)

| Agent | Model | Effort | Tools (enforced) | Intended role (instruction only) |
|---|---|---|---|---|
| `security-auditor` | opus | high | Read, Grep, Glob, Bash | review, no writes |
| `software-architect` | opus | high | Read, Grep, Glob, Bash | review, no writes |
| `database-migration-reviewer` | opus | high | Read, Grep, Glob, Bash | review, no writes |
| `independent-code-reviewer` | opus | high | Read, Grep, Glob, Bash | review, no writes |
| `implementation-engineer` | sonnet | high | Read, Grep, Glob, Edit, Write, Bash | the only agent meant to edit application code |
| `performance-engineer` | sonnet | high | Read, Grep, Glob, Bash | review, no writes |
| `test-reliability-engineer` | sonnet | high | Read, Grep, Glob, Bash | review, no writes |
| `repository-inventory` | haiku | low | Read, Grep, Glob, Bash | inventory, no writes |
| `documentation-assistant` | haiku | low | Read, Grep, Glob, Edit, Write | edit `docs/engineering/` only |

Only the `tools:` list is enforced. Reviewers lack Edit/Write, but Bash can still write, move or
delete files, so "no writes" depends on the agent following its instructions. Likewise nothing
restricts `documentation-assistant`'s Edit/Write to `docs/engineering/` or stops another agent
editing application code. Reviewers can therefore conflict with the implementer if they ignore
their instructions: run them on a clean tree and check `git status` afterwards. Run independent
reviews as separate agents so they start with a clean context.

## Escalate to Opus when

Security, tenancy/data ownership, migrations, ADR-0010 gates, architecture, or real uncertainty.
Haiku is never the sole reviewer of security-critical work.

## Overrides

Do not set `CLAUDE_CODE_SUBAGENT_MODEL_FORCE`. `CLAUDE_CODE_SUBAGENT_MODEL`, `ANTHROPIC_MODEL` and
`ANTHROPIC_DEFAULT_*_MODEL` env vars can override agent frontmatter; check they are unset before
relying on the routing above.

## Verifying at runtime

Valid frontmatter does not prove routing; only the model reported at runtime does. Evidence so far
(stream-json transcripts of headless runs, details in `assurance-progress.md`):

| What | Result |
|---|---|
| `security-auditor` | `claude-opus-5-5` as a subagent (2026-12-10) and as the session agent via `--agent` (2026-12-14) |
| `independent-code-reviewer` | `claude-opus-5-5` via `--agent` (2026-12-14) |

Not verified: the `/tasks` display; whether `model` in **skill** frontmatter changes the model; whether
`effort` frontmatter (agents or skills) has any effect; the other seven agents.
