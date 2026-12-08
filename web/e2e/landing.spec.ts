import { expect, test, type Page } from '@playwright/test'
import { api, expectNoHorizontalScroll, seriousViolations } from './fixtures'

/** The API process is up but failing: every API call answers 503. */
async function apiFailing(page: Page) {
  await page.route(/\/(v1|health)\//, (route) => route.fulfill({ status: 503, body: 'unavailable' }))
}

/**
 * How far an element moves while the page scrolls 300px past its pin line, measured through
 * layout, not GSAP internals. From the top of the page (nothing pinned yet), bring the element to
 * 200px below the viewport top, scroll 400px so it crosses any pin line, then 300px more. A pinned
 * element has not moved (0); an element in normal flow has moved the full 300px.
 */
async function movementWhileScrolling(page: Page, selector: string) {
  const top = () => page.evaluate((sel) => document.querySelector(sel)!.getBoundingClientRect().top, selector)
  // Settled = moved less than half a pixel in 100ms. Software rendering in CI is slow, so reveal
  // and scrub animations can take several seconds to come to rest.
  const settled = async () => {
    await expect
      .poll(async () => {
        const first = await top()
        await page.waitForTimeout(100)
        return Math.abs((await top()) - first)
      }, { timeout: 15_000 })
      .toBeLessThanOrEqual(0.5)
    return top()
  }
  await page.evaluate(() => window.scrollTo(0, 0))
  await settled()
  await page.evaluate((sel) => {
    const el = document.querySelector(sel)!
    window.scrollTo(0, el.getBoundingClientRect().top + window.scrollY - 200)
  }, selector)
  await settled()
  await page.evaluate(() => window.scrollBy(0, 400))
  const held = await settled()
  await page.evaluate(() => window.scrollBy(0, 300))
  return { held, moved: held - (await settled()) }
}

async function staysPinned(page: Page, selector: string) {
  const { held, moved } = await movementWhileScrolling(page, selector)
  expect(held, `${selector} should be held on screen`).toBeGreaterThanOrEqual(-1)
  expect(Math.abs(moved), `${selector} should stay pinned while the page scrolls`).toBeLessThanOrEqual(1)
}

async function scrollsFreely(page: Page, selector: string) {
  const { moved } = await movementWhileScrolling(page, selector)
  expect(Math.abs(moved - 300), `${selector} should scroll with the page, not pin (moved ${moved}px)`).toBeLessThanOrEqual(1)
}

test.describe('landing page', () => {
  test('presents the product and every section', async ({ page }) => {
    await page.goto('/')
    await expect(page).toHaveTitle(/Broken builds, fixed with proof/)
    await expect(page.getByRole('heading', { level: 1 })).toHaveText('Broken builds, fixed with proof.')
    for (const name of [/A red build/, /From failed run/, /Built for the work/, /Trust is designed in/, /One incident/, /Fits the tools/, /Keep shipping/]) {
      await expect(page.getByRole('region', { name })).toBeAttached()
    }
    await expect(page.getByText('Illustrative demo · sample data')).toBeAttached()
  })

  test('has no horizontal scroll and no serious accessibility violations', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.goto('/')
    await expectNoHorizontalScroll(page)
    expect(await seriousViolations(page)).toEqual([])
  })

  test('the skip link is the first stop and moves focus to the content', async ({ page, isMobile }) => {
    test.skip(isMobile, 'keyboard navigation is checked on desktop')
    await page.goto('/')
    await expect(page.getByRole('heading', { level: 1 })).toBeVisible()
    await page.keyboard.press('Tab')
    const skip = page.getByRole('link', { name: 'Skip to content' })
    await expect(skip).toBeFocused()
    await expect(skip).toBeInViewport()
    await page.keyboard.press('Enter')
    await expect(page).toHaveURL(/#main$/)
  })

  test('the console call to action opens the console for a signed-in user', async ({ page, isMobile }) => {
    await api(page, {})
    await page.goto('/')
    if (isMobile) await page.getByRole('button', { name: 'Open menu' }).click()
    await page.getByRole('link', { name: /Open (the )?console/ }).first().click()
    await expect(page).toHaveURL(/\/app$/)
    // The console shell, scoped to the session's first workspace, with the hold disclosed.
    await expect(page.getByRole('heading', { level: 1, name: 'Platform' })).toBeVisible()
    await expect(page.getByRole('note').filter({ hasText: 'Remediation held' })).toBeVisible()
  })

  test('the console call to action sends a signed-out visitor to sign in with a return path', async ({ page, isMobile }) => {
    await api(page, { signedOut: true })
    await page.goto('/')
    if (isMobile) await page.getByRole('button', { name: 'Open menu' }).click()
    await page.getByRole('link', { name: /Open (the )?console/ }).first().click()
    await expect(page).toHaveURL(/\/login\?return_to=%2Fapp$/)
    await expect(page.getByRole('heading', { level: 1, name: 'Sign in to Akesis' })).toBeVisible()
    await expect(page.getByRole('heading', { level: 1, name: 'Platform' })).toHaveCount(0)
  })

  test('product preview tabs fit the screen and work by touch and keyboard', async ({ page, isMobile }) => {
    await page.goto('/')
    const tablist = page.getByRole('tablist', { name: 'Incident details' })
    const tabs = tablist.getByRole('tab')
    await tablist.scrollIntoViewIfNeeded()
    await expect(tabs).toHaveCount(3)
    // Every tab is fully on screen, its label is not clipped, and on touch screens it is a 44px target.
    for (const tab of await tabs.all()) await expect(tab).toBeInViewport({ ratio: 1 })
    for (const tab of await tabs.all()) expect(await tab.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true)
    // The CSS height is exactly 44px; layout can report it as 43.99997, so allow that rounding only.
    if (isMobile) for (const tab of await tabs.all()) {
      await expect(tab).toHaveCSS('height', '44px')
      expect((await tab.boundingBox())!.height).toBeGreaterThanOrEqual(43.99)
    }
    await expectNoHorizontalScroll(page)

    // Touch or click selects; the active tab is marked and shows its panel.
    const diff = tablist.getByRole('tab', { name: 'Proposed diff' })
    if (isMobile) await diff.tap()
    else await diff.click()
    await expect(diff).toHaveAttribute('aria-selected', 'true')
    await expect(page.getByRole('tabpanel', { name: 'Proposed diff' })).toBeVisible()

    // Arrow keys move selection and focus; the selected tab is the only one in the tab order.
    await diff.focus()
    await page.keyboard.press('ArrowRight')
    const validation = tablist.getByRole('tab', { name: 'Validation' })
    await expect(validation).toBeFocused()
    await expect(validation).toHaveAttribute('aria-selected', 'true')
    await expect(validation).toHaveAttribute('tabindex', '0')
    await expect(diff).toHaveAttribute('tabindex', '-1')
    await page.keyboard.press('Home')
    await expect(tablist.getByRole('tab', { name: 'Diagnosis' })).toBeFocused()
  })

  test('the evidence illustration shows its failing-step tag in full', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.goto('/')
    const tag = page.getByText('failing step', { exact: true })
    await tag.scrollIntoViewIfNeeded()
    await expect(tag).toBeVisible()
    const layout = await tag.evaluate((el) => {
      const box = (node: Element) => node.getBoundingClientRect()
      const row = el.parentElement!
      const line = row.firstElementChild!
      const screen = row.parentElement!
      return { tag: box(el).toJSON(), line: box(line).toJSON(), screen: box(screen).toJSON() }
    })
    // Inside the illustration's screen on every side, so nothing is clipped.
    expect(layout.tag.left).toBeGreaterThanOrEqual(layout.screen.left)
    expect(layout.tag.right).toBeLessThanOrEqual(layout.screen.right)
    // Never on top of the log line: beside it, or on its own line below.
    const apart = layout.tag.left >= layout.line.right || layout.tag.top >= layout.line.bottom
    expect(apart, 'the tag must not overlap the log line').toBe(true)
  })

  test('mobile menu opens, navigates and closes', async ({ page, isMobile }) => {
    test.skip(!isMobile, 'mobile only')
    await page.goto('/')
    await expect(page.getByRole('navigation', { name: 'Primary', exact: true })).toBeHidden()
    await page.getByRole('button', { name: 'Open menu' }).click()
    const menu = page.getByRole('navigation', { name: 'Primary mobile' })
    await expect(menu).toBeVisible()
    await menu.getByRole('link', { name: 'Security' }).click()
    await expect(menu).toBeHidden()
    await expect(page.getByRole('region', { name: 'Trust is designed in, not bolted on.' })).toBeInViewport()
  })
})

