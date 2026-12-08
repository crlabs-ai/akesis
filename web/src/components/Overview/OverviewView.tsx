import React, { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Link } from 'react-router-dom'
import { ArrowUpRight } from 'lucide-react'
import { useRefreshOnChange } from '../../hooks/useWorkspaceChanges'
import { apiClient } from '../../services/api'
import { session } from '../../services/session'
import { appPath } from '../../lib/routes'
import { formatExact, formatRelative } from '../../lib/time'
import type {
  GitHubInstallation,
  IncidentSummary,
  PipelineSummary,
  ReadinessResponse,
  WebhookDelivery,
  WorkspaceRepository,
} from '../../types/api'
import { StatusBadge } from '../Common/StatusBadge'
import { CopyButton } from '../Common/CopyButton'
import { TableSkeleton } from '../Common/Skeleton'
import { ApiErrorPanel } from '../Common/ApiErrorPanel'
import { ConnectRepositoriesPanel } from '../Workspace/ConnectRepositoriesPanel'
import { EngineStrip } from './EngineStrip'
import { PipelineState, StageProgress } from '../Pipelines/PipelineDisplay'
import { countStages } from '../../lib/engineStages'
import styles from './Overview.module.css'

/** Rows shown in each table. */
const TABLE_LIMIT = 8
/** Pipelines and deliveries sampled for the engine strip and the attention list. */
const SAMPLE = 25

/** One data source: loading, loaded, or failed. A failure is never shown as zero. */
type Source<T> = { state: 'loading' } | { state: 'ok'; data: T } | { state: 'error'; error: unknown }
const LOADING = { state: 'loading' } as const

function settle<T>(result: PromiseSettledResult<T>): Source<T> {
  return result.status === 'fulfilled' ? { state: 'ok', data: result.value } : { state: 'error', error: result.reason }
}

/** A count from a source: the number, "Unavailable" when it failed, an ellipsis while loading. */
function countOf<T>(source: Source<T[]>, pick: (items: T[]) => number = (items) => items.length): string {
  if (source.state === 'error') return 'Unavailable'
  if (source.state === 'loading') return '…'
  return String(pick(source.data))
}

interface Sources {
  liveness: Source<{ status: string }>
  readiness: Source<ReadinessResponse>
  incidents: Source<IncidentSummary[]>
  pipelines: Source<PipelineSummary[]>
  deliveries: Source<WebhookDelivery[]>
  installations: Source<GitHubInstallation[]>
  repositories: Source<WorkspaceRepository[]>
}

const INITIAL: Sources = {
  liveness: LOADING,
  readiness: LOADING,
  incidents: LOADING,
  pipelines: LOADING,
  deliveries: LOADING,
  installations: LOADING,
  repositories: LOADING,
}

/**
 * Keyed by workspace: switching workspace remounts the page, so nothing from the previous
 * workspace stays on screen while the new one loads.
 */
export const OverviewView: React.FC = () => {
  const { workspace } = useSyncExternalStore(session.subscribe, session.getState, session.getState)
  return <Overview key={workspace?.workspace_id ?? 'none'} />
}

