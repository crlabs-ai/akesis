import AxeBuilder from '@axe-core/playwright'
import { expect, type Page } from '@playwright/test'

/**
 * Shared browser-test fixtures. There is no backend in these tests, so each one answers the API
 * with a fixed, test-only response set. These are test fixtures, never product data.
 */
export const ME = {
  user_id: 'usr_1',
  github_login: 'octo',
  display_name: 'Octo',
  avatar_url: null,
  session_expires_at: '2099-01-01T00:00:00Z',
  workspaces: [
    { workspace_id: 'ws_1', kind: 'team', name: 'Platform', slug: 'platform', role: 'owner' },
    { workspace_id: 'ws_2', kind: 'personal', name: 'Personal', slug: 'personal', role: 'owner' },
  ],
}

export interface Api {
  installations?: unknown[]
  incidents?: unknown[]
  pipelines?: unknown[]
  /** The API process is unreachable: every request is refused. */
  down?: boolean
  /** No session: /v1/me answers 401, as the real API does for a visitor who has not signed in. */
  signedOut?: boolean
}

export async function api(page: Page, { installations = [], incidents = [], pipelines = [], down = false, signedOut = false }: Api) {
  await page.route(/\/(v1|health)\//, async (route) => {
    if (down) return route.abort('connectionrefused')
    const path = new URL(route.request().url()).pathname
    const json = (body: unknown, status = 200) => route.fulfill({ status, json: body })
    if (path === '/health/liveness') return json({ status: 'ok' })
    if (path === '/health/readiness') return json({ status: 'ready', environment: 'test' })
    if (path === '/v1/me') return signedOut ? json({ detail: 'not_signed_in' }, 401) : json(ME)
    if (path === '/v1/me/invitations') return json([])
    const scoped = path.match(/^\/v1\/workspaces\/(ws_1|ws_2)\/(.+)$/)
    if (!scoped) return json({ detail: 'Not Found' }, 404)
    switch (scoped[2]) {
      case 'installations':
        return json(installations)
      case 'repositories':
        return json(installations.length ? [{ github_repository_id: 1, full_name: 'crlabs/payments-api', private: true, installation_id: 7 }] : [])
      case 'incidents':
        return json(incidents)
      case 'pipelines':
        return json(pipelines)
      case 'deliveries':
        return json({ items: [], next_cursor: null })
      default:
        return json({ detail: 'Not Found' }, 404)
    }
  })
}

export async function seriousViolations(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze()
  return results.violations
    .filter((violation) => violation.impact === 'serious' || violation.impact === 'critical')
    .map((violation) => `${violation.id}: ${violation.nodes.map((node) => node.target.join(' ')).join(', ')}`)
}

export async function expectNoHorizontalScroll(page: Page) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
  expect(overflow, 'page must not scroll sideways').toBeLessThanOrEqual(0)
}
