import React from 'react'
import type { PipelineSummary } from '../../types/api'
import { ENGINE_STAGES, countStages } from '../../lib/engineStages'
import styles from './Overview.module.css'

interface EngineStripProps {
  pipelines: PipelineSummary[] | null
  /** How many pipelines were requested; the strip says the counts cover only these. */
  sample: number
  failed: boolean
}

export const EngineStrip: React.FC<EngineStripProps> = ({ pipelines, sample, failed }) => {
  const counts = pipelines ? countStages(pipelines) : null
  const value = (key: string) => (failed ? 'Unavailable' : counts ? String(counts[key]) : '…')
  return (
    <section className={styles.engine} aria-labelledby="engine-title">
      <div className={styles.blockHead}>
        <h2 id="engine-title" className={styles.blockTitle}>Remediation engine</h2>
        <span className={styles.blockNote}>
          Where the newest {sample} pipelines are now. Counts, not rates.
        </span>
      </div>
      <ol className={styles.stages}>
        {ENGINE_STAGES.map((stage, index) => (
          <li key={stage.key} className={styles.stage} data-active={counts !== null && counts[stage.key] > 0}>
            <span className={styles.stageIndex} aria-hidden="true">{String(index + 1).padStart(2, '0')}</span>
            <span className={styles.stageLabel}>{stage.label}</span>
            <span className={styles.stageCount} aria-label={`${stage.label}: ${value(stage.key)}`}>
              {value(stage.key)}
            </span>
            {stage.held && <span className={styles.stageHeld}>Held by policy</span>}
          </li>
        ))}
        <li className={`${styles.stage} ${styles.stageHeldTile}`} data-active={counts !== null && counts.held > 0}>
          <span className={styles.stageIndex} aria-hidden="true">‖</span>
          <span className={styles.stageLabel}>Held</span>
          <span className={styles.stageCount} aria-label={`Held: ${value('held')}`}>{value('held')}</span>
          <span className={styles.stageNote}>recorded, then stopped by ADR-0010</span>
        </li>
        <li className={`${styles.stage} ${styles.stageStopped}`} data-active={counts !== null && counts.stopped > 0}>
          <span className={styles.stageIndex} aria-hidden="true">✕</span>
          <span className={styles.stageLabel}>Stopped</span>
          <span className={styles.stageCount} aria-label={`Stopped: ${value('stopped')}`}>{value('stopped')}</span>
          <span className={styles.stageNote}>failed or rejected</span>
        </li>
      </ol>
    </section>
  )
}