test.describe('motion policy', () => {
  test('rich motion: Workflow and Capabilities pin, and scrolling advances each', async ({ page, isMobile }) => {
    test.skip(isMobile, 'pinning is desktop-only by design')
    // Pinning is driven by rich motion alone, not by the 3D backdrop. Without a GPU, CI would render
    // that decorative scene in software and starve the page, so this test takes the real no-WebGL
    // path (the scene is not mounted), as a device without WebGL 2 does. Pins and Lenis still run.
    await page.addInitScript(() => {
      const getContext = HTMLCanvasElement.prototype.getContext
      HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, type: string, ...rest: unknown[]) {
        return type === 'webgl2' ? null : (getContext as (...args: unknown[]) => unknown).call(this, type, ...rest)
      } as typeof getContext
    })
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await page.goto('/')
    const workflow = page.locator('#workflow')
    const active = () => workflow.locator('li[data-active] h3').first().textContent()
    await expect(workflow).toBeVisible()
    await expect(page.locator('#capabilities')).toBeAttached()

    // Both sections pin. Checked first, with native scrolling only: wheel input hands Lenis a scroll
    // target of its own, which it would keep easing toward afterwards.
    await staysPinned(page, '#workflow ol')
    await staysPinned(page, '#capabilities')

    // While Capabilities holds, its cards slide sideways.
    const firstCard = page.locator('#capabilities li').first()
    const before = (await firstCard.boundingBox())!.x
    await page.evaluate(() => window.scrollBy(0, 300))
    await expect.poll(async () => (await firstCard.boundingBox())!.x).toBeLessThan(before - 50)
    await expect(page.locator('#capabilities')).toBeInViewport()

    // Just above the Workflow pin: the first stage is active.
    await page.evaluate(() => window.scrollTo(0, document.getElementById('workflow')!.getBoundingClientRect().top + window.scrollY - 200))
    await expect.poll(active).toBe('Failure detected')

    // Scrolling through the pinned range advances the story, and it reaches the last stage.
    const seen = new Set<string>()
    for (let step = 0; step < 14; step += 1) {
      await page.mouse.wheel(0, 400)
      await page.waitForTimeout(120)
      seen.add((await active()) ?? '')
    }
    expect(seen.size).toBeGreaterThan(3)
    expect(seen.has('Pull request')).toBe(true)
  })

  test('reduced motion: nothing pins and every stage is fully visible', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.goto('/')
    await expect(page.locator('#workflow')).toBeVisible()
    await expect(page.locator('#capabilities')).toBeAttached()
    await scrollsFreely(page, '#workflow ol')
    await scrollsFreely(page, '#capabilities')
    await expect(page.locator('html.lenis')).toHaveCount(0)
    const stages = page.locator('#workflow ol > li')
    await expect(stages).toHaveCount(7)
    for (const stage of await stages.all()) {
      await stage.scrollIntoViewIfNeeded()
      await expect(stage.locator('p').first()).toBeVisible()
    }
  })

  test('touch screens never get smooth-scroll or pinning', async ({ page, isMobile }) => {
    test.skip(!isMobile, 'mobile only')
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await page.goto('/')
    await expect(page.locator('#workflow')).toBeVisible()
    await expect(page.locator('#capabilities')).toBeAttached()
    await scrollsFreely(page, '#workflow ol')
    await scrollsFreely(page, '#capabilities')
    await expect(page.locator('html.lenis')).toHaveCount(0)
  })
})

