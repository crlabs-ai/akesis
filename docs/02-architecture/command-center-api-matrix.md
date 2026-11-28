# Command Center: API-to-dashboard feature matrix

Phase 3 audit of what the console (`web/`, Vite + React) can show from the backend as it is
today (main at the PR #11 merge). The console shows only what an endpoint returns: no metric,
history or health state is drawn unless the API provides it. Endpoints are not invented here.

## Authentication and workspace boundaries
* Every `/v1/workspaces/{workspace_id}/*` route needs the `akesis_session` cookie and membership of
  that workspace, checked in PostgreSQL on each request (`tenancy.authorize`). A non-member gets
  404 (existence is not revealed); a member without the role gets 403.
* Writes also need `X-Akesis-CSRF: 1` and an allowed `Origin`.
* Tenant reads filter in SQL by the workspace's linked GitHub App installations
  (`pipelines.installation_id`, from verified provenance).
* `/health/liveness` and `/health/readiness` are public and workspace-independent.
* Approvals are Slack-only. The console has no approve, reject or execute action.

## Matrix

| Dashboard feature | Endpoint | Status | Notes |
|---|---|---|---|
| Signed-in user, workspace list, switcher | `GET /v1/me` | Supported | Selection is a preference, not a credential |
| Workspace create / rename / leave | `POST /v1/workspaces`, `PATCH`, `POST …/leave` | Supported | |
| Linked GitHub installations | `GET …/installations` | Supported | Source of truth for "connected" |
| Find / link / sync / unlink installation | `GET …/installations/available`, `POST …/installations`, `POST …/{id}/sync`, `DELETE …/{id}` | Supported | Owner or admin; ownership verified with GitHub |
| Connected repositories and count | `GET …/repositories` | Supported | Count is the list length |
| Recent incidents | `GET …/incidents?limit&offset` | Partial | No total count, no server-side search or filter, no severity field |
| Incident detail: logs, failure signal, diagnosis, fix proposal, unified diff, validation output, PR link | `GET …/incidents/{id}` | Supported | Full diff only on this route |
| Incident timeline | `created_at`, `updated_at` | Partial | No per-stage event history |
| Remediation pipelines | `GET …/pipelines?limit&offset` | Partial | Status per pipeline; no per-stage timings, no totals |
| Engine stage distribution (Overview) | derived from `pipelines[].status` | Supported for a sample | Labelled "newest N"; not a fleet-wide figure |
| GitHub workflow runs, jobs, run history | none | Missing | Akesis stores only failing runs it ingested |
| Pending approvals | `approval_status` on incidents, `awaiting_approval` on pipelines | Partial | Status only |
| Approval history: approver identity, attestation, decision time, revoked | none | Missing | Data exists in `approvals`; no read endpoint |
| Remediation hold per approval (`execution_status = held`, `remediation_hold`) | none | Missing | The hold is unconditional in code (`require_verified_provenance`); shown as policy |
| Webhook deliveries: retrying, exhausted, provider hold, attempts, next retry, error code | `GET …/deliveries?status&limit&cursor` | Supported | Operator-relevant states only; no success history |
| API health | `GET /health/liveness`, `GET /health/readiness` | Supported | Process only; readiness does not query the database |
| PostgreSQL, retry worker, validation executor, GitHub App, Slack health | none | Missing | Shown as "Not reported by the API" |
| Members, roles, invitations | `GET/PATCH/DELETE …/members`, `…/invitations`, `/v1/me/invitations` | Supported | |
| Slack approver mapping and attestation | `PUT …/members/{id}/slack`, `slack_mapped_by_login`, `slack_mapped_at` | Supported | Owner attestation, not verified Slack identity |

## Backend work the full Command Center needs (not started)
1. Approval history read endpoint (approver, Slack user, attestation, decision, timestamps,
   execution status and hold code), workspace-scoped.
2. Health endpoint that reports database reachability, worker heartbeat, executor reachability
   and GitHub/Slack configuration state, without exposing secrets.
3. Incident and pipeline totals plus server-side filters (status, repository, category).
4. Per-pipeline stage history (timestamps per transition) for timelines.
5. Workflow run history, if the product decides to show runs that did not fail.

## Components kept
`services/api.ts`, `services/session.ts`, `useWorkspaceData`, `useWorkspaceReload`,
`ApiErrorPanel`, `StatusBadge`, `UnifiedDiffViewer`, `DockedTerminal`, `PipelineStageGraph`,
`CommandPalette`, `CopyButton`, `Skeleton`, `InstallationsSection`, `design/components/*`.
