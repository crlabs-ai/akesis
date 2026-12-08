# ADR-0013: Immutable Installation Link Generations and Tenant-Owned Records

## Status
Accepted. Approved by the project owner. This ADR **amends only the tenancy derivation portion of
ADR-0012** (see "Scope of the amendment"). It is a design decision: no part of it is implemented
yet, and ADR-0010 is unchanged.

## Date
2026-12-08

## Context
ADR-0012 derives tenancy from the **current** `github_installations` row: a pipeline belongs to
whichever workspace links its installation *now*. Unlinking deletes that row and a later link
inserts a new one that remembers nothing. Three problems follow:

1. A verified delivery for an installation that no workspace has linked still creates a pipeline.
   Webhook admission never reads `github_installations` or `workspace_repositories`.
2. Such orphan incidents become visible to whichever workspace links the installation later.
3. Unlinking and relinking to a different workspace transfers every historical record to it.

Ownership therefore cannot be audited, and a composite foreign key to the mutable mapping would
not make it safe. Workflow runs that did not fail are also not recorded, and there is no bounded
handling of a signed webhook claim that disagrees with what GitHub reports for the same run.

## Decision

### 1. Installation link generations
* Every link of an installation is recorded as an immutable **generation**
  (`installation_link_generations`) with its own `link_id`. At most one generation per
  installation is open.
* Generations are maintained **only by database triggers** on `github_installations`, so old code,
  new code and manual SQL produce the same history. A generation is open if and only if its
  mapping row exists (a deferred constraint checks this at commit).
* A generation can be closed only by deleting its mapping row, or by the explicit uninstall
  transition `akesis_uninstall_installation`. That transition requires **two authoritative HTTP
  404 responses** from `GET /app/installations/{id}` (App JWT), recorded at least **60 seconds
  apart**, with no active or suspended observation in between. Other errors (401, 403, 5xx,
  network) are not evidence. Direct closure while the mapping exists, reopening, editing a closed
  generation, `DELETE` and `TRUNCATE` are refused.
* Timestamps that establish ownership come from the **database clock** (`clock_timestamp()`),
  stamped by triggers that overwrite any application-supplied value. Application-clock values
  (`received_at`, `processed_at`, `updated_at`, `pipelines.created_at`, a claimed link time) are
  never proof of historical ownership.

### 2. Tenant-owned records
* Pipelines and workflow history record `(workspace_id, link_id, installation_id)` at admission.
  A composite foreign key to the **immutable generation row** (not to the mutable mapping) and an
  immutability trigger prevent any change, including NULL-to-value adoption.
* Tenant reads filter on `workspace_id`. Unlinking never transfers records: a relink creates a new
  generation, and records stay with the workspace that owned them.
* **Legacy records** whose ownership cannot be proven from database-clock evidence remain
  **unassigned and invisible to every tenant endpoint**. They are never adopted from the current
  installation mapping.
* Backfill is reported before anything is applied. Only records proven by database-clock evidence
  (tier A) are eligible. Circumstantial evidence from application clocks (tier B) is **report-only**.
  The migrations never assign ownership, and **no backfill is applied without a separate review
  and authorization.**

### 3. Ingestion fails closed
* The workspace is resolved only from the active generation, inside the admission transaction,
  with the mapping and generation rows locked `FOR SHARE` in a fixed order. No workspace ID in a
  webhook payload is read.
* A delivery is **bound at first resolution to its generation and never re-resolved.** If that
  generation closes before admission, the delivery is rejected. It is never admitted under a
  newer generation belonging to another workspace.
* The event repository (and a different source repository) must be linked, by immutable
  repository ID. Unlinked installations and repositories, and suspended installations, are
  **terminally rejected and audited, with no incident and no history row.** The public response
  is HTTP 202 with a generic body that exposes no rejection detail. Permanent link failures are
  never retried automatically.
* An application-level body cap applies before the body is fully read: **1 MiB by default,
  configurable within a validated maximum of 25 MiB**; larger bodies get HTTP 413.

### 4. Workflow history and incidents
* Completed workflow-run outcomes are stored in `workflow_runs`, distinct from incidents, with
  allowlisted metadata only (no raw payload, no secrets). Delivery-level (`delivery_id`) and
  semantic (`installation:repository:run:attempt`) idempotency are kept. Each attempt is an
  independent insert-only row, so an older attempt can never overwrite newer state.
