import React, { useState, useSyncExternalStore } from 'react'
import { useNavigate } from 'react-router-dom'
import { Moon, Sun } from 'lucide-react'
import { useMounted } from '../../hooks/useWorkspaceChanges'
import { readTheme, saveTheme, type ConsoleTheme } from '../../lib/consoleTheme'
import { apiClient, refreshSession } from '../../services/api'
import { session } from '../../services/session'
import type { WorkspaceSummary } from '../../types/api'
import { ApiErrorPanel } from '../Common/ApiErrorPanel'
import { InstallationsSection } from './InstallationsSection'
import { actionMessage, useWorkspaceData } from './useAsync'
import styles from './Workspace.module.css'

const loadRepositories = () => apiClient.getRepositories()

/** Profile, sessions, the selected workspace, and its GitHub installations and repositories. */
export const SettingsView: React.FC = () => {
  const state = useSyncExternalStore(session.subscribe, session.getState, session.getState)
  const navigate = useNavigate()
  // Account-wide state only: it survives a workspace switch.
  const [message, setMessage] = useState<string | null>(null)
  const [teamName, setTeamName] = useState('')
  const [theme, setTheme] = useState<ConsoleTheme>(readTheme)
  const mounted = useMounted()
  const { me, workspace } = state
  if (!me || !workspace) return null

  const act = async (action: () => Promise<unknown>) => {
    setMessage(null)
    try {
      await action()
    } catch (reason) {
      setMessage(actionMessage(reason))
    }
  }

  const signOut = (everywhere: boolean) =>
    act(async () => {
      await (everywhere ? apiClient.signOutEverywhere() : apiClient.signOut())
      session.signedOut(null)
      navigate('/login', { replace: true })
    })

  const createTeam = () =>
    act(async () => {
      // Open the new workspace only if the user is still here: not switched to another workspace
      // (even and back) and not gone to another page while it was created.
      const startedIn = session.workspaceId()
      let switched = false
      const unsubscribe = session.subscribe(() => {
        switched ||= session.workspaceId() !== startedIn
      })
      try {
        const created = await apiClient.createWorkspace(teamName)
        setTeamName('')
        await refreshSession() // the new team appears in the switcher either way
        if (mounted.current && !switched) session.selectWorkspace(created.workspace_id)
      } finally {
        unsubscribe()
      }
    })

  return (
    <div className={styles.view}>
      <header className={styles.head}>
        <h1 className={styles.title}>Settings</h1>
        <p className={styles.sub}>Your profile, sessions and the {workspace.name} workspace.</p>
      </header>

      {message && (
        <p className={styles.message} role="alert">
          {message}
        </p>
      )}

      <section className={styles.section} aria-labelledby="profile-title">
        <h2 id="profile-title" className={styles.sectionTitle}>
          Profile
        </h2>
        <div className={styles.person}>
          {me.avatar_url && <img className={styles.avatar} src={me.avatar_url} alt="" />}
          <span>
            {me.display_name ?? me.github_login} <span className="mono muted">@{me.github_login}</span>
          </span>
        </div>
        <p className={styles.note}>
          Signed in with GitHub. This session expires {new Date(me.session_expires_at).toLocaleString()}.
        </p>
        <div className={styles.row}>
          <button type="button" className="btn" onClick={() => void signOut(false)}>
            Sign out
          </button>
          <button type="button" className="btn btn-ghost" onClick={() => void signOut(true)}>
            Sign out of every session
          </button>
        </div>
      </section>

      <section className={styles.section} aria-labelledby="appearance-title">
        <h2 id="appearance-title" className={styles.sectionTitle}>
          Appearance
        </h2>
        <div className="theme-switch" role="radiogroup" aria-labelledby="appearance-title">
          {([['dark', 'Dark', Moon], ['light', 'Light', Sun]] as const).map(([value, label, Icon]) => (
            <button
              key={value}
              type="button"
              role="radio"
              aria-checked={theme === value}
              onClick={() => {
                setTheme(value)
                saveTheme(value)
              }}
            >
              <Icon size={14} aria-hidden="true" />
              {label}
            </button>
          ))}
        </div>
        <p className={styles.note}>Saved in this browser only.</p>
      </section>

      <section className={styles.section} aria-labelledby="workspace-title">
        <h2 id="workspace-title" className={styles.sectionTitle}>
          Workspace
        </h2>
        <p className={styles.note}>
          {workspace.kind === 'personal' ? 'Personal workspace' : 'Team workspace'} · <span className="mono">{workspace.slug}</span> · your role: {workspace.role}
        </p>
        <WorkspaceActions key={workspace.workspace_id} workspace={workspace} />
        <form
          className={styles.form}
          onSubmit={(event) => {
            event.preventDefault()
            void createTeam()
          }}
        >
          <label className={styles.label}>
            Create a team workspace
            <input className="input-text" value={teamName} onChange={(e) => setTeamName(e.target.value)} placeholder="Platform team" required minLength={2} maxLength={100} />
          </label>
          <button type="submit" className="btn">
            Create
          </button>
        </form>
      </section>

      <WorkspaceConnections key={workspace.workspace_id} />
    </div>
  )
}

