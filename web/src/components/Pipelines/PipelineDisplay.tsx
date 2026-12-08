import React from 'react'
import { CircleCheck, CircleDashed, CircleHelp, CircleX, Clock3, Loader, PauseCircle } from 'lucide-react'
import { ENGINE_STAGES, displayState, reachedStage, type PipelineDisplayState } from '../../lib/engineStages'
import type { PipelineSummary } from '../../types/api'
import styles from './Pipelines.module.css'

const STATE: Record<PipelineDisplayState, { label: string; Icon: React.ComponentType<{ size?: number }> }> = {
  held: { label: 'Held', Icon: PauseCircle },
  running: { label: 'Running', Icon: Loader },
  waiting: { label: 'Awaiting approval', Icon: Clock3 },
  passed: { label: 'Completed', Icon: CircleCheck },
  failed: { label: 'Failed', Icon: CircleX },
  rejected: { label: 'Rejected', Icon: CircleDashed },
  unknown: { label: 'Unknown', Icon: CircleHelp },
}

/** Status as icon and word, GitLab-style. Colour never carries the meaning alone. */
export const PipelineState: React.FC<{ pipeline: PipelineSummary }> = ({ pipeline }) => {
  const state = displayState(pipeline)
  const { label, Icon } = STATE[state]
  return (
    <span className={styles.state} data-state={state} title={pipeline.failure_reason ?? pipeline.status}>
      <Icon size={14} aria-hidden="true" />
      {label}
    </span>
  )
}

/**
 * One segment per engine stage: done, current, held or not reached. A held pipeline stops at
 * its first stage; stages after it are drawn as held by policy, not as failures.
 */
export const StageProgress: React.FC<{ pipeline: PipelineSummary }> = ({ pipeline }) => {
  const state = displayState(pipeline)
  const reached = reachedStage(pipeline)
  const label = `${ENGINE_STAGES[reached].label}${state === 'held' ? ', then held by ADR-0010' : ''}`
  return (
    <span className={styles.progress} role="img" aria-label={`Reached stage ${reached + 1} of ${ENGINE_STAGES.length}: ${label}`}>
      {ENGINE_STAGES.map((stage, index) => {
        let segment = 'todo'
        if (index < reached) segment = 'done'
        else if (index === reached) segment = state === 'passed' ? 'done' : state
        else if (state === 'held') segment = 'heldAfter'
        return <span key={stage.key} className={styles.segment} data-segment={segment} title={stage.label} />
      })}
      <span className={styles.progressText} aria-hidden="true">
        {reached + 1}/{ENGINE_STAGES.length}
      </span>
    </span>
  )
}
