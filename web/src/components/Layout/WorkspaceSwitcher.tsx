import React, { useSyncExternalStore } from 'react'
import { ChevronsUpDown } from 'lucide-react'
import { session } from '../../services/session'
import styles from './WorkspaceSwitcher.module.css'

/**
 * Which workspace every console view is scoped to. The selection is a preference, never a
 * credential: the backend checks membership on each request (ADR-0012).
 */
export const WorkspaceSwitcher: React.FC<{ collapsible?: boolean }> = ({ collapsible = false }) => {
  const { me, workspace } = useSyncExternalStore(session.subscribe, session.getState, session.getState)
  if (!me || !workspace) return null
  // In the desktop rail both forms stay mounted; the rail's collapsed class cross-fades them.
  return (
    <div className={collapsible ? styles.collapsible : undefined}>
      {collapsible && (
        <span className={styles.initial} title={`${workspace.name} · ${workspace.role}`} aria-hidden="true">
          {workspace.name.slice(0, 1).toUpperCase()}
        </span>
      )}
      <label className={styles.switcher}>
        <span className={styles.caption}>Workspace</span>
        <span className={styles.control}>
          <select
            className={styles.select}
            aria-label="Workspace"
            value={workspace.workspace_id}
            onChange={(event) => session.selectWorkspace(event.target.value)}
          >
            {me.workspaces.map((w) => (
              <option key={w.workspace_id} value={w.workspace_id}>
                {w.name} · {w.kind === 'personal' ? 'personal' : 'team'} · {w.role}
              </option>
            ))}
          </select>
          <ChevronsUpDown size={14} aria-hidden="true" className={styles.chevron} />
        </span>
      </label>
    </div>
  )
}
