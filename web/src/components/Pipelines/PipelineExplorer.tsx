import React, { useEffect, useState, useSyncExternalStore } from 'react'
import { Link } from 'react-router-dom'
import { ChevronLeft, ChevronRight, ExternalLink, Search } from 'lucide-react'
import { apiClient } from '../../services/api'
import { session } from '../../services/session'
import type { PipelineSummary } from '../../types/api'
import { displayState, type PipelineDisplayState } from '../../lib/engineStages'
import { formatExact, formatRelative } from '../../lib/time'
import { appPath } from '../../lib/routes'
import { PipelineStageGraph } from '../Common/PipelineStageGraph'
import { CopyButton } from '../Common/CopyButton'
import { TableSkeleton } from '../Common/Skeleton'
import { ApiErrorPanel } from '../Common/ApiErrorPanel'
import { PipelineState, StageProgress } from './PipelineDisplay'
import styles from './Pipelines.module.css'

const PAGE_SIZE = 20

type Filter = 'all' | PipelineDisplayState
const TABS: Array<{ key: Filter; label: string }> = [
  { key: 'all', label: 'All' },
  { key: 'held', label: 'Held' },
  { key: 'running', label: 'Running' },
  { key: 'waiting', label: 'Awaiting approval' },
  { key: 'passed', label: 'Completed' },
  { key: 'failed', label: 'Failed' },
  { key: 'rejected', label: 'Rejected' },
]

type Load = { state: 'loading' } | { state: 'ok'; data: PipelineSummary[] } | { state: 'error'; error: unknown }

/** Keyed by workspace so a switch never shows the previous workspace's pipelines. */
export const PipelineExplorer: React.FC = () => {
  const { workspace } = useSyncExternalStore(session.subscribe, session.getState, session.getState)
  return <Pipelines key={workspace?.workspace_id ?? 'none'} />
}