* Classification: `failure` and `timed_out` are incident-class. `action_required` is history with
  an attention indicator. `success`, `cancelled`, `skipped`, `neutral` and `stale` are history.
  **`startup_failure` and any unknown conclusion are stored as unclassified** until the real
  `workflow_run` event and API representation are confirmed. A failing run with a null
  `head_branch` is history with attention, never an incident.
* **Incident-class runs require full provenance verification.** The re-fetched run must agree
  with the signed payload on status and conclusion; a mismatch never creates an incident.
  Non-incident history is stored as `signed_claim`, which is **never verified provenance and
  never remediation input**.
* The verifier uses the attempt-specific endpoint
  `GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt_number}` with a strict
  response validator: required identity, repository, SHA, `status` and `conclusion` fields are
  validated; `run_attempt` must equal the signed attempt **when supplied** and its absence alone
  is not a rejection; a genuine schema deviation fails closed (`github_schema_unexpected`).
* **Bounded consistency re-checks** apply when GitHub reports the run as not yet settled or
  disagrees with the signed conclusion: the initial verification is check 0, followed by at most
  **three re-checks** (**at most four fetches in total**) after delays of **15, 30 and 60
  seconds**, inside a **15-minute** deadline
  anchored at the database-clock `first_seen_at` (or the replay request time). They are executed
  through the existing retry system and consume its attempt budget. Exhaustion is a terminal
  rejection (`run_state_unsettled` or `run_conclusion_mismatch`) and creates no record.

### 5. Outbound GitHub authorization
* One guarded GitHub client is the only code that constructs a GitHub HTTP client or mints an
  installation token. Its **guard** is a single database read at `READ COMMITTED`, executed
  immediately before every request. It is the **authorization linearization point**: a guard that
  begins after an unlink commits is always denied, so no new operation is authorized after unlink.
* An operation authorized before the unlink may finish (exposure is bounded by the request
  timeout), but its **result cannot be persisted or admitted** after the generation is inactive or
  the installation is suspended; persistence re-checks under the same locks and discards it.
* No GitHub API call, approval or remediation action may use an inactive generation. Job claims,
  approval checks and retries enforce the same rule. Pending approvals on an inactive generation
  are held. Two narrowly defined variants exist: a read-only state-refresh client (the only
  caller allowed while suspended) and a link-flow client for the user-authority calls that happen
  before a generation exists.

### 6. Suspension and reconciliation
* The installation's current suspension state is explicit data on the mapping row, with an
  append-only observation log. It is set **only from authoritative REST reads**.
* `installation` and `installation_repositories` webhook events are **hints**: any such event for
  a linked installation only enqueues a coalesced REST refresh or full repository re-sync. Event
  action strings are stored as opaque text and **never branched on**.
* **Hourly reconciliation** refreshes every active generation, so undelivered events cannot leave
  stale state. A suspended installation fails the guard. Out-of-order observations cannot
  overwrite newer ones.

### 7. After unlink
The owning workspace keeps **read-only** access to its historical records. Mutating actions,
approvals and any GitHub call require an active generation.

### 8. Replay of rejected deliveries
* Only a workspace **OWNER or ADMIN** may replay, and only terminal **`repository_unlinked`** or
  **`installation_suspended`** rejections. Replay becomes available for a suspended installation
  only after an authoritative REST observation shows it unsuspended.
* **At most three replays per delivery**, enforced by a database constraint.
* Replay is never automatic. It requires current authorization, the repository now linked, the
  **same still-active generation**, fresh provenance verification, an idempotency key and an
  audited actor and reason. It rebuilds verification input from persisted allowlisted identity
  fields (no raw payload is kept). An incident can never be transferred between workspaces.
* **Pre-ownership `installation_unlinked` deliveries are never replayable.** They have no
  generation and no workspace, are never adopted by a later link, appear in no tenant listing,
  and are purged on schedule. Recovery is a new workflow run.

### 9. Retention
* Non-incident workflow history, rejection audit and replay audit are retained **90 days**, from
  the later of the database-clock `first_seen_at` and the latest replay completion.
* **Incident-linked records are never purged.** Their retention requires a separate policy
  decision, and that purge stays disabled until then.
* Purging deletes children before parents, one batch per transaction, locking the delivery row
  first: `workflow_runs`, then `webhook_replays`, then `webhook_events`. Observation-log rows
  reference deliveries with `ON DELETE SET NULL`. Generations are never purged while referenced.

