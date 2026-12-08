import React, { useSyncExternalStore } from 'react'
import { Link } from 'react-router-dom'
import { session } from '../../services/session'
import { appPath } from '../../lib/routes'
import { InstallationsSection } from './InstallationsSection'
import styles from './Workspace.module.css'

/**
 * Shown while the workspace has no linked GitHub App installation. Nothing here claims a
 * connection: the list below is the backend's, and linking is verified server-side.
 */
export const ConnectRepositoriesPanel: React.FC<{ onChange?: () => void }> = ({ onChange }) => {
  const { workspace } = useSyncExternalStore(session.subscribe, session.getState, session.getState)
  const manager = workspace?.role === 'owner' || workspace?.role === 'admin'
  return (
    <section className={styles.section} aria-labelledby="connect-title">
      <h2 id="connect-title" className={styles.sectionTitle}>
        Connect a repository
      </h2>
      <p className={styles.note}>
        No GitHub App installation is linked to this workspace, so there are no incidents to show yet.
      </p>
      <ol className={styles.steps}>
        <li className={styles.step}>
          <span className={styles.stepMark} aria-hidden="true">1</span>
          <div className={styles.stepBody}>
            <strong>Install the Akesis GitHub App</strong>
            <p className={styles.note}>
              On GitHub, install the App on your account or organization and choose its repositories.
            </p>
          </div>
        </li>
        <li className={styles.step}>
          <span className={styles.stepMark} aria-hidden="true">2</span>
          <div className={styles.stepBody}>
            <strong>Link the installation here</strong>
            <p className={styles.note}>
              {manager
                ? 'Use “Find installations” below. Akesis checks with GitHub that the installation is yours before linking it.'
                : 'Ask a workspace owner or admin to link it; your role can view but not link.'}
            </p>
          </div>
        </li>
        <li className={styles.step}>
          <span className={styles.stepMark} aria-hidden="true">3</span>
          <div className={styles.stepBody}>
            <strong>Map Slack approvers</strong>
            <p className={styles.note}>
              Remediation is approved only in Slack. An owner maps approvers on{' '}
              <Link className="ws-inline-link" to={appPath('/members')}>Members</Link>.
            </p>
          </div>
        </li>
      </ol>
      <InstallationsSection onChange={onChange} />
    </section>
  )
}