const Pipelines: React.FC = () => {
  const [page, setPage] = useState(0)
  const [load, setLoad] = useState<Load>({ state: 'loading' })
  const [attempt, setAttempt] = useState(0)
  const [filter, setFilter] = useState<Filter>('all')
  const [query, setQuery] = useState('')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [fetchedAt, setFetchedAt] = useState(0)

  useEffect(() => {
    let current = true
    apiClient
      .getPipelines({ limit: PAGE_SIZE, offset: page * PAGE_SIZE })
      .then(
        (data) => current && setLoad({ state: 'ok', data }),
        (error: unknown) => current && setLoad({ state: 'error', error })
      )
      .finally(() => current && setFetchedAt(Date.now()))
    return () => {
      current = false
    }
  }, [page, attempt])

  const goTo = (next: number) => {
    setLoad({ state: 'loading' })
    setSelectedId(null)
    setPage(next)
  }
  const retry = () => {
    setLoad({ state: 'loading' })
    setAttempt((n) => n + 1)
  }

  const rows = load.state === 'ok' ? load.data : []
  const count = (key: Filter) => (key === 'all' ? rows.length : rows.filter((p) => displayState(p) === key).length)
  const q = query.trim().toLowerCase()
  const visible = rows.filter(
    (p) =>
      (filter === 'all' || displayState(p) === filter) &&
      (!q ||
        [p.pipeline_id, p.incident_id, `${p.repository_owner}/${p.repository_name}`, p.commit_sha, p.status, String(p.run_id)].some(
          (field) => field.toLowerCase().includes(q)
        ))
  )
  const selected = rows.find((p) => p.pipeline_id === selectedId) ?? null

  return (
    <div className={styles.page}>
      <header className={styles.head}>
        <div>
          <h1 className={styles.title}>Pipelines</h1>
          <p className={styles.sub}>
            Remediation pipelines for this workspace’s repositories, newest first. <em>Held</em> means the
            failure was verified and recorded, then stopped by the ADR-0010 hold.
          </p>
        </div>
      </header>

      <div className={styles.bar}>
        <div className={styles.tabs} role="group" aria-label="Filter by status">
          {TABS.map((tab) => (
            <button
              key={tab.key}
              type="button"
              aria-pressed={filter === tab.key}
              className={styles.tab}
              onClick={() => setFilter(tab.key)}
            >
              {tab.label}
              <span className={styles.tabCount}>{load.state === 'ok' ? count(tab.key) : '…'}</span>
            </button>
          ))}
        </div>
        <label className={styles.search}>
          <Search size={14} aria-hidden="true" />
          <input
            type="search"
            placeholder="Pipeline, incident, repository, commit"
            aria-label="Search pipelines"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
      </div>
      <p className={styles.scope}>Counts cover the {PAGE_SIZE} pipelines on this page, not all pipelines.</p>

      <section className={styles.panel} aria-label="Pipelines">
        {load.state === 'loading' ? (
          <TableSkeleton label="Loading pipelines" columns={[2, 3, 2, 2, 3, 1]} rows={8} />
        ) : load.state === 'error' ? (
          <ApiErrorPanel error={load.error} subject="pipelines" onRetry={retry} />
        ) : rows.length === 0 ? (
          <div className={styles.empty}>
            <p className={styles.emptyTitle}>No pipelines yet</p>
            <p>A pipeline starts when a GitHub Actions run fails in a linked repository.</p>
            <Link className={styles.emptyLink} to={appPath('/repositories')}>
              Check connected repositories
            </Link>
          </div>
        ) : visible.length === 0 ? (
          <div className={styles.empty}>
            <p className={styles.emptyTitle}>No pipeline matches</p>
            <p>Clear the search or choose another status.</p>
          </div>
        ) : (
          <div className={styles.tableWrap} tabIndex={0} role="region" aria-label="Pipelines table">
            <table className={styles.table}>
              <thead>
                <tr>
                  <th scope="col">Status</th>
                  <th scope="col">Pipeline</th>
                  <th scope="col">Trigger</th>
                  <th scope="col">Incident</th>
                  <th scope="col">Stages</th>
                  <th scope="col">Updated</th>
                </tr>
              </thead>
              <tbody>
                {visible.map((p) => (
                  <tr key={p.pipeline_id} data-selected={p.pipeline_id === selectedId}>
                    <td>
                      <PipelineState pipeline={p} />
                    </td>
                    <td>
                      <button
                        type="button"
                        className={styles.rowButton}
                        aria-expanded={p.pipeline_id === selectedId}
                        aria-controls="pipeline-detail"
                        onClick={() => setSelectedId(p.pipeline_id === selectedId ? null : p.pipeline_id)}
                      >
                        <span className="mono">{p.pipeline_id}</span>
                      </button>
                      <span className={styles.secondary}>
                        {p.repository_owner}/{p.repository_name}
                      </span>
                    </td>
                    <td>
                      <span className={styles.inline}>
                        <span className="mono">{p.commit_sha.slice(0, 7)}</span>
                        <CopyButton text={p.commit_sha} label="Commit SHA" />
                      </span>
                      <span className={styles.secondary}>run #{p.run_id}</span>
                    </td>
                    <td>
                      <Link to={appPath(`/incidents/${p.incident_id}`)} className="mono">
                        {p.incident_id.slice(0, 12)}
                      </Link>
                      {p.pr_url && (
                        <a className={styles.secondaryLink} href={p.pr_url} target="_blank" rel="noreferrer">
                          PR #{p.pr_number} <ExternalLink size={11} aria-hidden="true" />
                        </a>
                      )}
                    </td>
                    <td>
                      <StageProgress pipeline={p} />
                    </td>
                    <td className={styles.when} title={formatExact(p.updated_at)}>
                      {formatRelative(p.updated_at, fetchedAt) ?? '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <footer className={styles.pager}>
          <span>
            Page {page + 1} · {PAGE_SIZE} per page
          </span>
          <span className={styles.inline}>
            <button type="button" className="btn btn-sm" disabled={page === 0 || load.state === 'loading'} onClick={() => goTo(page - 1)}>
              <ChevronLeft size={13} aria-hidden="true" /> Previous
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={rows.length < PAGE_SIZE || load.state === 'loading'}
              onClick={() => goTo(page + 1)}
            >
              Next <ChevronRight size={13} aria-hidden="true" />
            </button>
          </span>
        </footer>
      </section>

      {selected && (
        <section id="pipeline-detail" className={`${styles.panel} ${styles.detail}`} aria-label="Selected pipeline">
          <div className={styles.detailHead}>
            <span className={styles.inline}>
              <span className="mono">{selected.pipeline_id}</span>
              <CopyButton text={selected.pipeline_id} label="Pipeline ID" />
              <PipelineState pipeline={selected} />
            </span>
            <Link to={appPath(`/incidents/${selected.incident_id}`)} className="btn btn-sm">
              Open incident <ChevronRight size={12} aria-hidden="true" />
            </Link>
          </div>
          {selected.failure_reason && (
            <p className={styles.reason}>
              <span>Recorded reason</span> {selected.failure_reason}
            </p>
          )}
          <div className={styles.graph} tabIndex={0} role="region" aria-label="Pipeline stages">
            <PipelineStageGraph
              pipelineStatus={selected.status}
              prUrl={selected.pr_url}
              prNumber={selected.pr_number}
              diagnosisId={selected.diagnosis_id}
              proposalId={selected.proposal_id}
              approvalId={selected.approval_id}
              mutationId={selected.mutation_id}
              failureReason={selected.failure_reason}
              showStatusBanner={false}
            />
          </div>
        </section>
      )}
    </div>
  )
}
