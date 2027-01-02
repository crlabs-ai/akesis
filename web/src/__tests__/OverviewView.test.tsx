import { act, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { OverviewView } from '../components/Overview/OverviewView'
import { countStages } from '../lib/engineStages'
import { ApiError, apiClient } from '../services/api'
import { session } from '../services/session'
import type { GitHubInstallation, Me, PipelineSummary, WebhookDelivery } from '../types/api'
import { mockIncidentSummaryList, mockPipelineSummaryList, mockReadinessResponse } from './fixtures'

const ME: Me = {
  user_id: 'usr_1',
  github_login: 'octo',
  display_name: 'Octo',
  avatar_url: null,
  session_expires_at: '2026-11-28T00:00:00Z',
  workspaces: [
    { workspace_id: 'ws_a', kind: 'team', name: 'Platform', slug: 'platform', role: 'owner' },
    { workspace_id: 'ws_b', kind: 'personal', name: 'Personal', slug: 'personal', role: 'viewer' },
  ],
}

const INSTALLATION: GitHubInstallation = { installation_id: 7, account_login: 'crlabs', account_type: 'Organization' }

const delivery = (status: string, id: string): WebhookDelivery => ({
  delivery_id: id,
  status,
  failure_code: null,
  attempt_count: 1,
  max_attempts: 5,
  next_retry_at: null,
  last_error_code: null,
  received_at: '2026-11-27T10:00:00Z',
  updated_at: '2026-11-27T10:00:00Z',
  event_type: 'workflow_run',
})

function mockApi(overrides: Partial<Record<keyof typeof apiClient, unknown>> = {}) {
  const defaults: Record<string, unknown> = {
    getLiveness: { status: 'ok' },
    getReadiness: mockReadinessResponse,
    getIncidents: mockIncidentSummaryList,
    getPipelines: mockPipelineSummaryList,
    getWebhookDeliveries: { items: [], next_cursor: null },
    getInstallations: [INSTALLATION],
    getRepositories: [{ github_repository_id: 1, full_name: 'crlabs/backend-service', private: true, installation_id: 7 }],
  }
  const spies: Record<string, ReturnType<typeof vi.spyOn>> = {}
  for (const [name, value] of Object.entries({ ...defaults, ...overrides })) {
    const spy = vi.spyOn(apiClient, name as keyof typeof apiClient)
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(spy as any).mockImplementation(() => (value instanceof Error ? Promise.reject(value) : Promise.resolve(value)))
    spies[name] = spy
  }
  return spies
}

const renderOverview = () =>
  render(
    <MemoryRouter>
      <OverviewView />
    </MemoryRouter>
  )

const down = () => new ApiError('The backend is unreachable.', 0, undefined, 'network')

describe('OverviewView (Command Center)', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    session.reset()
    session.signedIn(ME)
    session.selectWorkspace('ws_a')
  })

  it('shows workspace context, the engine and real rows without fabricated metrics', async () => {
    mockApi()
    renderOverview()
    expect(screen.getByRole('heading', { level: 1, name: 'Platform' })).toBeInTheDocument()
    await waitFor(() => expect(screen.getByText('Ready · development')).toBeInTheDocument())

    const context = screen.getByLabelText('Workspace context')
    expect(within(context).getByText('GitHub installations').nextSibling).toHaveTextContent('1')
    expect(within(context).getByText('Repositories').nextSibling).toHaveTextContent('1')

    // Fixture: one pipeline awaiting approval, one completed.
    expect(screen.getByLabelText('Slack approval: 1')).toBeInTheDocument()
    expect(screen.getByLabelText('Guarded PR: 1')).toBeInTheDocument()
    expect(screen.getByLabelText('AI diagnosis: 0')).toBeInTheDocument()
    // Every stage after admission is refused by require_verified_provenance().
    expect(screen.getAllByText('Held by policy')).toHaveLength(5)
    expect(screen.getByText('Remediation held')).toBeInTheDocument()

    expect(screen.getAllByText('crlabs/backend-service').length).toBeGreaterThan(0)
    expect(screen.queryByText(/99\.9|MTTR|uptime/i)).not.toBeInTheDocument()
  })

  it('reports components without an endpoint as not reported, never healthy', async () => {
    mockApi()
    renderOverview()
    await waitFor(() => expect(screen.getByText('Responding')).toBeInTheDocument())
    expect(screen.getAllByText('Not reported by the API')).toHaveLength(5)
    expect(screen.getByText('Readiness checks the API process only; it does not query the database.')).toBeInTheDocument()
  })

  it('guides a workspace with no linked installation through connecting one', async () => {
    mockApi({ getInstallations: [], getRepositories: [], getIncidents: [], getPipelines: [] })
    renderOverview()
    expect(await screen.findByRole('heading', { name: 'Connect a repository' })).toBeInTheDocument()
    expect(screen.getByText('Install the Akesis GitHub App')).toBeInTheDocument()
    // No incident or pipeline tables pretend there is activity.
    expect(screen.queryByRole('heading', { name: 'Recent incidents' })).not.toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'Remediation engine' })).not.toBeInTheDocument()
    // An owner gets the real action.
    expect(screen.getByRole('button', { name: 'Find installations' })).toBeInTheDocument()
  })

  it('tells a viewer to ask an owner or admin instead of offering the link action', async () => {
    session.selectWorkspace('ws_b')
    mockApi({ getInstallations: [], getRepositories: [] })
    renderOverview()
    expect(await screen.findByText(/Ask a workspace owner or admin to link it/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Find installations' })).not.toBeInTheDocument()
  })

  it('shows zero as 0 for a connected workspace with no incidents', async () => {
    mockApi({ getIncidents: [], getPipelines: [] })
    renderOverview()
    expect(await screen.findByText(/No incidents yet/)).toBeInTheDocument()
    expect(screen.getByLabelText('Failure & evidence: 0')).toBeInTheDocument()
    const kpis = screen.getByRole('list', { name: 'Needs attention' })
    expect(within(kpis).getAllByText('0')).toHaveLength(4)
    expect(screen.getByText(/No failed GitHub Actions run has been recorded/)).toBeInTheDocument()
  })

  it('shows a failed source as unavailable, never as zero, and keeps the others', async () => {
    mockApi({ getIncidents: down(), getPipelines: down(), getWebhookDeliveries: down() })
    renderOverview()
    await waitFor(() => expect(screen.getAllByText('Backend unreachable').length).toBeGreaterThan(0))
    expect(screen.queryByText(/No incidents yet/)).not.toBeInTheDocument()
    expect(screen.getByLabelText('AI diagnosis: Unavailable')).toBeInTheDocument()
    const kpis = screen.getByRole('list', { name: 'Needs attention' })
    expect(within(kpis).getAllByText('Unavailable')).toHaveLength(4)
    expect(within(kpis).queryByText('0')).not.toBeInTheDocument()
    expect(screen.getByText(/Pipeline data is unavailable/)).toBeInTheDocument()
    // Health still renders on its own.
    expect(screen.getByText('Responding')).toBeInTheDocument()
  })

  it('shows the API as unreachable when the probes fail', async () => {
    mockApi({ getLiveness: down(), getReadiness: down() })
    renderOverview()
    await waitFor(() => expect(screen.getAllByText('Unreachable')).toHaveLength(2))
  })

  it('counts delivery states from the newest page only, by status', async () => {
    mockApi({
      getWebhookDeliveries: {
        items: [delivery('exhausted', 'd1'), delivery('retryable_error', 'd2'), delivery('retryable_error', 'd3')],
        next_cursor: null,
      },
    })
    renderOverview()
    const card = () => screen.getByRole('link', { name: /Delivery problems/ })
    // Exhausted (1) plus retrying (2); the provider hold is not a delivery problem.
    await waitFor(() => expect(card()).toHaveTextContent('Delivery problems3'))
  })

  it('treats a 404 for the workspace as no access and shows no data', async () => {
    const gone = new ApiError('Not found', 404, undefined, 'not_found')
    mockApi({ getInstallations: gone, getRepositories: gone, getIncidents: gone, getPipelines: gone, getWebhookDeliveries: gone })
    renderOverview()
    await waitFor(() => expect(screen.getByLabelText('Workspace context')).toHaveTextContent('Unavailable'))
    expect(screen.queryByText('crlabs/backend-service')).not.toBeInTheDocument()
  })

  it('reloads for the newly selected workspace and drops the previous workspace data', async () => {
    const spies = mockApi()
    renderOverview()
    await waitFor(() => expect(screen.getAllByText('crlabs/backend-service').length).toBeGreaterThan(0))
    spies.getIncidents.mockImplementation(() => Promise.resolve([]))
    spies.getPipelines.mockImplementation(() => Promise.resolve([]))
    act(() => session.selectWorkspace('ws_b'))
    expect(screen.getByRole('heading', { level: 1, name: 'Personal' })).toBeInTheDocument()
    expect(screen.queryByText('crlabs/backend-service')).not.toBeInTheDocument()
    await screen.findByText(/No incidents yet/)
    expect(spies.getIncidents).toHaveBeenCalledTimes(2)
  })
})

