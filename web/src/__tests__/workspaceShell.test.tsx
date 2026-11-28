import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { WorkspaceSwitcher } from '../components/Layout/WorkspaceSwitcher'
import { RepositoriesView } from '../components/Workspace/RepositoriesView'
import { ApiError, apiClient } from '../services/api'
import { session } from '../services/session'
import type { Me } from '../types/api'

const ME: Me = {
  user_id: 'usr_1',
  github_login: 'octo',
  display_name: null,
  avatar_url: null,
  session_expires_at: '2026-11-28T00:00:00Z',
  workspaces: [
    { workspace_id: 'ws_a', kind: 'team', name: 'Platform', slug: 'platform', role: 'owner' },
    { workspace_id: 'ws_b', kind: 'personal', name: 'Personal', slug: 'personal', role: 'viewer' },
  ],
}

beforeEach(() => {
  vi.restoreAllMocks()
  session.reset()
  session.signedIn(ME)
  session.selectWorkspace('ws_a')
})

describe('WorkspaceSwitcher', () => {
  it('lists only the signed-in user’s workspaces and switches the scoped workspace', () => {
    render(<WorkspaceSwitcher />)
    const select = screen.getByRole('combobox', { name: 'Workspace' })
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual([
      'Platform · team · owner',
      'Personal · personal · viewer',
    ])
    fireEvent.change(select, { target: { value: 'ws_b' } })
    expect(session.workspaceId()).toBe('ws_b')
  })

  it('renders nothing when signed out', () => {
    session.signedOut()
    const { container } = render(<WorkspaceSwitcher />)
    expect(container).toBeEmptyDOMElement()
  })
})

describe('RepositoriesView', () => {
  const renderView = () =>
    render(
      <MemoryRouter>
        <RepositoriesView />
      </MemoryRouter>
    )

  it('lists the workspace’s connected repositories', async () => {
    vi.spyOn(apiClient, 'getInstallations').mockResolvedValue([
      { installation_id: 7, account_login: 'crlabs', account_type: 'Organization' },
    ])
    vi.spyOn(apiClient, 'getRepositories').mockResolvedValue([
      { github_repository_id: 1, full_name: 'crlabs/api', private: true, installation_id: 7 },
      { github_repository_id: 2, full_name: 'crlabs/site', private: false, installation_id: 7 },
    ])
    renderView()
    expect(await screen.findByText('crlabs/api')).toBeInTheDocument()
    expect(screen.getByText('Private')).toBeInTheDocument()
    expect(screen.getByText('Public')).toBeInTheDocument()
  })

  it('says there are no repositories instead of showing an empty table', async () => {
    vi.spyOn(apiClient, 'getInstallations').mockResolvedValue([])
    vi.spyOn(apiClient, 'getRepositories').mockResolvedValue([])
    renderView()
    expect(await screen.findByText('No repositories. Link an installation, then sync it.')).toBeInTheDocument()
    expect(screen.queryByRole('columnheader', { name: 'Repository' })).not.toBeInTheDocument()
  })

  it('shows an error, not an empty list, when the request fails', async () => {
    vi.spyOn(apiClient, 'getInstallations').mockResolvedValue([])
    vi.spyOn(apiClient, 'getRepositories').mockRejectedValue(new ApiError('down', 0, undefined, 'network'))
    renderView()
    await waitFor(() => expect(screen.getByText('Backend unreachable')).toBeInTheDocument())
    expect(screen.queryByText(/No repositories/)).not.toBeInTheDocument()
  })
})
