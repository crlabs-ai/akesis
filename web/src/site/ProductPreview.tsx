import { useState } from 'react'
import { CodeBlock, Tabs } from '../design'
import styles from './ProductPreview.module.css'

/*
 * A vignette of the incident view, rendered with the real design-system components and fictional
 * sample data. It is labelled as an illustrative demo, visibly and for assistive technology, and
 * shows no metrics.
 */

type Step = 'done' | 'current' | 'pending'

const STAGES: { label: string; step: Step; state: string }[] = [
  { label: 'Evidence', step: 'done', state: 'verified' },
  { label: 'Diagnosis', step: 'done', state: 'complete' },
  { label: 'Proposal', step: 'done', state: 'ready' },
  { label: 'Validation', step: 'done', state: 'passed' },
  { label: 'Approval', step: 'current', state: 'waiting' },
  { label: 'Pull request', step: 'pending', state: 'not started' },
]

const SUMMARY: { term: string; value: string }[] = [
  { term: 'Failing step', value: 'Lint' },
  { term: 'Change', value: '1 file, 1 line removed' },
  { term: 'Sandbox', value: 'Passed, no network' },
  { term: 'Approval', value: 'Requested in Slack' },
]

const LOG = `$ ruff check .
api/handlers.py:1:8: F401 [*] \`os\` imported but unused
Found 1 error.`

const DIFF = `--- a/api/handlers.py
+++ b/api/handlers.py
@@ -1,6 +1,5 @@
-import os
 import json

 from api import app`

/** `bare`: no section header, for use directly under the hero (as the reference shows its product). */
export function ProductPreview({ bare = false }: { bare?: boolean }) {
  const [tab, setTab] = useState('diagnosis')

  return (
    <section
      id="preview"
      className={[styles.section, bare ? styles.bare : ''].join(' ')}
      aria-labelledby="preview-title"
    >
      <div className="ak-container">
        <header className={bare ? 'ak-visually-hidden' : styles.header} data-reveal>
          <p className="ak-eyebrow">Product preview</p>
          <h2 id="preview-title" className="ak-heading">One incident, every step in view.</h2>
        </header>

        <figure
          className={styles.window}
          aria-label="Illustrative demo of the Akesis incident view, with sample data"
          {...(bare ? { 'data-hero-window': '' } : { 'data-reveal': '' })}
        >
          <div className={styles.chrome}>
            <span className={styles.lights} aria-hidden="true"><i /><i /><i /></span>
            <span className={styles.address}>akesis · incidents / inc_8f2c</span>
            <span className={styles.sample}>Illustrative demo · sample data</span>
          </div>

          <div className={styles.body}>
            <div className={styles.incidentHead}>
              <div>
                <p className={styles.meta}>acme/api · main · run 1842</p>
                <h3 className={styles.incidentTitle}>Lint failed: ruff F401, unused import</h3>
              </div>
              <span className={styles.waiting}>Waiting for approval</span>
            </div>

            <ol className={styles.rail} aria-label="Pipeline stages">
              {STAGES.map((stage) => (
                <li key={stage.label} className={styles.railStep} data-step={stage.step}>
                  <span className={styles.node} aria-hidden="true" />
                  <span className={styles.stageName}>{stage.label}</span>
                  <span className={styles.stageState}>{stage.state}</span>
                </li>
              ))}
            </ol>

            <div className={styles.split}>
              <Tabs
                label="Incident details"
                value={tab}
                onChange={setTab}
                items={[
                  {
                    id: 'diagnosis',
                    label: 'Diagnosis',
                    panel: (
                      <div className={styles.panel}>
                        <p>
                          The Lint step failed because ruff reported F401: <code>os</code> is imported in{' '}
                          <code>api/handlers.py</code> but never used. Removing the import is the whole fix.
                        </p>
                        <CodeBlock code={LOG} label="Run log, redacted" />
                      </div>
                    ),
                  },
                  { id: 'diff', label: 'Proposed diff', panel: <CodeBlock code={DIFF} label="api/handlers.py" diff /> },
                  {
                    id: 'validation',
                    label: 'Validation',
                    panel: <CodeBlock code={'$ ruff check .\nAll checks passed!\n\nexit 0 · network none · read-only root'} label="Sandbox" />,
                  },
                ]}
              />

              <aside className={styles.summary} aria-label="Fix summary">
                <p className={styles.summaryTitle}>Summary</p>
                <dl>
                  {SUMMARY.map((row) => (
                    <div key={row.term} className={styles.summaryRow}>
                      <dt>{row.term}</dt>
                      <dd>{row.value}</dd>
                    </div>
                  ))}
                </dl>
                <p className={styles.summaryNote}>Nothing merges until someone on your team approves it.</p>
              </aside>
            </div>
          </div>
        </figure>
      </div>
    </section>
  )
}
