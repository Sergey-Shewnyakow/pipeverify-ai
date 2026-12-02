/* Real Chromium test against running Vite and FastAPI. No API responses are mocked. */
const assert = require('node:assert/strict')
const path = require('node:path')
const fs = require('node:fs')
const { chromium } = require('playwright')

const root = path.resolve(__dirname, '..')
const base = process.env.PIPEVERIFY_E2E_URL || 'http://127.0.0.1:5174'
const chrome = process.env.PIPEVERIFY_CHROME || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'

async function projectFlow(browser, name, sourceFiles, task, fault, expectedCell) {
  const context = await browser.newContext({ acceptDownloads: true })
  const page = await context.newPage()
  const failures = []
  page.on('pageerror', error => failures.push(error.message))
  await page.goto(`${base}/projects`)
  await page.getByRole('button', { name: 'Создать проект' }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Название проекта').fill(name)
  await dialog.getByRole('button', { name: 'Создать проект' }).click()
  await page.waitForURL(/\/projects\/[^/]+\/sources/)
  const projectId = page.url().match(/\/projects\/([^/]+)\/sources/)[1]
  await page.getByLabel('Выбрать CSV').setInputFiles(sourceFiles.map(file =>
    path.join(root, 'examples', name === 'Stock browser E2E' ? 'stock' : '', file)))
  await page.locator('.source-list-item').first().waitFor()
  await page.waitForFunction(() => document.querySelectorAll('.source-list-item').length === 2)
  await page.locator('.source-list-item').first().click()
  await page.getByText('СХЕМА ТАБЛИЦЫ').waitFor()
  await page.goto(`${base}/projects/${projectId}/builder`)
  await page.locator('#task-text').fill(task)
  await page.getByLabel('Учебная ошибка').selectOption(fault)
  await page.getByRole('button', { name: 'Начать проектирование' }).click()
  await page.getByRole('button', { name: /Подтвердить и построить DAG/ }).waitFor({ timeout: 20000 })
  const runId = new URL(page.url()).searchParams.get('run')
  assert.ok(runId && runId.startsWith('run_'))
  await page.getByRole('radio', { name: 'Подтверждаю параметры контракта' }).check()
  await page.getByRole('button', { name: /Подтвердить и построить DAG/ }).click()
  await page.getByRole('button', { name: 'Запустить проверку' }).waitFor({ timeout: 20000 })
  await page.goto(`${base}/projects/${projectId}/results?run=${runId}`)
  await page.getByRole('tab', { name: 'PipelineSpec' }).click()
  assert.match(await page.locator('.artifact-code').textContent(), /"format_version": "1.0"/)
  await page.getByRole('tab', { name: 'SQL' }).click()
  assert.match(await page.locator('.artifact-code').textContent(), /SELECT/)
  await page.goto(`${base}/projects/${projectId}/builder?run=${runId}`)
  await page.getByRole('button', { name: 'Запустить проверку' }).click()
  await page.getByRole('button', { name: 'Автоматически исправить' }).waitFor({ timeout: 20000 })
  page.once('dialog', async prompt => prompt.accept())
  await page.getByRole('button', { name: 'Автоматически исправить' }).click()
  await page.getByText('Проверено', { exact: true }).first().waitFor({ timeout: 30000 })
  await page.goto(`${base}/projects/${projectId}/verification?run=${runId}`)
  await page.getByText('История попыток').waitFor()
  await page.getByRole('button', { name: /ПОПЫТКА 1/ }).click()
  await page.getByText('Нарушение', { exact: true }).first().waitFor()
  await page.reload()
  await page.getByText('История попыток').waitFor()
  await page.goto(`${base}/projects/${projectId}/results?run=${runId}`)
  await page.locator('.data-table').waitFor()
  assert.match(await page.locator('.data-table').textContent(), expectedCell)
  for (const [tab, label] of [
    ['Таблица', 'CSV'], ['SQL', 'SQL'], ['PipelineSpec', 'JSON'], ['Отчёт', 'JSON'],
  ]) {
    await page.getByRole('tab', { name: tab }).click()
    const download = page.waitForEvent('download')
    await page.getByRole('link', { name: label, exact: true }).click()
    const file = await download
    assert.ok(file.suggestedFilename().length)
  }
  assert.deepEqual(failures, [])
  await context.close()
  return { projectId, runId }
}

async function clarificationFlow(browser, projectId) {
  const page = await browser.newPage()
  try {
    await page.goto(`${base}/projects/${projectId}/builder`)
    await page.locator('#task-text').fill('Рассчитайте выручку')
    await page.getByRole('button', { name: 'Начать проектирование' }).click()
    await page.getByText('Нужны уточнения').waitFor({ timeout: 20000 })
    await page.getByText('Какие статусы заказов учитывать?').waitFor()
    const runId = new URL(page.url()).searchParams.get('run')
    await page.locator('#task-text').fill('Рассчитать сумму выручки по каждому клиенту, используя только оплаченные заказы. Стоимость позиции определяется как quantity * unit_price.')
    await page.getByRole('button', { name: 'Продолжить с уточнением' }).click()
    await page.getByRole('button', { name: /Подтвердить и построить DAG/ }).waitFor({ timeout: 20000 })
    assert.equal(new URL(page.url()).searchParams.get('run'), runId)
    return runId
  } finally {
    await page.close()
  }
}

async function main() {
  assert.ok(fs.existsSync(chrome), `Browser missing: ${chrome}`)
  const browser = await chromium.launch({ executablePath: chrome, headless: true })
  try {
    const revenue = await projectFlow(browser, 'Revenue browser E2E',
      ['orders.csv', 'order_items.csv'],
      'Рассчитать сумму выручки по каждому клиенту, используя только оплаченные заказы. Стоимость позиции определяется как quantity * unit_price.',
      'missing_filter', /55000/)
    const stock = await projectFlow(browser, 'Stock browser E2E',
      ['products.csv', 'stock_movements.csv'],
      'Рассчитать остаток для каждого товара, включая товары без движений: сумма поступлений receipt минус сумма отгрузок shipment.',
      'wrong_sign', /Phone.*18/s)
    const clarificationRun = await clarificationFlow(browser, revenue.projectId)
    console.log(JSON.stringify({ browser: 'Chromium', base, revenue, stock,
      clarificationRun, status: 'passed' }))
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
