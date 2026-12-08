import React, { useSyncExternalStore } from 'react'
import { Link } from 'react-router-dom'
import { session } from '../../services/session'
import { appPath } from '../../lib/routes'

/** Header control: who is signed in. The workspace switcher lives in the sidebar. */
export const AccountMenu: React.FC = () => {
  const { me } = useSyncExternalStore(session.subscribe, session.getState, session.getState)
  if (!me) return null
  return (
    <Link className="access-control account-link" to={appPath('/settings')} title="Account and workspace settings">
      {me.avatar_url ? (
        <img className="account-avatar" src={me.avatar_url} alt="" width={22} height={22} />
      ) : null}
      <span className="mono muted">@{me.github_login}</span>
    </Link>
  )
}