test.describe('console under /app', () => {
  test('old console URLs redirect into /app', async ({ page }) => {
    await apiFailing(page)
    await page.goto('/incidents/inc_123?tab=diff')
    await expect(page).toHaveURL(/\/app\/incidents\/inc_123\?tab=diff$/)
    await page.goto('/health')
    await expect(page).toHaveURL(/\/app\/health$/)
  })

  test('says the backend is unreachable when the session cannot be checked, and stays accessible', async ({ page }) => {
    await apiFailing(page)
    await page.goto('/app')
    const alert = page.getByRole('alert').filter({ hasText: 'Backend unreachable' })
    await expect(alert).toBeVisible()
    await expect(alert).toContainText('Refresh to try again.')
    // No session means no console: no navigation, no workspace data, no sign-in redirect.
    await expect(page.getByRole('navigation')).toHaveCount(0)
    await expect(page).toHaveURL(/\/app$/)
    expect(await seriousViolations(page)).toEqual([])
  })

  test('refreshing after the backend recovers opens the console', async ({ page }) => {
    await apiFailing(page)
    await page.goto('/app')
    await expect(page.getByText('Backend unreachable')).toBeVisible()
    await page.unrouteAll({ behavior: 'wait' })
    await api(page, {})
    await page.reload()
    await expect(page.getByText('Backend unreachable')).toHaveCount(0)
    await expect(page.getByRole('heading', { level: 1, name: 'Platform' })).toBeVisible()
  })
})

