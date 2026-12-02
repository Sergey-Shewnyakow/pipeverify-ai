/* Real browser/API test with an explicitly labelled mock conversation. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')
const directory = process.argv[2]
const fixture = JSON.parse(fs.readFileSync(path.join(directory, 'fixture.json'), 'utf8'))
async function main() {
  const browser = await chromium.launch({ executablePath: 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe', headless: true })
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.goto(`${fixture.base}/projects/${fixture.projectId}/llm?run=${fixture.runId}`)
    await page.getByRole('heading', { name: 'Запросы и ответы LLM', exact: true }).waitFor()
    await page.getByText('Ожидаем ответ', { exact: true }).waitFor()
    await page.getByText(/Посчитай количество оплаченных заказов/).waitFor()
    fs.writeFileSync(path.join(directory, 'ready.json'), '{}')
    await page.getByText('Ответ получен', { exact: true }).waitFor()
    assert.ok((await page.getByRole('region', { name: 'Ответ модели', exact: true }).textContent()).includes('customer_order_count'))
    await page.reload()
    await page.getByText('Ответ получен', { exact: true }).waitFor()
    await page.getByRole('combobox', { name: 'Фильтр по агенту' }).selectOption('verifier')
    await page.getByText('У этого агента нет вызовов', { exact: true }).waitFor()
    await page.getByRole('combobox', { name: 'Фильтр по агенту' }).selectOption('analyst')
    await page.getByText('Ответ получен', { exact: true }).waitFor()
    await page.getByText('Системная инструкция', { exact: true }).click()
    await page.getByRole('region', { name: 'Инструкция модели', exact: true }).waitFor()
    await page.screenshot({ path: path.join(directory, 'llm-calls.png'), fullPage: true })
    assert.deepEqual(errors, [])
    fs.writeFileSync(path.join(directory, 'result.json'), JSON.stringify({ status: 'passed',
      pendingVisible: true, replyPolled: true, reloadPersists: true, agentFilter: true, pageErrors: errors }, null, 2))
  } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
