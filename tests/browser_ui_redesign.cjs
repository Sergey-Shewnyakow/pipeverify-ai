/* Responsive and keyboard acceptance against the production UI.
 * Preload browser_ui_transport.cjs for explicit API fixtures without networking.
 */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')
const root = path.resolve(__dirname, '..')
const output = path.join(root, 'runs/ui_redesign')
const base = process.env.PIPEVERIFY_E2E_URL || 'http://127.0.0.1:5173'

async function checkContrast(page) {
  const samples = await page.evaluate(() => {
    const rgb = value => {
      const match = value.match(/^rgba?\(([^)]+)\)$/)
      return match ? match[1].split(',').map(Number) : null
    }
    const blend = (front, back) => {
      const alpha = front[3] ?? 1
      return front.slice(0, 3).map((value, i) => value * alpha + back[i] * (1 - alpha))
    }
    const luminance = color => color.map(value => {
      const channel = value / 255
      return channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4
    }).reduce((sum, value, i) => sum + value * [.2126, .7152, .0722][i], 0)
    return [...document.querySelectorAll('.nav-link, .page-heading p, .form-label, .field-hint, .status-badge, .button-primary, .context-note')]
      .filter(el => el.getClientRects().length && !el.disabled)
      .map(el => {
        const style = getComputedStyle(el)
        let background = [255, 255, 255]
        const parents = []
        for (let node = el; node; node = node.parentElement) parents.unshift(node)
        for (const node of parents) {
          const color = rgb(getComputedStyle(node).backgroundColor)
          if (color) background = blend(color, background)
        }
        const color = rgb(style.color)
        if (!color) return null
        const a = luminance(blend(color, background)), b = luminance(background)
        const ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05)
        return { text: el.textContent.trim().slice(0, 70), ratio: Math.round(ratio * 100) / 100 }
      }).filter(Boolean)
  })
  assert.ok(samples.length > 10)
  for (const sample of samples) assert.ok(sample.ratio >= 4.5, `Text contrast below 4.5: ${JSON.stringify(sample)}`)
  return Math.min(...samples.map(sample => sample.ratio))
}

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({
    executablePath: process.env.PIPEVERIFY_CHROME || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe', headless: true,
  })
  const results = { transport: 'explicit API fixtures, production build; not backend E2E', widths: [], pageErrors: [], screenshots: [], checks: [] }
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
    const page = await context.newPage()
    page.on('pageerror', error => results.pageErrors.push(error.message))
    await page.goto(`${base}/projects`)
    await page.getByRole('heading', { name: 'Проекты', exact: true }).waitFor()
    // Cover a long user-entered name rather than only short fixture content.
    const create = page.getByRole('button', { name: 'Создать проект', exact: true }).first()
    await create.focus()
    await create.click()
    const dialog = page.getByRole('dialog')
    await dialog.getByLabel('Название проекта').fill('Анализ оплаченных заказов и складских остатков для команды обработки данных')
    await page.keyboard.press('Shift+Tab')
    assert.equal(await dialog.getByRole('button', { name: 'Создать проект', exact: true }).evaluate(el => el === document.activeElement), true)
    await page.keyboard.press('Tab')
    assert.equal(await dialog.getByLabel('Название проекта').evaluate(el => el === document.activeElement), true)
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    assert.equal(await create.evaluate(el => el === document.activeElement), true)
    results.checks.push('Modal traps Tab, closes with Escape and restores focus')
    await create.click()
    await page.getByLabel('Название проекта').fill('Анализ оплаченных заказов и складских остатков для команды обработки данных')
    await page.getByRole('dialog').getByRole('button', { name: 'Создать проект', exact: true }).click()
    await page.waitForURL(/\/projects\/[^/]+\/sources/)
    const projectId = new URL(page.url()).pathname.split('/')[2]
    await page.locator('.source-list-item').first().waitFor()
    assert.equal(await page.locator('.db-integrations').getAttribute('open'), null)
    assert.equal(await page.locator('.airflow-panel').getAttribute('open'), null)
    for (const selector of ['.db-integrations', '.airflow-panel']) {
      await page.locator(`${selector} > summary`).focus()
      await page.keyboard.press('Enter')
      assert.equal(await page.locator(selector).evaluate(el => el.open), true)
      await page.keyboard.press('Enter')
    }
    results.checks.push('Optional integrations open and close with the keyboard')
    const routes = ['/', '/projects', ...['sources', 'builder', 'verification', 'agents', 'llm', 'results'].map(segment => `/projects/${projectId}/${segment}`)]
    for (const width of [320, 390, 768, 1024, 1440, 1920]) {
      await page.setViewportSize({ width, height: 1000 })
      for (const route of routes) {
        await page.goto(`${base}${route}`)
        await page.locator('h1').waitFor()
        await page.waitForLoadState('networkidle')
        const layout = await page.evaluate(() => ({
          viewport: innerWidth, document: document.documentElement.scrollWidth,
          main: document.querySelector('main').getBoundingClientRect().width,
        }))
        assert.ok(layout.document <= layout.viewport + 1, `Horizontal overflow at ${width}px on ${route}: ${JSON.stringify(layout)}`)
        assert.ok(layout.main > 200)
      }
      results.widths.push({ width, routes: routes.length, overflow: false })
    }
    await page.setViewportSize({ width: 1440, height: 1000 })
    await page.goto(`${base}/projects/${projectId}/builder`)
    await page.locator('#task-text').waitFor()
    results.lightContrastMinimum = await checkContrast(page)
    await page.locator('.graph-step-picker > summary').click()
    await page.getByRole('button', { name: /Отбор строк · paid_orders/ }).click()
    await page.locator('.node-detail-head strong').getByText('paid_orders', { exact: true }).waitFor()
    await page.locator('.graph-step-picker > summary').click()
    results.checks.push('Operation list selects a node and shows its existing details')
    await page.screenshot({ path: path.join(output, 'builder-desktop.png'), fullPage: true })
    results.screenshots.push('builder-desktop.png')
    await page.getByRole('button', { name: 'Включить тёмную тему' }).click()
    assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark')
    await page.reload()
    await page.locator('#task-text').waitFor()
    assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark')
    assert.equal(await page.locator('html').evaluate(el => getComputedStyle(el).colorScheme), 'dark')
    results.darkContrastMinimum = await checkContrast(page)
    await page.screenshot({ path: path.join(output, 'builder-dark.png'), fullPage: true })
    results.screenshots.push('builder-dark.png')
    await page.getByRole('button', { name: 'Включить светлую тему' }).click()
    await page.setViewportSize({ width: 390, height: 844 })
    await page.screenshot({ path: path.join(output, 'builder-mobile.png'), fullPage: true })
    results.screenshots.push('builder-mobile.png')
    assert.equal(await page.getByRole('button', { name: 'Начать проектирование' }).boundingBox().then(box => box.height >= 44), true)
    await page.emulateMedia({ reducedMotion: 'reduce' })
    assert.equal(await page.locator('.button-primary').first().evaluate(el => getComputedStyle(el).transitionDuration), '0s')
    results.checks.push('Theme persists across reload; mobile CTA is at least 44px; reduced motion is respected')
    for (const [segment, selector] of [['sources', '.source-detail'], ['verification', '.check-detail-panel'], ['llm', '.llm-toolbar']]) {
      await page.setViewportSize({ width: 1440, height: 1000 })
      await page.goto(`${base}/projects/${projectId}/${segment}`)
      await page.locator(selector).waitFor()
      await page.waitForLoadState('networkidle')
      await page.screenshot({ path: path.join(output, `${segment}-desktop.png`), fullPage: true })
      results.screenshots.push(`${segment}-desktop.png`)
    }
    await page.setViewportSize({ width: 1440, height: 1000 })
    await page.goto(base)
    await page.locator('.hero-card').waitFor()
    await page.screenshot({ path: path.join(output, 'dashboard-desktop.png'), fullPage: true })
    results.screenshots.push('dashboard-desktop.png')
    assert.deepEqual(results.pageErrors, [])
    results.status = 'passed'
    fs.writeFileSync(path.join(output, 'browser-responsive.json'), JSON.stringify(results, null, 2))
    console.log(JSON.stringify(results))
  } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
