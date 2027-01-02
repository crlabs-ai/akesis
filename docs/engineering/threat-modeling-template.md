# Threat Model: <feature or phase>

Copy into the design proposal (or `docs/engineering/threat-models/<feature>.md`). Keep it short;
every row must lead to a control and a test.

- **Author / date:**
- **Related ADRs:** (e.g. ADR-0010, ADR-0012, ADR-0013)
- **Scope and non-goals:**

## 1. Data flow

List each flow as `source → component → sink`, marking where it crosses a trust boundary.

Akesis boundaries: browser → API · GitHub webhook → API · Slack interaction → API ·
API/worker → GitHub API · worker → executor (Unix socket, signed jobs) · executor → Docker
sandbox · application → PostgreSQL · CI log / LLM output → diagnosis and patch validator.

| Flow | Crosses boundary | Authenticated by | Authorized by |
|------|------------------|------------------|---------------|
|      |                  |                  |               |

## 2. Assets

| Asset | Where stored | Who may read | Who may change |
|-------|-------------|--------------|----------------|
| e.g. installation token | memory only, ≤1 h | worker for one repo | GitHub |

## 3. Threats (STRIDE per flow)

| ID | Threat | Category (S/T/R/I/D/E) | Likelihood | Impact | Control | Test |
|----|--------|------------------------|-----------|--------|---------|------|
| T1 |        |                        |           |        |         |      |

## 4. Abuse cases

Write each as an attacker story with a starting position. Cover at least:

- Anonymous caller; member of another workspace; viewer trying an approver action; removed or
  downgraded member with an old session.
- Forged, replayed or reordered webhook; delivery for an unlinked or relinked installation.
- Unlink, suspension or relink while a worker job or HTTP request is in flight.
- Hostile CI log or repository content (prompt injection, path traversal, archive bomb).
- Resource exhaustion: huge payload, many pages, slow GitHub responses, retry storms.

| ID | As a … I try to … | Expected outcome | Test |
|----|-------------------|------------------|------|
| A1 |                   |                  |      |

## 5. Tenant isolation

- Where does each `workspace_id` / `link_id` used by this feature come from?
- Can any result be persisted for a workspace other than the one authorized at request time?

## 6. Residual risks

| Risk | Why accepted | Owner | Revisit by |
|------|-------------|-------|-----------|