## Scope of the amendment
This ADR amends **only** the tenancy derivation portion of ADR-0012: the first bullet of
"4. Tenancy follows the GitHub App installation" (a pipeline belongs to the workspace that links
its installation *now*), together with the dependent statements that repository reads filter by
the workspace's installations (section 5) and that unlinking "stops their pending approvals"
(section 6), which become the generation-based rules above. ADR-0012 itself is not edited.

**Preserved unchanged from ADR-0012:** GitHub sign-in (PKCE, Authlib), server-side sessions,
workspaces and roles, invitations, the installation **link authorization** requirements
(OWNER/ADMIN, visibility is not authority, account and organization-owner verification, the
App-issued token ownership check), the rule that an installation belongs to at most one workspace
at a time (now: at most one open generation), `tenancy.authorize()` as the only scope issuer,
non-members getting 404, owner-attested Slack approver mapping, and removal of the global read
token.

## Unchanged
ADR-0010 and `require_verified_provenance()` remain unconditional and blocking. This ADR adds no
remediation, approval, execution, pull-request or auto-merge path, and it relaxes none of the
ADR-0010 removal conditions. The new checks run in addition to the hold.

## GitHub events and operational prerequisites
The project owner states that `installation` and `installation_repositories` are delivered
automatically to GitHub Apps, and that `workflow_run` must be explicitly selected and needs the
Actions read permission. These statements are **recorded as owner-stated and have not been
independently confirmed from GitHub's documentation**. The design does not depend on them:
reconciliation is authoritative, and a missing `workflow_run` subscription means no ingestion.

The following checks are **unresolved and must be completed by an operator before the dependent
step**, without this ADR changing any GitHub setting:
* GitHub App settings show Actions: Read-only and the Workflow run event subscribed.
* The App's Recent Deliveries show `installation` and `installation_repositories` events.
* A live capture of an attempt-endpoint response confirms the response schema, including whether
  `run_attempt` is present.
* A real `workflow_run` sample confirms the conclusion values, including `startup_failure`.
* The incident-linked retention policy is decided (blocks only that part of retention).
* The dry-run count of legacy records that will become invisible is reviewed before the read
  switch.

## Consequences
### Positive
* Cross-tenant transfer and orphan adoption are structurally prevented, and ownership is auditable.
* Unlink and relink are safe, and historical records remain with their original workspace.
* Failures are separated from workflow history, and signed claims are checked against GitHub.
* Out-of-order and duplicate deliveries, and in-flight work at unlink, have defined behavior.

### Negative / Limitations
* Legacy records with unprovable ownership disappear from tenant views. Because no application
  clock counts as proof, almost every record created before the migration is expected to be
  unassigned.
* Unlinking no longer hides history from its owner, which changes ADR-0012's behavior.
* **Shared database role limitation.** The API and the worker use one database role
  (ADR-0010, additional removal blockers, item 4). A table owner can disable triggers, so the
  trigger and constraint guarantees protect against application bugs and old clients but are
  **tamper-evident, not tamper-proof, against a compromised application role.** Real separation
  needs a distinct migration-owner role and per-process roles, which is outside this ADR.
* A call authorized just before an unlink can still complete (bounded by the request timeout);
  its result is discarded, but the call itself is not recalled.
* A new mandatory guarded client, several triggers and new tables add implementation and test
  surface.

## Implementation notes
Implementation is a separate, phased effort and is not authorized by this ADR alone. Order:
schema and triggers (expand), guarded client and suspension, ingestion gate and body cap, attempt
verifier, workflow history and installation handlers, dry-run report, replay, then the read
switch and non-incident purge. Migrations use an expand-then-switch sequence so old code keeps
working while triggers preserve generation history. Rolling back the new tables is destructive
for link history, replay audit and workflow history and requires an export first.

## Alternatives considered
* **Gate-only change with no schema change:** rejected. It leaves orphan adoption and relink
  transfer.
* **A composite foreign key to the mutable installation mapping:** rejected. A relink could
  silently re-point rows to another workspace.
* **Application-written generations:** rejected. Old clients and manual SQL would diverge from
  the history; triggers are the single writer.
* **Holding a database lock across the outbound HTTP call (or a lease row per call):** rejected.
  It keeps a transaction open over network I/O, or adds write load without stopping an in-flight
  call. The per-call guard and discard-on-write bound the exposure instead.
* **Treating installation events as authoritative:** rejected. Events can be undelivered or
  reordered; authoritative REST reads converge.
* **Adopting legacy records from the current mapping or application clocks:** rejected. It would
  assign ownership that cannot be proven.