/**
 * Rename and leave act on the selected workspace. Keyed by workspace, so the typed name, the error
 * and late responses never carry over to another one.
 */
const WorkspaceActions: React.FC<{ workspace: WorkspaceSummary }> = ({ workspace }) => {
  const [message, setMessage] = useState<string | null>(null)
  const [rename, setRename] = useState('')
  if (workspace.kind !== 'team') return null

  const act = async (action: () => Promise<unknown>) => {
    setMessage(null)
    try {
      await action()
    } catch (reason) {
      setMessage(actionMessage(reason))
    }
  }

  return (
    <>
      {message && (
        <p className={styles.message} role="alert">
          {message}
        </p>
      )}
      {workspace.role === 'owner' && (
        <form
          className={styles.form}
          onSubmit={(event) => {
            event.preventDefault()
            void act(async () => {
              await apiClient.renameWorkspace(rename)
              setRename('')
              await refreshSession()
            })
          }}
        >
          <label className={styles.label}>
            New name
            <input className="input-text" value={rename} onChange={(e) => setRename(e.target.value)} required minLength={2} maxLength={100} />
          </label>
          <button type="submit" className="btn">
            Rename
          </button>
        </form>
      )}
      <div className={styles.row}>
        <button
          type="button"
          className="btn btn-ghost"
          onClick={() =>
            void act(async () => {
              await apiClient.leaveWorkspace()
              await refreshSession()
            })
          }
        >
          Leave workspace
        </button>
      </div>
    </>
  )
}

/** The selected workspace's installations and repositories. Keyed by workspace, like the above. */
const WorkspaceConnections: React.FC = () => {
  const repositories = useWorkspaceData(loadRepositories)
  return (
    <>
      <InstallationsSection onChange={repositories.reload} />

      <section className={styles.section} aria-labelledby="repos-title">
        <h2 id="repos-title" className={styles.sectionTitle}>
          Repositories
        </h2>
        {repositories.error ? (
          <ApiErrorPanel error={repositories.error} onRetry={repositories.reload} subject="repositories" />
        ) : (repositories.data ?? []).length === 0 ? (
          <p className={styles.empty}>
            {repositories.loading ? 'Loading…' : 'No repositories yet. Link a GitHub App installation above.'}
          </p>
        ) : (
          <table className={styles.table}>
            <thead>
              <tr>
                <th scope="col">Repository</th>
                <th scope="col">Visibility</th>
              </tr>
            </thead>
            <tbody>
              {repositories.data?.map((repo) => (
                <tr key={repo.github_repository_id}>
                  <td className="mono">{repo.full_name}</td>
                  <td>{repo.private ? 'private' : 'public'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </>
  )
}
