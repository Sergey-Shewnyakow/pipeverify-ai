/* Real local UI/API acceptance. Creates and deletes only its own synthetic project. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')
const root = path.resolve(__dirname, '..')
const base = process.env.PIPEVERIFY_E2E_URL || 'http://127.0.0.1:5173'
const output = path.join(root, 'runs/deletion_acceptance/browser')

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({ headless: true,
    executablePath: process.env.PIPEVERIFY_CHROME || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe' })
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
  const page = await context.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const original = fs.readFileSync(path.join(root, 'examples/orders.csv'))
  let projectId
  try {
    const before = (await (await context.request.get(`${base}/api/projects`)).json()).map(p => p.id).sort()
    await page.goto(`${base}/projects`)
    await page.getByRole('button', { name: 'Создать проект', exact: true }).first().click()
    const create = page.getByRole('dialog')
    const name = `Проверка удаления ${Date.now()}`
    await create.getByLabel('Название проекта').fill(name)
    await create.getByRole('button', { name: 'Создать проект', exact: true }).click()
    await page.waitForURL(/\/projects\/[^/]+\/sources/)
    projectId = page.url().match(/\/projects\/([^/]+)\/sources/)[1]
    assert.ok(!before.includes(projectId))
    await page.getByRole('button', { name: /Добавить демонстрационные данные/ }).click()
    await page.getByRole('button', { name: 'Удалить источник orders.csv', exact: true }).waitFor()
    await page.goto(`${base}/projects/${projectId}/builder`)
    await page.getByRole('button', { name: 'Начать проектирование', exact: true }).click()
    await page.getByRole('radio', { name: 'Подтверждаю параметры контракта', exact: true }).waitFor({ timeout: 30000 })
    const runId = new URL(page.url()).searchParams.get('run')
    await page.getByRole('radio', { name: 'Подтверждаю параметры контракта', exact: true }).check()
    await page.getByRole('button', { name: /Подтвердить и построить DAG/ }).click()
    await page.getByRole('button', { name: 'Запустить проверку', exact: true }).waitFor({ timeout: 30000 })
    await page.getByRole('button', { name: 'Запустить проверку', exact: true }).click()
    await page.waitForFunction(async id => (await (await fetch(`/api/runs/${id}`)).json()).status === 'completed', runId, { timeout: 30000 })
    await page.goto(`${base}/projects/${projectId}/sources`)
    await page.getByRole('button', { name: 'Удалить источник orders.csv', exact: true }).click()
    let dialog = page.getByRole('dialog', { name: 'Удалить источник?' })
    await dialog.getByText(/Связанных запусков: 1/).waitFor()
    await page.screenshot({ path: path.join(output, 'source-confirmation.png'), fullPage: true })
    await dialog.getByRole('button', { name: 'Отмена', exact: true }).click()
    assert.equal((await context.request.get(`${base}/api/runs/${runId}`)).status(), 200)
    await page.getByRole('button', { name: 'Удалить источник orders.csv', exact: true }).click()
    dialog = page.getByRole('dialog', { name: 'Удалить источник?' })
    await dialog.getByRole('button', { name: 'Удалить', exact: true }).click()
    await page.getByRole('button', { name: 'Удалить источник orders.csv', exact: true }).waitFor({ state: 'detached' })
    assert.equal((await context.request.get(`${base}/api/runs/${runId}`)).status(), 404)
    assert.equal(await page.getByRole('button', { name: 'Удалить источник order_items.csv', exact: true }).count(), 1)
    await page.getByLabel('Выбрать CSV').setInputFiles(path.join(root, 'examples/orders.csv'))
    await page.getByRole('button', { name: 'Удалить источник orders.csv', exact: true }).waitFor()
    await page.goto(`${base}/projects`)
    await page.setViewportSize({ width: 390, height: 844 })
    await page.getByRole('button', { name: `Удалить проект ${name}`, exact: true }).click()
    dialog = page.getByRole('dialog', { name: 'Удалить проект?' })
    await dialog.getByText(/Файлов: 2. Связанных запусков: 0/).waitFor()
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    await page.screenshot({ path: path.join(output, 'project-confirmation-mobile.png'), fullPage: true })
    await dialog.getByRole('button', { name: 'Удалить', exact: true }).click()
    await page.getByText('Проект удалён.', { exact: true }).waitFor()
    assert.equal((await context.request.get(`${base}/api/projects/${projectId}`)).status(), 404)
    const after = (await (await context.request.get(`${base}/api/projects`)).json()).map(p => p.id).sort()
    assert.deepEqual(after, before)
    assert.deepEqual(fs.readFileSync(path.join(root, 'examples/orders.csv')), original)
    assert.deepEqual(errors, [])
    fs.writeFileSync(path.join(output, 'result.json'), JSON.stringify({ status: 'passed', projectId,
      sourceDeleted: true, dependentRunDeleted: true, reuploadPassed: true,
      projectDeleted: true, existingProjectsPreserved: true, pageErrors: errors }, null, 2))
    console.log('passed: source deletion, dependent run, reupload, project deletion, mobile modal; existing projects preserved')
  } catch (error) {
    await page.screenshot({ path: path.join(output, 'failure.png'), fullPage: true }).catch(() => {})
    console.error(`Synthetic project only: ${projectId || 'not created'}`)
    throw error
  } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
