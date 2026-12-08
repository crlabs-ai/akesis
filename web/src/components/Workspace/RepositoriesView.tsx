import React from 'react'
import { apiClient } from '../../services/api'
import { ApiErrorPanel } from '../Common/ApiErrorPanel'
import { InstallationsSection } from './InstallationsSection'
import { PerWorkspace } from '../Common/PerWorkspace'
import { useWorkspaceData } from './useAsync'
import styles from './Workspace.module.css'

const loadRepositories = () => apiClient.getRepositories()

/** Repositories this workspace receives incidents from: those of its linked installations. */
const Repositories: React.FC = () => {
  const { data, error, loading, reload } = useWorkspaceData(loadRepositories)
  return (
    <div className={styles.view}>
      <header className={styles.head}>
        <h1 className={styles.title}>Repositories</h1>
        <p className={styles.sub}>
          Akesis investigates failed GitHub Actions runs only in repositories of an installation linked to
          this workspace. Repository lists update when an owner or admin syncs the installation.
        </p>
      </header>

      <InstallationsSection onChange={reload} />

      <section className={styles.section} aria-labelledby="repos-title">
        <div className={styles.sectionHead}>
          <h2 id="repos-title" className={styles.sectionTitle}>
            Connected repositories
          </h2>
          {loading && <span className={styles.note}>Loading…</span>}
        </div>
        {error ? (
          <ApiErrorPanel error={error} onRetry={reload} subject="repositories" />
        ) : !loading && (data ?? []).length === 0 ? (
          <p className={styles.empty}>No repositories. Link an installation, then sync it.</p>
        ) : (
          <table className={styles.table}>
            <thead>
              <tr>
                <th scope="col">Repository</th>
                <th scope="col">Visibility</th>
                <th scope="col" className={styles.hideNarrow}>Installation</th>
              </tr>
            </thead>
            <tbody>
              {(data ?? []).map((repo) => (
                <tr key={repo.github_repository_id}>
                  <td className="mono">{repo.full_name}</td>
                  <td>{repo.private ? 'Private' : 'Public'}</td>
                  <td className={`mono ${styles.hideNarrow}`}>{repo.installation_id}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  )
}

export const RepositoriesView: React.FC = () => (
  <PerWorkspace>
    <Repositories />
  </PerWorkspace>
)