const Overview: React.FC = () => {
  const { workspace } = useSyncExternalStore(session.subscribe, session.getState, session.getState)
  const [sources, setSources] = useState<Sources>(INITIAL)
  const [checkedAt, setCheckedAt] = useState<Date | null>(null)

  // Only the newest load may write, so an older one cannot undo a refresh.
  const latest = useRef(0)

  // Every source settles on its own: one failing never blanks the others.
  const load = useCallback(async () => {
    const request = ++latest.current
    const [liveness, readiness, incidents, pipelines, deliveries, installations, repositories] = await Promise.allSettled([
      apiClient.getLiveness(),
      apiClient.getReadiness(),
      apiClient.getIncidents({ limit: TABLE_LIMIT, offset: 0 }),
      apiClient.getPipelines({ limit: SAMPLE, offset: 0 }),
      apiClient.getWebhookDeliveries({ limit: SAMPLE }).then((page) => page.items),
      apiClient.getInstallations(),
      apiClient.getRepositories(),
    ])
    if (request !== latest.current) return
    setSources({
      liveness: settle(liveness),
      readiness: settle(readiness),
      incidents: settle(incidents),
      pipelines: settle(pipelines),
      deliveries: settle(deliveries),
      installations: settle(installations),
      repositories: settle(repositories),
    })
    setCheckedAt(new Date())
  }, [])

  useEffect(() => {
    void load()
  }, [load])
  useRefreshOnChange(load)

  // Ages are relative to the moment the data was fetched, so they match "Last checked".
  const now = checkedAt?.getTime() ?? 0
  const { installations, repositories, pipelines, incidents, deliveries } = sources
  const notConnected = installations.state === 'ok' && installations.data.length === 0

  return (
    <div className={styles.page}>
      <header className={styles.head}>
        <div>
          <p className={styles.eyebrow}>Command center</p>
          <h1 className={styles.title}>{workspace?.name ?? 'Overview'}</h1>
          <p className={styles.sub}>
            {workspace ? `${workspace.kind === 'personal' ? 'Personal' : 'Team'} workspace · your role: ${workspace.role}` : ''}
          </p>
        </div>
        <dl className={styles.context} aria-label="Workspace context">
          <div>
            <dt>GitHub installations</dt>
            <dd>{countOf(installations)}</dd>
          </div>
          <div>
            <dt>Repositories</dt>
            <dd>{countOf(repositories)}</dd>
          </div>
          <div>
            <dt>Last checked</dt>
            <dd className="mono">{checkedAt ? checkedAt.toLocaleTimeString() : '…'}</dd>
          </div>
        </dl>
      </header>

      {installations.state === 'error' && (
        <ApiErrorPanel error={installations.error} subject="GitHub installations" onRetry={() => void load()} />
      )}

      {notConnected ? (
        <ConnectRepositoriesPanel onChange={() => void load()} />
      ) : (
        <>
          <StatusBanner pipelines={pipelines} />

          <ul className={styles.kpis} aria-label="Needs attention">
            <Kpi
              tone="warn"
              label="Held by ADR-0010"
              value={countOf(pipelines, (items) => countStages(items).held)}
              note={`verified and recorded · newest ${SAMPLE} pipelines`}
              to="/pipelines"
            />
            <Kpi
              tone="warn"
              label="Awaiting a Slack decision"
              value={countOf(pipelines, (items) => items.filter((p) => p.status === 'awaiting_approval').length)}
              note={`newest ${SAMPLE} pipelines`}
              to="/approvals"
            />
            <Kpi
              tone="fail"
              label="Stopped"
              value={countOf(pipelines, (items) => countStages(items).stopped)}
              note={`failed or rejected · newest ${SAMPLE} pipelines`}
              to="/pipelines"
            />
            <Kpi
              tone="fail"
              label="Delivery problems"
              value={countOf(deliveries, (items) => items.filter((d) => d.status === 'exhausted' || d.status === 'retryable_error').length)}
              note={`exhausted or retrying · newest ${SAMPLE} deliveries`}
              to="/deliveries"
            />
          </ul>

          <EngineStrip
            pipelines={pipelines.state === 'ok' ? pipelines.data : null}
            sample={SAMPLE}
            failed={pipelines.state === 'error'}
          />

          <div className={styles.split}>
            <section className={styles.block} aria-labelledby="incidents-title">
              <div className={styles.blockHead}>
                <h2 id="incidents-title" className={styles.blockTitle}>Recent incidents</h2>
                <Link to={appPath('/incidents')} className={styles.more}>
                  All incidents <ArrowUpRight size={13} aria-hidden="true" />
                </Link>
              </div>
              {incidents.state === 'loading' ? (
                <TableSkeleton label="Loading incidents" columns={[3, 3, 2, 2]} rows={5} />
              ) : incidents.state === 'error' ? (
                <ApiErrorPanel error={incidents.error} subject="incidents" onRetry={() => void load()} />
              ) : incidents.data.length === 0 ? (
                <p className={styles.empty}>
                  No incidents yet. A failed GitHub Actions run on a linked repository appears here.
                </p>
              ) : (
                <div className={styles.tableWrap} tabIndex={0} role="region" aria-label="Recent incidents table">
                  <table className={styles.table}>
                    <thead>
                      <tr>
                        <th scope="col">Incident</th>
                        <th scope="col">Repository · workflow</th>
                        <th scope="col">Stage</th>
                        <th scope="col">Opened</th>
                      </tr>
                    </thead>
                    <tbody>
                      {incidents.data.map((incident) => (
                        <tr key={incident.incident_id}>
                          <td>
                            <span className={styles.idCell}>
                              <Link to={appPath(`/incidents/${incident.incident_id}`)} className="mono">
                                {incident.incident_id.slice(0, 12)}
                              </Link>
                              <CopyButton text={incident.incident_id} label="Incident ID" />
                            </span>
                          </td>
                          <td>
                            <span className={styles.primary}>{incident.repository}</span>
                            <span className={styles.secondary}>
                              {incident.workflow_name} · <span className="mono">{incident.branch}</span> ·{' '}
                              <span className="mono">{incident.commit_sha.slice(0, 7)}</span>
                            </span>
                          </td>
                          <td>
                            <StatusBadge status={incident.current_stage} type="stage" />
                          </td>
                          <td className={styles.when} title={formatExact(incident.created_at)}>
                            {formatRelative(incident.created_at, now) ?? '—'}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section className={styles.block} aria-labelledby="pipelines-title">
              <div className={styles.blockHead}>
                <h2 id="pipelines-title" className={styles.blockTitle}>Recent pipelines</h2>
                <Link to={appPath('/pipelines')} className={styles.more}>
                  All pipelines <ArrowUpRight size={13} aria-hidden="true" />
                </Link>
              </div>
              {pipelines.state === 'loading' ? (
                <TableSkeleton label="Loading pipelines" columns={[2, 3, 2, 2]} rows={5} />
              ) : pipelines.state === 'error' ? (
                <ApiErrorPanel error={pipelines.error} subject="pipelines" onRetry={() => void load()} />
              ) : pipelines.data.length === 0 ? (
                <p className={styles.empty}>No remediation pipelines have run in this workspace.</p>
              ) : (
                <div className={styles.tableWrap} tabIndex={0} role="region" aria-label="Recent pipelines table">
                  <table className={styles.table}>
                    <thead>
                      <tr>
                        <th scope="col">Status</th>
                        <th scope="col">Repository · commit</th>
                        <th scope="col">Stages</th>
                        <th scope="col">Updated</th>
                      </tr>
                    </thead>
                    <tbody>
                      {pipelines.data.slice(0, TABLE_LIMIT).map((pipeline) => (
                        <tr key={pipeline.pipeline_id}>
                          <td>
                            <PipelineState pipeline={pipeline} />
                          </td>
                          <td>
                            <span className={styles.primary}>
                              {pipeline.repository_owner}/{pipeline.repository_name}
                            </span>
                            <span className={`${styles.secondary} mono`}>{pipeline.commit_sha.slice(0, 7)}</span>
                          </td>
                          <td>
                            <StageProgress pipeline={pipeline} />
                          </td>
                          <td className={styles.when} title={formatExact(pipeline.updated_at)}>
                            {formatRelative(pipeline.updated_at, now) ?? '—'}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </div>
        </>
      )}

      <SystemStatus liveness={sources.liveness} readiness={sources.readiness} />
    </div>
  )
}

const Kpi: React.FC<{ tone: 'warn' | 'fail'; label: string; value: string; note: string; to: string }> = ({
  tone,
  label,
  value,
  note,
  to,
}) => {
  const unavailable = value === 'Unavailable'
  const active = !unavailable && value !== '0' && value !== '…'
  return (
    <li>
      <Link to={appPath(to)} className={styles.kpi} data-tone={active ? tone : 'calm'}>
        <span className={styles.kpiLabel}>
          <span className={styles.dot} data-tone={active ? tone : unavailable ? 'muted' : 'ok'} aria-hidden="true" />
          {label}
        </span>
        <span className={styles.kpiValue} data-unavailable={unavailable}>
          {value}
        </span>
        <span className={styles.kpiNote}>{note}</span>
      </Link>
    </li>
  )
}

/**
 * One honest sentence about the workspace, from the pipelines actually loaded. The hold is
 * policy in code (ADR-0010), so the banner always says remediation is held.
 */
const StatusBanner: React.FC<{ pipelines: Source<PipelineSummary[]> }> = ({ pipelines }) => {
  let summary: string
  if (pipelines.state === 'loading') summary = 'Reading recent pipelines…'
  else if (pipelines.state === 'error') summary = 'Pipeline data is unavailable, so activity cannot be summarised.'
  else if (pipelines.data.length === 0) summary = 'No failed GitHub Actions run has been recorded for this workspace yet.'
  else {
    const counts = countStages(pipelines.data)
    const n = pipelines.data.length
    summary = `${n} recent pipeline${n === 1 ? '' : 's'}: ${counts.held} held after verification, ${counts.stopped} stopped, ${
      n - counts.held - counts.stopped - counts.other
    } in progress or completed.`
  }
  return (
    <section className={styles.banner} aria-labelledby="banner-title">
      <div className={styles.bannerState}>
        <span className={styles.bannerLabel}>Status</span>
        <span className={styles.bannerChip}>Remediation held</span>
      </div>
      <div className={styles.bannerBody}>
        <h2 id="banner-title" className={styles.bannerTitle}>
          {summary}
        </h2>
        <p className={styles.bannerText}>
          Verified failures are recorded. Diagnosis, fix proposals, Docker validation, Slack approval and pull
          requests stay disabled until repository provenance is independently verified (ADR-0010).
        </p>
      </div>
    </section>
  )
}

/** Health as the API reports it. Components without an endpoint say so; they are never green. */
const SystemStatus: React.FC<{ liveness: Source<{ status: string }>; readiness: Source<ReadinessResponse> }> = ({
  liveness,
  readiness,
}) => {
  const api =
    liveness.state === 'loading'
      ? { tone: 'muted', text: 'Checking…' }
      : liveness.state === 'error'
        ? { tone: 'fail', text: 'Unreachable' }
        : liveness.data.status === 'ok'
          ? { tone: 'ok', text: 'Responding' }
          : { tone: 'warn', text: liveness.data.status }
  const ready =
    readiness.state === 'loading'
      ? { tone: 'muted', text: 'Checking…' }
      : readiness.state === 'error'
        ? { tone: 'fail', text: 'Unreachable' }
        : readiness.data.status === 'ready'
          ? { tone: 'ok', text: `Ready${readiness.data.environment ? ` · ${readiness.data.environment}` : ''}` }
          : { tone: 'warn', text: readiness.data.status }
  const rows: Array<{ label: string; tone: string; text: string }> = [
    { label: 'API process', ...api },
    { label: 'API readiness', ...ready },
    { label: 'PostgreSQL', tone: 'muted', text: 'Not reported by the API' },
    { label: 'Retry worker', tone: 'muted', text: 'Not reported by the API' },
    { label: 'Validation executor', tone: 'muted', text: 'Not reported by the API' },
    { label: 'GitHub App', tone: 'muted', text: 'Not reported by the API' },
    { label: 'Slack', tone: 'muted', text: 'Not reported by the API' },
  ]
  return (
    <section className={styles.block} aria-labelledby="status-title">
      <div className={styles.blockHead}>
        <h2 id="status-title" className={styles.blockTitle}>System status</h2>
        <Link to={appPath('/health')} className={styles.more}>
          Health <ArrowUpRight size={13} aria-hidden="true" />
        </Link>
      </div>
      <dl className={styles.status}>
        {rows.map((row) => (
          <div key={row.label} className={styles.statusRow}>
            <dt>{row.label}</dt>
            <dd>
              <span className={styles.dot} data-tone={row.tone} aria-hidden="true" />
              {row.text}
            </dd>
          </div>
        ))}
      </dl>
      <p className={styles.blockNote}>Readiness checks the API process only; it does not query the database.</p>
    </section>
  )
}
