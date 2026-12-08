import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { InstallationsSection } from '../components/Workspace/InstallationsSection'
import { apiClient } from '../services/api'
import { session } from '../services/session'
import type { GitHubInstallation, Me } from '../types/api'

const TEAM = 'ws_team'
const PERSONAL = 'ws_personal'

const ME: Me = {
  user_id: 'usr_1',
  github_login: 'octo',
  display_name: null,
  avatar_url: null,
  session_expires_at: '2099-01-01T00:00:00Z',
  workspaces: [
    { workspace_id: TEAM, kind: 'team', name: 'CR Labs AI', slug: 'cr-labs-ai', role: 'owner' },
    { workspace_id: PERSONAL, kind: 'personal', name: 'Personal', slug: 'personal', role: 'owner' },
  ],
}

const ORG: GitHubInstallation = { installation_id: 7, account_login: 'crlabs-ai', account_type: 'Organization' }

/** A request that is still in flight until the test settles it. */
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const switchTo = (workspaceId: string) => act(async () => session.selectWorkspace(workspaceId))
const find = () => fireEvent.click(screen.getByRole('button', { name: 'Find installations' }))
const noLinkedYet = () => screen.findByText('No installation linked. Incidents appear once one is linked.')

beforeEach(() => {
  vi.restoreAllMocks()
  session.reset()
  session.signedIn(ME)
  session.selectWorkspace(TEAM)
  vi.spyOn(apiClient, 'getInstallations').mockResolvedValue([])
})

describe('InstallationsSection on a switch from CR Labs AI to Personal', () => {
  it('drops the linked installations and the lookup results', async () => {
    vi.spyOn(apiClient, 'getInstallations').mockImplementation(async () =>
      session.workspaceId() === TEAM ? [{ ...ORG, installation_id: 8, account_login: 'linked-to-team' }] : []
    )
    vi.spyOn(apiClient, 'getAvailableInstallations').mockResolvedValue([ORG])
    render(<InstallationsSection />)
    expect(await screen.findByText('linked-to-team')).toBeInTheDocument()
    find()
    expect(await screen.findByRole('button', { name: 'Link' })).toBeInTheDocument()

    await switchTo(PERSONAL)

    expect(await noLinkedYet()).toBeInTheDocument()
    expect(screen.queryByText('linked-to-team')).not.toBeInTheDocument()
    expect(screen.queryByText('crlabs-ai')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Link' })).not.toBeInTheDocument()
  })

  it('drops an action error', async () => {
    vi.spyOn(apiClient, 'getAvailableInstallations').mockResolvedValue([ORG])
    vi.spyOn(apiClient, 'linkInstallation').mockRejectedValue(new Error('installation_not_accessible'))
    render(<InstallationsSection />)
    find()
    fireEvent.click(await screen.findByRole('button', { name: 'Link' }))
    expect(await screen.findByRole('alert')).toBeInTheDocument()

    await switchTo(PERSONAL)

    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('clears the loading state and ignores the late lookup, also after switching back', async () => {
    const lookup = deferred<GitHubInstallation[]>()
    vi.spyOn(apiClient, 'getAvailableInstallations').mockReturnValue(lookup.promise)
    render(<InstallationsSection />)
    find()
    expect(screen.getByRole('button', { name: 'Checking GitHub…' })).toBeDisabled()

    await switchTo(PERSONAL)
    expect(screen.getByRole('button', { name: 'Find installations' })).toBeEnabled()
    await switchTo(TEAM)
    await act(async () => lookup.resolve([ORG]))

    expect(screen.queryByText('crlabs-ai')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Find installations' })).toBeEnabled()
  })

  it('ignores a late failure', async () => {
    const lookup = deferred<GitHubInstallation[]>()
    vi.spyOn(apiClient, 'getAvailableInstallations').mockReturnValue(lookup.promise)
    render(<InstallationsSection />)
    find()

    await switchTo(PERSONAL)
    await act(async () => lookup.reject(new Error('github_unavailable')))

    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('does not refresh the current view when a previous workspace’s link finishes late', async () => {
    const link = deferred<GitHubInstallation>()
    const onChange = vi.fn()
    vi.spyOn(apiClient, 'getAvailableInstallations').mockResolvedValue([ORG])
    vi.spyOn(apiClient, 'linkInstallation').mockReturnValue(link.promise)
    render(<InstallationsSection onChange={onChange} />)
    find()
    const linkButton = await screen.findByRole('button', { name: 'Link' })
    onChange.mockClear() // the lookup itself also notifies the parent
    fireEvent.click(linkButton)

    await switchTo(PERSONAL)
    await noLinkedYet()
    const loads = vi.mocked(apiClient.getInstallations).mock.calls.length
    await act(async () => link.resolve(ORG))

    expect(onChange).not.toHaveBeenCalled()
    expect(apiClient.getInstallations).toHaveBeenCalledTimes(loads)
  })

  it('asks the backend again in Personal and shows the backend’s refusal', async () => {
    const lookup = vi.spyOn(apiClient, 'getAvailableInstallations').mockResolvedValue([ORG])
    const link = vi
      .spyOn(apiClient, 'linkInstallation')
      .mockRejectedValue(new Error('personal_workspace_own_account_only'))
    render(<InstallationsSection />)
    find()
    await screen.findByRole('button', { name: 'Link' })

    await switchTo(PERSONAL)
    find()
    fireEvent.click(await screen.findByRole('button', { name: 'Link' }))

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Use a team workspace'))
    expect(lookup).toHaveBeenCalledTimes(2)
    expect(link).toHaveBeenCalledWith(ORG.installation_id)
  })
})
