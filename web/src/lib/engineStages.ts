import type { PipelineSummary } from '../types/api'

/**
 * The remediation engine's stages, in order, and the backend pipeline states that sit in each
 * (src/packages/shared/models.py PipelineStatus). Verified evidence is captured on receipt, so the
 * failure and its evidence share a stage.
 *
 * Under the ADR-0010 hold, `require_verified_provenance()` refuses every stage after admission
 * (context, diagnosis, fix, validation, approval, mutation), so those stages are marked held.
 */
export const ENGINE_STAGES = [
  { key: 'failure', label: 'Failure & evidence', statuses: ['received'], held: false },
  { key: 'diagnosis', label: 'AI diagnosis', statuses: ['diagnosing'], held: true },
  { key: 'fix', label: 'Fix proposal', statuses: ['proposing'], held: true },
  { key: 'validation', label: 'Docker validation', statuses: ['validating'], held: true },
  { key: 'approval', label: 'Slack approval', statuses: ['awaiting_approval', 'approved'], held: true },
  { key: 'pr', label: 'Guarded PR', statuses: ['mutating', 'completed'], held: true },
] as const

/**
 * The worker parks a job the hold refused and records this reason on the `received` pipeline
 * (webhook_admission.py, REMEDIATION_DISABLED_REASON); older rows carry it with `failed`. It is the
 * hold working, not a remediation failure.
 */
const HOLD_REASON_PREFIX = 'Remediation disabled'

export function isHeld(pipeline: PipelineSummary): boolean {
  return (
    (pipeline.status === 'received' || pipeline.status === 'failed') &&
    (pipeline.failure_reason ?? '').startsWith(HOLD_REASON_PREFIX)
  )
}

export type StageCounts = Record<string, number>

/**
 * How many of the given pipelines are at each stage. `held`: recorded and stopped by the hold.
 * `stopped`: a real failure or a rejection. `other`: a state this console does not know yet.
 */
export function countStages(pipelines: PipelineSummary[]): StageCounts {
  const counts: StageCounts = { held: 0, stopped: 0, other: 0 }
  for (const stage of ENGINE_STAGES) counts[stage.key] = 0
  for (const pipeline of pipelines) {
    const stage = ENGINE_STAGES.find((s) => (s.statuses as readonly string[]).includes(pipeline.status))
    if (isHeld(pipeline)) counts.held += 1
    else if (stage) counts[stage.key] += 1
    else if (pipeline.status === 'failed' || pipeline.status === 'rejected') counts.stopped += 1
    else counts.other += 1
  }
  return counts
}

export type PipelineDisplayState = 'held' | 'running' | 'waiting' | 'passed' | 'failed' | 'rejected' | 'unknown'

/** One display state per pipeline. "held" is the ADR-0010 hold, never a remediation failure. */
export function displayState(pipeline: PipelineSummary): PipelineDisplayState {
  if (isHeld(pipeline)) return 'held'
  switch (pipeline.status) {
    case 'received':
    case 'diagnosing':
    case 'proposing':
    case 'validating':
    case 'approved':
    case 'mutating':
      return 'running'
    case 'awaiting_approval':
      return 'waiting'
    case 'completed':
      return 'passed'
    case 'failed':
      return 'failed'
    case 'rejected':
      return 'rejected'
    default:
      return 'unknown'
  }
}

/**
 * The furthest engine stage (index into ENGINE_STAGES) this pipeline reached. For an active
 * pipeline it is its current state; for a stopped one, the last stage that recorded an artifact
 * (diagnosis, proposal, approval or mutation ID). Nothing is inferred beyond what is recorded.
 */
export function reachedStage(pipeline: PipelineSummary): number {
  const current = ENGINE_STAGES.findIndex((s) => (s.statuses as readonly string[]).includes(pipeline.status))
  if (current >= 0) return current
  if (pipeline.mutation_id || pipeline.pr_url) return 5
  if (pipeline.approval_id) return 4
  if (pipeline.proposal_id) return 2
  if (pipeline.diagnosis_id) return 1
  return 0
}
