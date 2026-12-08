import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { WorkspaceSwitcher } from '../components/Layout/WorkspaceSwitcher'
import { MembersView } from '../components/Workspace/MembersView'
import { SettingsView } from '../components/Workspace/SettingsView'
import { session } from '../services/session'
import type { Me, WorkspaceMember } from '../types/api'

// The real API client runs; only fetch is replaced, so each request's workspace URL is checked.

const A = '/v1/workspaces/ws_a'
const B = '/v1/workspaces/ws_b'

const ME: Me = {
  user_id: 'usr_1',
  github_login: 'octo',
  display_name: null,
  avatar_url: null,
  session_expires_at: '2099-01-01T00:00:00Z',
  workspaces: [
    { workspace_id: 'ws_a', kind: 'team', name: 'Alpha', slug: 'alpha', role: 'owner' },
    { workspace_id: 'ws_b', kind: 'team', name: 'Beta', slug: 'beta', role: 'owner' },
  ],
}

const member = (user_id: string, github_login: string, role: WorkspaceMember['role']): WorkspaceMember => ({
  user_id,
  github_login,
  display_name: null,
  avatar_url: null,
  role,
  slack_user_id: null,
  slack_mapped_by_login: null,
  slack_mapped_at: null,
  joined_at: '2026-01-01T00:00:00Z',
})

// The same person is in both workspaces, so React would otherwise reuse their row and its draft.
const MEMBERS = [member('usr_1', 'octo', 'owner'), member('usr_2', 'hubot', 'viewer')]

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
const empty = () => new Response(null, { status: 204 })
const refused = (detail: string) => json({ detail }, 403)

interface Sent {
  method: string
  path: string
  body: unknown
}
let sent: Sent[] = []
let answers = new Map<string, () => Response | Promise<Response>>()

/** Hold one request open until the test settles it. */
function hold(request: string) {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((res) => {
    resolve = res
  })
  answers.set(request, () => promise)
  return (response: Response) => act(async () => resolve(response))
}

function fallback(method: string, path: string): Response {
  if (method !== 'GET') return empty()
  if (path === '/v1/me') return json(ME)
  if (path.endsWith('/members')) return json(MEMBERS)
  if (path.endsWith('/repositories')) {
    const name = path.startsWith(A) ? 'alpha/repo' : 'beta/repo'
    return json([{ github_repository_id: 1, full_name: name, private: false, installation_id: 1 }])
  }
  return json([]) // invitations, installations
}

beforeEach(() => {
  sent = []
  answers = new Map()
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const path = new URL(url, 'http://test').pathname
    sent.push({ method, path, body: init?.body ? JSON.parse(String(init.body)) : undefined })
    return (await answers.get(`${method} ${path}`)?.()) ?? fallback(method, path)
  })
  localStorage.clear()
  session.reset()
  session.signedIn(ME)
  session.selectWorkspace('ws_a')
})

afterEach(() => vi.unstubAllGlobals())

const switchTo = (id: 'ws_a' | 'ws_b') => act(async () => session.selectWorkspace(id))
const field = (label: string) => screen.getByLabelText<HTMLInputElement>(label)
const type = (label: string, value: string) => fireEvent.change(field(label), { target: { value } })
const press = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const writes = () => sent.filter((r) => r.method !== 'GET')

