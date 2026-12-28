---
name: task-model-routing
description: Decide which model and effort a task needs (Opus, Sonnet or Haiku) and when to escalate. Use when starting a task, delegating to a subagent, or unsure whether a task is security- or architecture-sensitive.
model: sonnet
effort: medium
---

# Task model routing

Default to **Sonnet**. State the choice and the reason in one line before delegating. Never claim a
model ran unless the runtime shows it (`/status`, `/tasks`, agent transcript).

| Model + effort | Use for |
|---|---|
| **opus, high** | Architecture, threat modelling, security architecture, pentest-result analysis, authn/authz, multi-tenant isolation, migration design, cryptography, races and concurrency security, hard root-cause analysis, independent security review, release assessment |
| **sonnet, medium/high** | Feature and API work, business logic, tests, bug fixes, refactors, performance work, frontend, integration tests, routine review |
| **haiku, low** | Repo inventory, simple searches, summaries, changelogs, formatting, mechanical docs, metadata checks |

## Escalate to Opus when

- the task touches security, tenancy/data ownership, migrations, ADR-0010 gates or architecture;
- there is significant uncertainty, or a low-tier task finds a serious security/architecture issue.

## Rules

- Haiku is never the sole reviewer of security-critical work.
- Implementers do not review their own security-sensitive changes: delegate to `security-auditor` or
  `independent-code-reviewer` (Opus, read-only).
- Two agents never edit the same file; only `implementation-engineer` writes application code.
- Switch the main session with `/model sonnet|opus|haiku|opusplan`.
