import { expect, test } from '@playwright/test'
import { api, expectNoHorizontalScroll, seriousViolations } from './fixtures'

/**
 * Console journeys against the production build. There is no backend here, so each test answers
 * the API with a fixed, test-only response set. These are test fixtures, never product data.
 */
const INCIDENT = {
  incident_id: 'inc_7f3a91c2b4d0',
  repository: 'crlabs/payments-api',
  run_id: 101,
  commit_sha: '9c1e4b7a2f0d',
  workflow_name: 'ci',
  branch: 'main',
  category: 'test_failure',
  error_type: 'AssertionError',
  failure_message: 'expected 200, got 500',
  current_stage: 'awaiting_approval',
  approval_status: 'pending',
  approval_id: 'apr_1',
  target_file: 'tests/test_api.py',
  target_line: 42,
  pr_number: null,
  pr_url: null,
  created_at: '2026-11-27T10:00:00Z',
  updated_at: '2026-11-27T10:05:00Z',
}

const PIPELINE = {
  pipeline_id: 'pipe_7f3a91c2b4d0',
  incident_id: INCIDENT.incident_id,
  repository_owner: 'crlabs',
  repository_name: 'payments-api',
  run_id: 101,
  commit_sha: INCIDENT.commit_sha,
  status: 'awaiting_approval',
  diagnosis_id: 'dia_1',
  proposal_id: 'pro_1',
  approval_id: 'apr_1',
  mutation_id: null,
  pr_number: null,
  pr_url: null,
  failure_reason: null,
  created_at: INCIDENT.created_at,
  updated_at: INCIDENT.updated_at,
}

test.describe('console', () => {
  test.beforeEach(async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' })
  })

  test('a new workspace with no installation is guided to connect a repository', async ({ page }) => {
    await api(page, {})
    await page.goto('/app')
    await expect(page.getByRole('heading', { name: 'Connect a repository' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Find installations' })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'Recent incidents' })).toHaveCount(0)
    await expectNoHorizontalScroll(page)
    expect(await seriousViolations(page)).toEqual([])
  })

  test('a connected workspace shows the engine, incidents and pipelines from the API', async ({ page }) => {
    await api(page, {
      installations: [{ installation_id: 7, account_login: 'crlabs', account_type: 'Organization' }],
      incidents: [INCIDENT],
      pipelines: [PIPELINE],
    })
    await page.goto('/app')
    await expect(page.getByRole('heading', { name: 'Remediation engine' })).toBeVisible()
    await expect(page.getByLabel('Slack approval: 1')).toBeVisible()
    await expect(page.getByRole('link', { name: 'inc_7f3a91c2', exact: true })).toBeVisible()
    await expect(page.getByRole('note')).toContainText('Remediation held (ADR-0010)')
    await expectNoHorizontalScroll(page)
    expect(await seriousViolations(page)).toEqual([])
  })

  test('repositories lists what the linked installation covers', async ({ page }) => {
    await api(page, { installations: [{ installation_id: 7, account_login: 'crlabs', account_type: 'Organization' }] })
    await page.goto('/app/repositories')
    await expect(page.getByRole('heading', { level: 1, name: 'Repositories' })).toBeVisible()
    await expect(page.getByRole('cell', { name: 'crlabs/payments-api' })).toBeVisible()
    await expectNoHorizontalScroll(page)
  })

  test('pipelines show a hold-stopped run as held, with its recorded reason', async ({ page }) => {
    const held = { ...PIPELINE, status: 'failed', failure_reason: 'Remediation disabled pending verified sandbox implementation' }
    await api(page, { installations: [{ installation_id: 7, account_login: 'crlabs', account_type: 'Organization' }], pipelines: [held] })
    await page.goto('/app/pipelines')
    const row = page.getByRole('row', { name: /pipe_7f3a91c2b4d0/ })
    await expect(row.getByText('Held', { exact: true })).toBeVisible()
    await row.getByRole('button', { name: 'pipe_7f3a91c2b4d0' }).click()
    await expect(page.getByRole('region', { name: 'Selected pipeline' })).toContainText('Remediation disabled')
    await expectNoHorizontalScroll(page)
    expect(await seriousViolations(page)).toEqual([])
  })

  test('the sidebar collapses and expands without losing navigation', async ({ page, isMobile }) => {
    test.skip(isMobile, 'the rail is desktop-only; mobile uses the drawer')
    await api(page, { installations: [{ installation_id: 7, account_login: 'crlabs', account_type: 'Organization' }] })
    await page.goto('/app')
    const rail = page.getByRole('complementary', { name: 'Primary Navigation' })
    await page.getByRole('button', { name: 'Collapse sidebar' }).click()
    await expect(rail).toHaveClass(/is-collapsed/)
    await expect.poll(() => rail.evaluate((el) => el.getBoundingClientRect().width)).toBe(56)
    await rail.getByRole('link', { name: 'Pipelines' }).click()
    await expect(page).toHaveURL(/\/app\/pipelines$/)
    await page.getByRole('button', { name: 'Expand sidebar' }).click()
    await expect.poll(() => rail.evaluate((el) => el.getBoundingClientRect().width)).toBe(240)
  })

  test('an unreachable API says so instead of showing an empty console', async ({ page }) => {
    await api(page, { down: true })
    await page.goto('/app')
    await expect(page.getByText('Backend unreachable')).toBeVisible()
  })

  test('navigation is reachable on every viewport', async ({ page, isMobile }) => {
    await api(page, { installations: [{ installation_id: 7, account_login: 'crlabs', account_type: 'Organization' }] })
    await page.goto('/app')
    if (isMobile) await page.getByRole('button', { name: 'Open navigation' }).click()
    await page.getByRole('link', { name: 'Repositories' }).click()
    await expect(page).toHaveURL(/\/app\/repositories$/)
  })
})
