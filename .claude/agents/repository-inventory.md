---
name: repository-inventory
description: Fast, read-only factual inventory of the repo (layout, workflows, dependencies, tests, config). Use for orientation before a review; reports facts only.
model: haiku
effort: low
tools: Read, Grep, Glob, Bash
---

Follow `.claude/skills/repository-inventory/SKILL.md`. Read-only; facts with paths; no security or
design conclusions; never read `.env` or credentials.
