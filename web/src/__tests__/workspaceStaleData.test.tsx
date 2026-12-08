import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import React, { Profiler } from 'react'
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { WebhookDeliveriesView } from '../components/Deliveries/WebhookDeliveriesView'
import { IncidentDetailWorkspace } from '../components/IncidentDetail/IncidentDetailWorkspace'
import { IncidentsList } from '../components/Incidents/IncidentsList'
import { OverviewView } from '../components/Overview/OverviewView'
import { ApprovalsView } from '../components/Workspace/ApprovalsView'
import { MembersView } from '../components/Workspace/MembersView'
import { OnboardingView } from '../components/Workspace/OnboardingView'
import { RepositoriesView } from '../components/Workspace/RepositoriesView'
import { session } from '../services/session'
import type { Me } from '../types/api'
import { mockIncidentDetail, mockIncidentSummaryList } from './fixtures'

// The real API client runs; only fetch is replaced. Everything workspace A owns contains "alpha".

type Ws = 'ws_a' | 'ws_b'
const A = '/v1/workspaces/ws_a'
const B = '/v1/workspaces/ws_b'

const team = (workspace_id: string, name: string) =>
  ({ workspace_id, kind: 'team', name, slug: name.toLowerCase(), role: 'owner' }) as const
const ME: Me = {
  user_id: 'usr_1',
  github_login: 'octo',
  display_name: null,
  avatar_url: null,
  session_expires_at: '2099-01-01T00:00:00Z',
  workspaces: [team('ws_a', 'First'), team('ws_b', 'Second')],
}
const JOINED = team('ws_c', 'Gamma')
const INVITATION = {
  invitation_id: 'inv_1',
  github_user_id: 1,
  github_login: 'octo',
  role: 'viewer',
  created_at: '2026-01-01T00:00:00Z',
  expires_at: '2099-01-01T00:00:00Z',
  workspace_id: 'ws_c',
  workspace_name: 'Gamma',
}
const INSTALLATION = { installation_id: 7, account_login: 'acme-org', account_type: 'Organization' }

const mark = (path: string) => (path.startsWith(A) ? 'alpha' : 'beta')
const incident = (name: string) => ({
  ...mockIncidentSummaryList[0],
  incident_id: `inc_${name}`,
  repository: `${name}/repo`,
  approval_status: 'pending',
})
const detail = (name: string) => ({ ...mockIncidentDetail, repository: `${name}/repo` })
const delivery = (name: string) => ({
  delivery_id: `dlv-${name}`,
  status: 'exhausted',
  failure_code: null,
  attempt_count: 5,
  max_attempts: 5,
  next_retry_at: null,
  last_error_code: null,
  received_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  event_type: 'workflow_run',
})

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
const failed = () => json({ detail: 'database unavailable' }, 500)

/** Server state a test can change, as a completed operation would. */
let server: { invitations: unknown[]; workspaces: Me['workspaces']; linked: boolean; invited: boolean }
let sent: { method: string; path: string; query: URLSearchParams }[]
let once: Map<string, (() => Promise<Response>)[]>

/** Hold the next matching request open until the test settles it. */
function holdNext(request: string) {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((res) => {
    resolve = res
  })
  once.set(request, [...(once.get(request) ?? []), () => promise])
  return (response: Response) => act(async () => resolve(response))
}
const answerNext = (request: string, response: () => Response) =>
  once.set(request, [...(once.get(request) ?? []), async () => response()])

function fallback(method: string, path: string): Response {
  if (method !== 'GET') return new Response(null, { status: 204 })
  if (path === '/health/liveness') return json({ status: 'ok' })
  if (path === '/health/readiness') return json({ status: 'ready' })
  if (path === '/v1/me') return json({ ...ME, workspaces: server.workspaces })
  if (path === '/v1/me/invitations') return json(server.invitations)
  const name = mark(path)
  if (path.endsWith('/incidents')) return json([incident(name)])
  if (path.includes('/incidents/'))
    return path.startsWith(A) ? json(detail(name)) : json({ detail: "Incident 'inc_1' not found" }, 404)
  if (path.endsWith('/deliveries')) return json({ items: [delivery(name)], next_cursor: `cursor_${name}` })
  const linked = server.linked && path.startsWith(A)
  if (path.endsWith('/installations/available')) return json([INSTALLATION])
  if (path.endsWith('/installations')) return json(linked ? [INSTALLATION] : [])
  if (path.endsWith('/repositories'))
    return json(linked ? [{ github_repository_id: 1, full_name: 'alpha/linked', private: false, installation_id: 7 }] : [])
  if (path.endsWith('/invitations'))
    return json(server.invited && path.startsWith(A) ? [{ ...INVITATION, github_login: 'alice' }] : [])
  if (path.endsWith('/members')) return json([])
  return json([])
}

