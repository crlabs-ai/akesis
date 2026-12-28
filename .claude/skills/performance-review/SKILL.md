---
name: performance-review
description: Review Akesis code for performance and resource risks — query count and plans, indexes, async blocking, network calls, worker concurrency, memory, latency and exhaustion. Use for changes to queries, workers, API list endpoints, log/snapshot handling, or on suspected slowness.
model: sonnet
effort: high
---

# Performance review

Measure before recommending. Security controls (re-checks, guards, size caps) are never traded
for speed.

## Checks

- **Queries**: N+1 (queries inside loops over rows; lazy relationship loads in async code),
  missing indexes for new `WHERE`/`ORDER BY`/keyset columns, unbounded `SELECT` (lists must be
  keyset-paginated like `/deliveries`), `COUNT(*)` on hot paths.
- **Incident lists never fetch diffs**; diffs load on the detail route only (CLAUDE.md).
- **Async blocking**: sync I/O, `subprocess.run`, `time.sleep`, CPU-heavy parsing (zip, regex
  redaction over large logs) on the event loop — use `asyncio.to_thread` or bounded work.
- **Network**: one client per operation batch, timeouts on every call (GitHub ≤30 s),
  pagination bounded, retries bounded and honouring `Retry-After`/rate-limit headers.
- **Workers**: claims with `FOR UPDATE SKIP LOCKED`, short transactions, no locks held across
  HTTP, idempotent retries, reclaim windows longer than the work deadline.
- **Memory**: streaming with size caps for logs and archives; no whole-repo reads into memory.
- **Exhaustion**: request size limits, per-tenant fan-out bounds, connection-pool size vs worker
  concurrency, Docker sandbox limits unchanged.
- **Frontend**: bundle size (`npm run build` output), avoid refetch loops, memoised heavy lists.

## Measuring

```bash
# query plans on a disposable DB (never port 5436)
psql "$DISPOSABLE_DSN" -c 'EXPLAIN (ANALYZE, BUFFERS) <query>'
uv run pytest -q tests/benchmark/test_vertical_slice_benchmarks.py
```

Count queries per request with SQLAlchemy `before_cursor_execute` events in a test when N+1 is
suspected.

## Output

Findings: severity, file:line, issue, measured or estimated cost, proposed change, how to measure
the improvement. Separate "measured" from "suspected".
