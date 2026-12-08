import React, { useSyncExternalStore } from 'react'
import { session } from '../../services/session'

/**
 * Remounts its children whenever the selected workspace changes, so rows, filters, cursors,
 * messages and late responses of one workspace never reach another. Display state only: the
 * backend checks membership on every request.
 */
export const PerWorkspace: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const workspaceId = useSyncExternalStore(session.subscribe, session.workspaceId, session.workspaceId)
  return <React.Fragment key={workspaceId ?? 'none'}>{children}</React.Fragment>
}