beforeEach(() => {
  server = { invitations: [], workspaces: ME.workspaces, linked: false, invited: false }
  sent = []
  once = new Map()
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const { pathname, searchParams } = new URL(url, 'http://test')
    sent.push({ method, path: pathname, query: searchParams })
    return (await once.get(`${method} ${pathname}`)?.shift()?.()) ?? fallback(method, pathname)
  })
  localStorage.clear()
  session.reset()
  session.signedIn(ME)
  session.selectWorkspace('ws_a')
})

afterEach(() => vi.unstubAllGlobals())

const switchTo = (id: Ws) => act(async () => session.selectWorkspace(id))
const text = () => document.body.textContent ?? ''
const sees = (value: string) => waitFor(() => expect(text()).toContain(value))
const asked = (path: string) => sent.filter((r) => r.method === 'GET' && r.path === path)
const press = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }))

/** Renders a view and records every commit that shows workspace A's data while B is selected. */
function open(view: React.ReactNode) {
  const leaks: string[] = []
  render(
    <MemoryRouter>
      <Profiler
        id="view"
        onRender={() => {
          if (session.workspaceId() === 'ws_b' && /alpha/.test(text())) leaks.push(text())
        }}
      >
        {view}
      </Profiler>
    </MemoryRouter>
  )
  return leaks
}

const LISTS = [
  { name: 'IncidentsList', view: <IncidentsList />, path: 'incidents', a: 'alpha/repo', b: 'beta/repo', empty: () => json([]) },
  { name: 'WebhookDeliveriesView', view: <WebhookDeliveriesView />, path: 'deliveries', a: 'dlv-alpha', b: 'dlv-beta', empty: () => json({ items: [], next_cursor: null }) },
  { name: 'ApprovalsView', view: <ApprovalsView />, path: 'incidents', a: 'alpha/repo', b: 'beta/repo', empty: () => json([]) },
]

describe.each(LISTS)('$name across a workspace switch', ({ view, path, a, b, empty }) => {
  const stale = () => json(path === 'deliveries' ? { items: [delivery('alpha-old')], next_cursor: null } : [incident('alpha-old')])

  it('removes A’s rows at once, while B is still loading', async () => {
    const leaks = open(view)
    await sees(a)
    const answerB = holdNext(`GET ${B}/${path}`)
    await switchTo('ws_b')
    expect(text()).not.toContain('alpha')
    await answerB(empty())
    expect(leaks).toEqual([])
  })

  it('shows B’s failure with none of A’s rows', async () => {
    const leaks = open(view)
    await sees(a)
    answerNext(`GET ${B}/${path}`, failed)
    await switchTo('ws_b')
    await screen.findByRole('alert')
    expect(text()).not.toContain('alpha')
    expect(leaks).toEqual([])
  })

  it.each([
    ['success', stale],
    ['failure', failed],
  ])('ignores A’s late %s while B is shown', async (_, late) => {
    const answerA = holdNext(`GET ${A}/${path}`)
    const leaks = open(view)
    await switchTo('ws_b')
    await sees(b)
    await answerA(late())
    expect(text()).toContain(b)
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(leaks).toEqual([])
  })

  it.each([
    ['success', stale],
    ['failure', failed],
  ])('ignores the first request’s late %s after A → B → A', async (_, late) => {
    const answerFirst = holdNext(`GET ${A}/${path}`)
    open(view)
    await switchTo('ws_b')
    await switchTo('ws_a')
    await sees(a)
    await answerFirst(late())
    expect(text()).toContain(a)
    expect(text()).not.toContain('alpha-old')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })
})