/**
 * Capture only a fully rendered page: the lazy landing chunk mounted, Geist loaded, every image
 * decoded, scrolled to the top, with a fixed clock (the footer prints the year). Reduced motion
 * keeps it deterministic: no WebGL scene, no reveals, no smooth scroll.
 */
async function rendered(page: Page) {
  await page.clock.setFixedTime(new Date('2026-11-28T12:00:00Z'))
  await page.goto('/')
  await expect(page.getByRole('heading', { level: 1, name: /Broken builds,\s+fixed with proof\./ })).toBeVisible()
  const preview = page.getByRole('figure', { name: /Illustrative demo of the Akesis incident view/ })
  await expect(preview).toBeVisible()
  await expect(preview.getByRole('heading', { name: 'Lint failed: ruff F401, unused import' })).toBeVisible()
  await page.evaluate(() => document.fonts.ready)
  expect(await page.evaluate(() => document.fonts.check('16px Geist') && document.fonts.check('16px "Geist Mono"'))).toBe(true)
  await page.waitForLoadState('networkidle')
  await page.evaluate(() => Promise.all([...document.images].map((image) => image.decode().catch(() => undefined))))
  await page.evaluate(() => window.scrollTo(0, 0))
  return preview
}

test.describe('visual regression', () => {
  test.beforeEach(async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' })
  })

  test('hero', async ({ page, isMobile }) => {
    const preview = await rendered(page)
    // On desktop the product window rises into the first screen, as designed.
    if (!isMobile) await expect(preview).toBeInViewport()
    await expect(page).toHaveScreenshot('hero.png')
  })

  test('full landing page', async ({ page }) => {
    await rendered(page)
    await expect(page.getByRole('contentinfo')).toContainText('© 2026 CRLabs AI')
    await expect(page).toHaveScreenshot('landing-full.png', { fullPage: true })
  })
})