describe('countStages', () => {
  const at = (status: string): PipelineSummary => ({ ...mockPipelineSummaryList[0], status })
  it('places every backend state in exactly one stage', () => {
    const states = [
      'received', 'diagnosing', 'proposing', 'validating', 'awaiting_approval',
      'approved', 'mutating', 'completed', 'failed', 'rejected', 'something_new',
    ]
    const counts = countStages(states.map(at))
    expect(counts).toEqual({
      failure: 1, diagnosis: 1, fix: 1, validation: 1, approval: 2, pr: 2, held: 0, stopped: 2, other: 1,
    })
  })

  it('counts the ADR-0010 hold separately from real failures', () => {
    const held = { ...at('failed'), failure_reason: 'Remediation disabled pending verified sandbox implementation' }
    const broken = { ...at('failed'), failure_reason: 'validation failed' }
    expect(countStages([held, held, broken])).toMatchObject({ held: 2, stopped: 1 })
    // A job the worker parked stays `received`: held, not progressing through a stage.
    const parked = { ...held, status: 'received' as const }
    expect(countStages([parked, at('received')])).toMatchObject({ held: 1, failure: 1 })
    // Rejected provenance and spent log retries are stops, not the hold.
    const rejected = { ...at('failed'), failure_reason: 'provenance_stale' }
    const exhausted = { ...at('failed'), failure_reason: 'log_retrieval_exhausted' }
    expect(countStages([rejected, exhausted])).toMatchObject({ held: 0, stopped: 2, failure: 0 })
  })
})

describe('Overview under the hold', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    session.reset()
    session.signedIn(ME)
  })

  it('reports held pipelines as held, never as failed or remediated', async () => {
    const held = {
      ...mockPipelineSummaryList[0],
      status: 'failed',
      failure_reason: 'Remediation disabled pending verified sandbox implementation',
    }
    mockApi({ getPipelines: [held, { ...held, pipeline_id: 'pipe_2' }] })
    renderOverview()
    expect(await screen.findByLabelText('Held: 2')).toBeInTheDocument()
    expect(screen.getByLabelText('Stopped: 0')).toBeInTheDocument()
    expect(screen.getByText('2 recent pipelines: 2 held after verification, 0 stopped, 0 in progress or completed.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Held by ADR-0010/ })).toHaveTextContent('2')
    const recent = screen.getByRole('heading', { name: 'Recent pipelines' }).closest('section') as HTMLElement
    expect(within(recent).getAllByText('Held')).toHaveLength(2)
    expect(within(recent).queryByText(/Completed|Failed/)).not.toBeInTheDocument()
  })
})