describe('filters and pagination reset per workspace', () => {
  it('IncidentsList starts B on page 1 with no search or category', async () => {
    const page = Array.from({ length: 20 }, (_, i) => ({ ...incident('alpha'), incident_id: `inc_alpha_${i}` }))
    answerNext(`GET ${A}/incidents`, () => json(page))
    answerNext(`GET ${A}/incidents`, () => json(page))
    open(<IncidentsList />)
    await screen.findAllByText('alpha/repo')
    press('Next page')
    await waitFor(() => expect(asked(`${A}/incidents`).at(-1)?.query.get('offset')).toBe('20'))
    await screen.findByText(/page 2/i, { selector: '.in-count' })
    fireEvent.change(screen.getByLabelText('Search incidents'), { target: { value: 'alpha' } })
    fireEvent.change(screen.getByLabelText('Filter by category'), { target: { value: 'lint_formatting' } })

    await switchTo('ws_b')
    await sees('beta/repo')
    expect(asked(`${B}/incidents`).map((r) => r.query.get('offset'))).toEqual(['0'])
    expect(screen.getByLabelText('Search incidents')).toHaveValue('')
    expect(screen.getByLabelText('Filter by category')).toHaveValue('all')
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeDisabled()
  })

  it('WebhookDeliveriesView never sends A’s cursor or filter to B, and closes A’s drawer', async () => {
    open(<WebhookDeliveriesView />)
    await sees('dlv-alpha')
    press('Exhausted')
    await sees('dlv-alpha')
    await waitFor(() => expect(screen.getByRole('button', { name: /Older/ })).toBeEnabled())
    press(/Older/)
    await waitFor(() => expect(asked(`${A}/deliveries`).at(-1)?.query.get('cursor')).toBe('cursor_alpha'))
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'dlv' } })
    press('Open details for delivery dlv-alpha')
    expect(screen.getByRole('dialog')).toBeInTheDocument()

    await switchTo('ws_b')
    await sees('dlv-beta')
    const requests = asked(`${B}/deliveries`)
    expect(requests).toHaveLength(1)
    expect(requests[0].query.get('cursor')).toBeNull()
    expect(requests[0].query.getAll('status')).toEqual([])
    expect(screen.getByRole('searchbox')).toHaveValue('')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Newer/ })).toBeDisabled()
  })
})

describe('IncidentDetailWorkspace across a workspace switch', () => {
  const openDetail = () =>
    render(
      <MemoryRouter initialEntries={['/app/incidents/inc_1']}>
        <Link to="/app/incidents/inc_2">next incident</Link>
        <Routes>
          <Route path="/app/incidents/:incidentId" element={<IncidentDetailWorkspace />} />
        </Routes>
      </MemoryRouter>
    )

  it('drops A’s incident at once and shows B’s "not found" with no details', async () => {
    openDetail()
    await sees('alpha/repo')
    const answerB = holdNext(`GET ${B}/incidents/inc_1`)
    await switchTo('ws_b')
    expect(text()).not.toContain('alpha')
    expect(text()).not.toContain('unused import')
    await answerB(json({ detail: 'Incident not found' }, 404))
    expect(text()).toContain("Incident 'inc_1' not found.")
    expect(text()).not.toContain('unused import')
  })

  it.each([
    ['success', () => json(detail('alpha'))],
    ['failure', failed],
  ])('ignores A’s late %s while B is shown', async (_, late) => {
    const answerA = holdNext(`GET ${A}/incidents/inc_1`)
    openDetail()
    await switchTo('ws_b')
    await sees('not found')
    await answerA(late())
    expect(text()).toContain("Incident 'inc_1' not found.")
    expect(text()).not.toContain('alpha')
  })

  it.each([
    ['success', () => json(detail('alpha-old'))],
    ['failure', failed],
  ])('ignores the first request’s late %s after A → B → A', async (_, late) => {
    const answerFirst = holdNext(`GET ${A}/incidents/inc_1`)
    openDetail()
    await switchTo('ws_b')
    await switchTo('ws_a')
    await sees('alpha/repo')
    await answerFirst(late())
    expect(text()).toContain('alpha/repo')
    expect(text()).not.toContain('alpha-old')
    expect(text()).not.toContain('database unavailable')
  })

  it('ignores a previous incident’s late answer after opening another one', async () => {
    const answerFirst = holdNext(`GET ${A}/incidents/inc_1`)
    openDetail()
    fireEvent.click(screen.getByText('next incident'))
    await sees('alpha/repo')
    await answerFirst(json(detail('alpha-old')))
    expect(text()).not.toContain('alpha-old')
  })
})