describe('SettingsView across a workspace switch', () => {
  const open = async () => {
    render(
      <MemoryRouter>
        <SettingsView />
      </MemoryRouter>
    )
    await screen.findByText('alpha/repo')
  }

  it('clears the rename draft, keeps account-wide choices, and stays clear after switching back', async () => {
    await open()
    type('New name', 'Alpha renamed')
    type('Create a team workspace', 'Gamma')
    fireEvent.click(screen.getByRole('radio', { name: 'Light' }))

    await switchTo('ws_b')
    expect(field('New name')).toHaveValue('')
    expect(field('Create a team workspace')).toHaveValue('Gamma')
    expect(screen.getByRole('radio', { name: 'Light' })).toBeChecked()

    await switchTo('ws_a')
    expect(field('New name')).toHaveValue('')
    expect(field('Create a team workspace')).toHaveValue('Gamma')
  })

  it('never shows the previous workspace’s repositories while the new ones load', async () => {
    await open()
    const answer = hold(`GET ${B}/repositories`)
    await switchTo('ws_b')
    expect(screen.queryByText('alpha/repo')).not.toBeInTheDocument()
    await answer(json([]))
  })

  it('drops a workspace error on switching', async () => {
    answers.set(`PATCH ${A}`, () => refused('owner_required'))
    await open()
    type('New name', 'Alpha renamed')
    press('Rename')
    expect(await screen.findByRole('alert')).toHaveTextContent('Only a workspace owner')

    await switchTo('ws_b')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    await switchTo('ws_a')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('keeps an account-wide error on switching', async () => {
    answers.set('POST /v1/auth/logout', () => refused('github_unavailable'))
    await open()
    press('Sign out')
    await screen.findByRole('alert')
    await switchTo('ws_b')
    expect(screen.getByRole('alert')).toHaveTextContent('GitHub could not be reached')
  })

  it('keeps the new workspace’s draft when an old rename succeeds late, and still refreshes names', async () => {
    const answer = hold(`PATCH ${A}`)
    await open()
    type('New name', 'Alpha renamed')
    press('Rename')

    await switchTo('ws_b')
    type('New name', 'Beta draft')
    await answer(empty())

    await waitFor(() => expect(sent.some((r) => r.path === '/v1/me')).toBe(true))
    expect(field('New name')).toHaveValue('Beta draft')
    expect(session.workspaceId()).toBe('ws_b')
  })

  it.each([
    ['rename', `PATCH ${A}`, () => (type('New name', 'Alpha renamed'), press('Rename'))],
    ['leave', `POST ${A}/leave`, () => press('Leave workspace')],
  ])('ignores a late %s failure, also after switching back', async (_, request, submit) => {
    const answer = hold(request)
    await open()
    submit()

    await switchTo('ws_b')
    await switchTo('ws_a')
    type('New name', 'Second draft')
    await answer(refused('owner_required'))

    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(field('New name')).toHaveValue('Second draft')
  })

  it('sends rename and leave to the workspace selected now', async () => {
    await open()
    type('New name', 'Alpha draft')
    await switchTo('ws_b')
    type('New name', 'Beta renamed')
    press('Rename')
    await waitFor(() => expect(writes()).toHaveLength(1))
    press('Leave workspace')
    await waitFor(() => expect(writes()).toHaveLength(2))

    expect(writes()).toEqual([
      { method: 'PATCH', path: B, body: { name: 'Beta renamed' } },
      { method: 'POST', path: `${B}/leave`, body: undefined },
    ])
  })

  const created = { workspace_id: 'ws_c', kind: 'team', name: 'Gamma', slug: 'gamma', role: 'owner' } as const
  const withCreated = () =>
    answers.set('GET /v1/me', () => json({ ...ME, workspaces: [...ME.workspaces, created] }))

  it('opens a newly created workspace when the user stayed put', async () => {
    answers.set('POST /v1/workspaces', () => json(created, 201))
    withCreated()
    await open()
    type('Create a team workspace', 'Gamma')
    press('Create')
    await waitFor(() => expect(session.workspaceId()).toBe('ws_c'))
  })

  it('does not pull the user out of the workspace they switched to while creating', async () => {
    const answer = hold('POST /v1/workspaces')
    withCreated()
    await open()
    type('Create a team workspace', 'Gamma')
    press('Create')

    await switchTo('ws_b')
    await answer(json(created, 201))

    await waitFor(() => expect(session.getState().me?.workspaces).toHaveLength(3))
    await act(async () => {})
    expect(session.workspaceId()).toBe('ws_b')
    expect(field('Create a team workspace')).toHaveValue('')
  })
})

describe('MembersView across a workspace switch', () => {
  const SLACK = 'Slack user ID for hubot'
  const open = async () => {
    render(<MembersView />)
    await screen.findByText('hubot')
  }
  const switchAndLoad = async (id: 'ws_a' | 'ws_b') => {
    await switchTo(id)
    await screen.findByText('hubot')
  }

  it('clears the invite and Slack drafts, also after switching back', async () => {
    await open()
    type('GitHub username', 'alice')
    type('Role', 'admin')
    type(SLACK, 'UALPHA')

    for (const id of ['ws_b', 'ws_a'] as const) {
      await switchAndLoad(id)
      expect(field('GitHub username')).toHaveValue('')
      expect(field('Role')).toHaveValue('viewer')
      expect(field(SLACK)).toHaveValue('')
    }
  })

  it('never shows the previous workspace’s members while the new ones load', async () => {
    await open()
    const answer = hold(`GET ${B}/members`)
    await switchTo('ws_b')
    expect(screen.queryByText('hubot')).not.toBeInTheDocument()
    await answer(json([]))
  })

  it('drops the invitation status and the error on switching', async () => {
    answers.set(`POST ${A}/invitations`, () =>
      json({ github_login: 'alice', github_user_id: 9, role: 'viewer' }, 201)
    )
    answers.set(`DELETE ${A}/members/usr_2`, () => refused('insufficient_role'))
    await open()
    type('GitHub username', 'alice')
    press('Send invitation')
    expect(await screen.findByRole('status')).toHaveTextContent('Invited @alice')
    await switchAndLoad('ws_b')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()

    await switchAndLoad('ws_a')
    press('Remove')
    await screen.findByRole('alert')
    await switchAndLoad('ws_b')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('ignores a late invitation success, also after switching back', async () => {
    const answer = hold(`POST ${A}/invitations`)
    await open()
    type('GitHub username', 'alice')
    press('Send invitation')

    await switchAndLoad('ws_b')
    type('GitHub username', 'bob')
    await answer(json({ github_login: 'alice', github_user_id: 9, role: 'viewer' }, 201))
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(field('GitHub username')).toHaveValue('bob')

    await switchAndLoad('ws_a')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('ignores a late failure', async () => {
    const answer = hold(`PUT ${A}/members/usr_2/slack`)
    await open()
    type(SLACK, 'UALPHA')
    fireEvent.submit(field(SLACK).closest('form')!)

    await switchAndLoad('ws_b')
    type(SLACK, 'UBETA')
    await answer(refused('slack_user_already_mapped'))

    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(field(SLACK)).toHaveValue('UBETA')
  })

  it('sends invitations, role changes, Slack mappings and removals to the workspace selected now', async () => {
    answers.set(`POST ${B}/invitations`, () => json({ github_login: 'bob', github_user_id: 10, role: 'viewer' }, 201))
    await open()
    type('GitHub username', 'alice')
    type(SLACK, 'UALPHA')
    await switchAndLoad('ws_b')

    type('GitHub username', 'bob')
    press('Send invitation')
    await waitFor(() => expect(writes()).toHaveLength(1))
    fireEvent.change(field('Role for hubot'), { target: { value: 'approver' } })
    await waitFor(() => expect(writes()).toHaveLength(2))
    type(SLACK, 'UBETA')
    fireEvent.submit(field(SLACK).closest('form')!)
    await waitFor(() => expect(writes()).toHaveLength(3))
    press('Remove')
    await waitFor(() => expect(writes()).toHaveLength(4))

    expect(writes()).toEqual([
      { method: 'POST', path: `${B}/invitations`, body: { github_login: 'bob', role: 'viewer' } },
      { method: 'PATCH', path: `${B}/members/usr_2`, body: { role: 'approver' } },
      { method: 'PUT', path: `${B}/members/usr_2/slack`, body: { slack_user_id: 'UBETA' } },
      { method: 'DELETE', path: `${B}/members/usr_2`, body: undefined },
    ])
  })
})

describe('Slack ID field and the server', () => {
  const SLACK = 'Slack user ID for hubot'
  const SAVE_A = `PUT ${A}/members/usr_2/slack`
  /** What the server holds for hubot in workspace A, and whether an owner has attested it. */
  let stored: { slack: string | null; attested: boolean }
  beforeEach(() => {
    stored = { slack: null, attested: false }
  })
  const open = async () => {
    render(<MembersView />)
    await screen.findByText('hubot')
  }
  const go = async (id: 'ws_a' | 'ws_b') => {
    await switchTo(id)
    await screen.findByText('hubot')
  }
  const saveButton = () => screen.getByRole('button', { name: 'Save' })
  const enter = () => act(async () => void fireEvent.submit(field(SLACK).closest('form')!))
  const sentIds = () =>
    writes()
      .filter((r) => r.path.endsWith('/slack'))
      .map((r) => (r.body as { slack_user_id: string | null }).slack_user_id)
  /** Save UNEW in A, leave for B and come back while the request is still pending. */
  const pendingSaveThenReturn = async () => {
    const answer = hold(SAVE_A)
    await open()
    type(SLACK, 'UNEW')
    fireEvent.submit(field(SLACK).closest('form')!)
    await go('ws_b')
    await go('ws_a')
    return async () => {
      stored = { slack: 'UNEW', attested: true }
      await answer(empty())
    }
  }
  // One member, so there is one field and one Save button.
  beforeEach(() => {
    answers.set(`GET ${A}/members`, () =>
      json([
        {
          ...MEMBERS[1],
          role: 'approver',
          slack_user_id: stored.slack,
          slack_mapped_by_login: stored.attested ? 'octo' : null,
          slack_mapped_at: stored.attested ? '2026-01-02T00:00:00Z' : null,
        },
      ])
    )
    answers.set(`GET ${B}/members`, () => json([{ ...MEMBERS[1], role: 'approver' }]))
  })

  it('cannot send null from the not-yet-updated field while the save is pending', async () => {
    await pendingSaveThenReturn()
    expect(field(SLACK)).toHaveValue('')
    expect(saveButton()).toBeDisabled()
    await enter()
    expect(sentIds()).toEqual(['UNEW'])
  })

  it('fills the field from the server when the delayed save lands after A → B → A', async () => {
    const land = await pendingSaveThenReturn()
    await land()
    await waitFor(() => expect(field(SLACK)).toHaveValue('UNEW'))
    fireEvent.click(saveButton())
    await waitFor(() => expect(sentIds()).toEqual(['UNEW', 'UNEW']))
  })

  it('shows the server value when the save lands while the user is still in B', async () => {
    const answer = hold(SAVE_A)
    await open()
    type(SLACK, 'UNEW')
    await enter()
    await go('ws_b')
    stored = { slack: 'UNEW', attested: true }
    await answer(empty())
    await go('ws_a')
    expect(field(SLACK)).toHaveValue('UNEW')
  })

  it('keeps what the user typed after returning when the delayed save lands', async () => {
    const land = await pendingSaveThenReturn()
    type(SLACK, 'UTYPED')
    await land()
    await screen.findByText(/attested by @octo/)
    expect(field(SLACK)).toHaveValue('UTYPED')
    await enter()
    expect(sentIds()).toEqual(['UNEW', 'UTYPED'])
  })

  it('never submits an untouched empty field', async () => {
    await open()
    expect(saveButton()).toBeDisabled()
    type(SLACK, 'U1')
    type(SLACK, '')
    expect(saveButton()).toBeDisabled()
    await enter()
    expect(writes()).toEqual([])
  })

  it('clears a mapping when the user empties the field and saves', async () => {
    stored = { slack: 'UOLD', attested: true }
    answers.set(SAVE_A, () => {
      stored = { slack: null, attested: false }
      return empty()
    })
    await open()
    expect(field(SLACK)).toHaveValue('UOLD')
    type(SLACK, '')
    expect(field(SLACK)).toHaveValue('')
    fireEvent.click(saveButton())
    await waitFor(() => expect(saveButton()).toBeDisabled())
    expect(sentIds()).toEqual([null])
    expect(field(SLACK)).toHaveValue('')
  })

  it('can re-save an unchanged ID, which is how an owner attests it again', async () => {
    stored = { slack: 'UOLD', attested: false }
    await open()
    fireEvent.click(saveButton())
    await waitFor(() => expect(sentIds()).toEqual(['UOLD']))
  })

  it('follows the server again after its own save, so a later change is not masked', async () => {
    answers.set(SAVE_A, () => {
      stored = { slack: 'UONE', attested: true }
      return empty()
    })
    await open()
    type(SLACK, 'UONE')
    await enter()
    await screen.findByText(/attested by @octo/)

    stored = { slack: 'UTWO', attested: true } // changed elsewhere
    fireEvent.change(field('Role for hubot'), { target: { value: 'admin' } }) // any action reloads
    await waitFor(() => expect(field(SLACK)).toHaveValue('UTWO'))
  })

  it('keeps the typed ID when the save fails', async () => {
    answers.set(SAVE_A, () => refused('slack_user_already_mapped'))
    await open()
    type(SLACK, 'UTAKEN')
    await enter()
    await screen.findByRole('alert')
    expect(field(SLACK)).toHaveValue('UTAKEN')
    expect(saveButton()).toBeEnabled()
  })
})

describe('team creation and navigation', () => {
  const personal = { workspace_id: 'ws_p', kind: 'personal', name: 'Personal', slug: 'personal', role: 'owner' } as const
  const gamma = { workspace_id: 'ws_c', kind: 'team', name: 'Gamma', slug: 'gamma', role: 'owner' } as const
  const before = [...ME.workspaces, personal]

  const startCreating = async () => {
    session.signedIn({ ...ME, workspaces: before })
    session.selectWorkspace('ws_a')
    answers.set('GET /v1/me', () => json({ ...ME, workspaces: [...before, gamma] }))
    const answer = hold('POST /v1/workspaces')
    render(
      <MemoryRouter initialEntries={['/settings']}>
        <WorkspaceSwitcher />
        <Link to="/elsewhere">leave settings</Link>
        <Link to="/settings">open settings</Link>
        <Routes>
          <Route path="/settings" element={<SettingsView />} />
          <Route path="/elsewhere" element={<p>another page</p>} />
        </Routes>
      </MemoryRouter>
    )
    type('Create a team workspace', 'Gamma')
    press('Create')
    return async () => {
      await answer(json(gamma, 201))
      await waitFor(() => expect(screen.getByRole('option', { name: 'Gamma · team · owner' })).toBeInTheDocument())
      await act(async () => {})
    }
  }
  const onlyOneWrite = () => expect(writes().map((r) => `${r.method} ${r.path}`)).toEqual(['POST /v1/workspaces'])

  it('opens the new team when the user stays on Settings', async () => {
    const finish = await startCreating()
    await finish()
    expect(session.workspaceId()).toBe('ws_c')
    onlyOneWrite()
  })

  it('stays in Personal when the user switched there meanwhile', async () => {
    const finish = await startCreating()
    await act(async () => session.selectWorkspace('ws_p'))
    await finish()
    expect(session.workspaceId()).toBe('ws_p')
    onlyOneWrite()
  })

  it('does not switch when the user has left Settings', async () => {
    const finish = await startCreating()
    fireEvent.click(screen.getByText('leave settings'))
    await finish()
    expect(session.workspaceId()).toBe('ws_a')
    expect(screen.getByText('another page')).toBeInTheDocument()
    onlyOneWrite()
  })

  it('has the team ready to select when the user comes back, without having moved them', async () => {
    const finish = await startCreating()
    fireEvent.click(screen.getByText('leave settings'))
    fireEvent.click(screen.getByText('open settings'))
    await finish()
    expect(session.workspaceId()).toBe('ws_a')
    fireEvent.change(screen.getByRole('combobox', { name: 'Workspace' }), { target: { value: 'ws_c' } })
    expect(session.workspaceId()).toBe('ws_c')
    onlyOneWrite()
  })
})
