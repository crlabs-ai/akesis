import React, { useSyncExternalStore } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { RefreshCw, Search } from 'lucide-react'
import { AccountMenu } from '../Account/AccountMenu'
import { openCommandPalette } from '../../lib/paletteEvents'
import { ALL_ROUTES, appPath } from '../../lib/routes'
import { session } from '../../services/session'

const isMac = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform)

interface HeaderProps {
  onRefresh?: () => void
  isRefreshing?: boolean
}

export const Header: React.FC<HeaderProps> = ({ onRefresh, isRefreshing = false }) => {
  const location = useLocation()
  const { workspace } = useSyncExternalStore(session.subscribe, session.getState, session.getState)
  // Breadcrumbs are computed on the console-relative path; links get the /app prefix back.
  const pathname = location.pathname.replace(/^\/app(?=\/|$)/, '') || '/'

  const getBreadcrumbs = () => {
    if (pathname.startsWith('/incidents/')) {
      return [
        { label: 'Incidents', to: '/incidents' },
        { label: pathname.replace('/incidents/', ''), to: pathname },
      ]
    }
    const route = ALL_ROUTES.find((r) => r.to === appPath(pathname))
    return [{ label: route?.label ?? 'Console', to: route ? pathname : '/' }]
  }

  const breadcrumbs = getBreadcrumbs().map((crumb) => ({ ...crumb, to: appPath(crumb.to) }))

  return (
    <header className="app-header">
      <div className="header-left">
        <nav className="breadcrumbs" aria-label="Breadcrumbs">
          {workspace && (
            <>
              <span className="breadcrumb-workspace">{workspace.name}</span>
              <span className="breadcrumb-sep">/</span>
            </>
          )}
          {breadcrumbs.map((crumb, idx) => (
            <React.Fragment key={crumb.to}>
              {idx > 0 && <span className="breadcrumb-sep">/</span>}
              {idx === breadcrumbs.length - 1 ? (
                <span className="mono" style={{ color: 'var(--text-primary)', fontWeight: 500 }}>
                  {crumb.label}
                </span>
              ) : (
                <Link to={crumb.to} style={{ color: 'var(--text-muted)' }}>
                  {crumb.label}
                </Link>
              )}
            </React.Fragment>
          ))}
        </nav>
      </div>

      <div className="header-right">
        <button
          type="button"
          className="btn btn-sm palette-trigger"
          onClick={openCommandPalette}
          title={`Jump to a page (${isMac ? '⌘' : 'Ctrl'}K)`}
        >
          <Search size={13} aria-hidden="true" />
          <span className="palette-trigger-label">Jump to a page</span>
          <kbd className="palette-kbd" aria-hidden="true">{isMac ? '⌘' : 'Ctrl'} K</kbd>
        </button>
        <AccountMenu />
        {onRefresh && (
          <button
            type="button"
            className="btn btn-sm"
            onClick={onRefresh}
            disabled={isRefreshing}
            title="Refresh current view"
            aria-label="Refresh view"
          >
            <RefreshCw size={13} className={isRefreshing ? 'spinner' : ''} />
            <span>{isRefreshing ? 'Refreshing...' : 'Refresh'}</span>
          </button>
        )}
      </div>
    </header>
  )
}