describe('accepting an invitation', () => {
  beforeEach(() => {
    server.invitations = [INVITATION]
  })
  const joinedOnServer = () => {
    server.invitations = []
    server.workspaces = [...ME.workspaces, JOINED]
  }
  const accept = async () => {
    const answer = holdNext('POST /v1/me/invitations/inv_1/accept')
    open(<OnboardingView />)
    fireEvent.click(await screen.findByRole('button', { name: 'Accept' }))
    return answer
  }

  it('opens the joined workspace when the user stayed put', async () => {
    const answer = await accept()
    joinedOnServer()
    await answer(json(JOINED))
    await waitFor(() => expect(session.workspaceId()).toBe('ws_c'))
  })

  it('keeps the user in the workspace they switched to, and still records the join', async () => {
    const answer = await accept()
    await switchTo('ws_b')
    joinedOnServer()
    await answer(json(JOINED))
    await waitFor(() => expect(session.getState().me?.workspaces).toHaveLength(3))
    await act(async () => {})
    expect(session.workspaceId()).toBe('ws_b')
    expect(sent.filter((r) => r.method !== 'GET')).toHaveLength(1) // nothing undoes the acceptance

    await switchTo('ws_a')
    await screen.findByRole('heading', { level: 1 })
    expect(screen.queryByRole('button', { name: 'Accept' })).not.toBeInTheDocument()
  })

  it('refetches when it finishes after A → B → A, without moving the user', async () => {
    const answer = await accept()
    await switchTo('ws_b')
    await switchTo('ws_a')
    await screen.findByRole('button', { name: 'Accept' }) // still pending on the server
    joinedOnServer()
    await answer(json(JOINED))
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Accept' })).not.toBeInTheDocument())
    expect(session.getState().me?.workspaces).toHaveLength(3)
    expect(session.workspaceId()).toBe('ws_a')
  })

  it('drops an invitation error on switching', async () => {
    const answer = await accept()
    await answer(json({ detail: 'invitation_not_found' }, 404))
    await screen.findByRole('alert')
    await switchTo('ws_b')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('ignores a late failure, also after switching back', async () => {
    const answer = await accept()
    await switchTo('ws_b')
    await switchTo('ws_a')
    await answer(json({ detail: 'invitation_not_found' }, 404))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(session.workspaceId()).toBe('ws_a')
  })
})

describe('a change that finishes after the user returns', () => {
  const startLink = async (view: React.ReactNode) => {
    const answer = holdNext(`POST ${A}/installations`)
    open(view)
    fireEvent.click(await screen.findByRole('button', { name: 'Find installations' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Link' }))
    return answer
  }

  it('refreshes installations and repositories', async () => {
    const answer = await startLink(<RepositoriesView />)
    await switchTo('ws_b')
    await switchTo('ws_a')
    await sees('No repositories.')
    server.linked = true
    await answer(json(INSTALLATION, 201))
    await sees('alpha/linked')
    expect(screen.getByRole('button', { name: 'Sync repositories' })).toBeInTheDocument()
  })

  it('does not refetch the other workspace, and is there on return', async () => {
    const answer = await startLink(<RepositoriesView />)
    await switchTo('ws_b')
    await sees('No repositories.')
    const before = sent.length
    server.linked = true
    await answer(json(INSTALLATION, 201))
    expect(sent).toHaveLength(before)
    await switchTo('ws_a')
    await sees('alpha/linked')
  })

  it('refreshes after a late failure too, since the server may have applied it', async () => {
    const answer = await startLink(<RepositoriesView />)
    await switchTo('ws_b')
    await switchTo('ws_a')
    await sees('No repositories.')
    server.linked = true
    await answer(failed())
    await sees('alpha/linked')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('refreshes the Overview, and an older load cannot undo it', async () => {
    const answer = await startLink(<OverviewView />)
    await switchTo('ws_b')
    const answerOlder = holdNext(`GET ${A}/installations`) // the Overview's load on return
    await switchTo('ws_a')
    server.linked = true
    await answer(json(INSTALLATION, 201))
    const count = () => screen.getByText('GitHub installations').nextSibling
    await waitFor(() => expect(count()).toHaveTextContent('1'))
    await answerOlder(json([]))
    expect(count()).toHaveTextContent('1')
    expect(screen.queryByRole('heading', { name: 'Connect a repository' })).not.toBeInTheDocument()
  })

  it('refreshes members and keeps what the user has since typed', async () => {
    const answer = holdNext(`POST ${A}/invitations`)
    open(<MembersView />)
    const login = () => screen.getByLabelText('GitHub username')
    fireEvent.change(login(), { target: { value: 'alice' } })
    press('Send invitation')
    await switchTo('ws_b')
    await switchTo('ws_a')
    await act(async () => {})
    fireEvent.change(login(), { target: { value: 'bob' } })
    server.invited = true
    await answer(json({ ...INVITATION, github_login: 'alice' }, 201))
    await sees('@alice')
    expect(login()).toHaveValue('bob')
  })
})
