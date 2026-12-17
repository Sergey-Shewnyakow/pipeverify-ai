/* Visual-test transport for environments that block localhost.
 * Uses the same explicit API fixtures as Vitest; this is NOT backend E2E.
 * Run after building: node -r ./tests/browser_ui_transport.cjs tests/browser_ui_redesign.cjs
 */
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')
const root = path.resolve(__dirname, '..')
// Node 24 supports type stripping; no compiler or added dependency is needed.
const fixtures = require(path.join(root, 'frontend/src/test/fixtures.ts'))

async function intercept(route) {
  const request = route.request()
  const url = new URL(request.url())
  if (url.pathname.startsWith('/api/')) {
    let data
    if (url.pathname === '/api/runs/r1/llm-calls') {
      data = [{
        id: 'visual-analyst-call', agent: 'analyst', provider: 'mock', model: 'ui-test-fixture',
        started_at: fixtures.project.created_at, finished_at: fixtures.project.created_at,
        status: 'completed', system_prompt: 'Выдели требования из задачи пользователя. Верни структурированный ответ.',
        user_payload: { task: fixtures.capabilities.demo_text, sources: ['orders', 'order_items'] },
        response: JSON.stringify({ requirements: [
          { id: 'paid_only', text: 'Учитывать только оплаченные заказы' },
          { id: 'customer_total', text: 'Суммировать выручку по каждому клиенту' },
        ] }, null, 2),
        error_code: null, duration_ms: 1240, input_tokens: 186, output_tokens: 72, legacy: false,
      }]
    } else if (request.method() === 'POST' && url.pathname === '/api/projects') {
      fixtures.project.name = request.postDataJSON().name
      data = fixtures.project
    } else data = fixtures.apiFixture(url.pathname)
    return route.fulfill({ json: data })
  }
  const relative = url.pathname.startsWith('/assets/') || url.pathname === '/favicon.svg' ? url.pathname.slice(1) : 'index.html'
  const file = path.resolve(root, 'frontend/dist', relative)
  if (!file.startsWith(path.resolve(root, 'frontend/dist') + path.sep)) return route.abort()
  const contentType = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : file.endsWith('.svg') ? 'image/svg+xml' : 'text/html'
  return route.fulfill({ status: 200, contentType, body: fs.readFileSync(file) })
}
const launch = chromium.launch.bind(chromium)
chromium.launch = async (...args) => {
  const browser = await launch(...args)
  const newContext = browser.newContext.bind(browser)
  browser.newContext = async (...options) => {
    const context = await newContext(...options)
    await context.route('**/*', intercept)
    return context
  }
  return browser
}
