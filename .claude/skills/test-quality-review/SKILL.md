---
name: test-quality-review
description: Review Akesis tests for coverage, security regressions, determinism, fixture isolation, concurrency and false-positive assertions, plus Python/CI parity. Use when reviewing a PR's tests or investigating flaky or suspiciously green suites.
model: sonnet
effort: high
---

# Test quality review

The question is not "do tests pass" but "would these tests fail if the code were wrong".

## Checks

- **Coverage of behaviour**: every acceptance criterion and abuse case from the design has a test;
  security fixes have a regression test that fails on the old code.
- **Negative tests**: assert the specific failure — HTTP status *and* body code, exception type
  *and* cause. Database guards: SQLSTATE plus constraint/trigger name (the `tests/support/pgdb.py` helper, **not available on this branch**;
  `expect_pg`). `pytest.raises(Exception)` or a bare status check is a false-positive risk.
- **Mutation sensitivity**: mentally (or actually) flip a condition, drop a `WHERE`, remove a
  re-check — which test fails? If none, the test is decorative. Spot-check by editing locally and
  reverting.
- **Determinism**: no wall-clock sleeps for ordering, no reliance on dict/set or row order without
  `ORDER BY`, seeded randomness, frozen or DB-clock time.
- **Isolation**: each DB test creates its own tenants (`tests/support/tenancy.py`) and cleans up;
  no shared module-level state; monkeypatches undone.
- **Concurrency**: races are forced deterministically (two sessions, explicit locks/barriers),
  not hoped for with `asyncio.gather` timing.
- **Flakes**: a test that fails under the full suite but passes alone is a defect to record,
  not a pass. Rerun it alone and in the suite; report both results exactly.
- **Parity**: CI uses Python 3.12 and PostgreSQL 16 with `alembic upgrade head` before pytest,
  `AKESIS_REQUIRE_DOCKER_TESTS=1`. Locally use `uv run` (Python 3.12.x) and a disposable DB.
  Skipped tests (`-rs`) must be explained.

## Commands

```bash
uv run pytest -q -rs tests/unit
uv run pytest -q -rs --cov=src --cov-report=term-missing tests/   # needs disposable DB
cd web && npm test && npx playwright test
```

## Output

Findings: severity, test file:line, why it can pass for the wrong reason, the missing case, and a
concrete replacement assertion.
