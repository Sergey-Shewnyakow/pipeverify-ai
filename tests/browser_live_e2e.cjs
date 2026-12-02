/* Explicit live-model acceptance. Run against local FastAPI, Vite and Ollama. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const root = path.resolve(__dirname, '..')
const command = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'))
const output = process.argv[3]
const base = process.env.PIPEVERIFY_E2E_URL || 'http://127.0.0.1:5173'

async function settled(page, runId) {
  const deadline = Date.now() + 1_300_000
  let latest
  while (Date.now() < deadline) {
    const response = await page.request.get(`${base}/api/runs/${runId}`)
    assert.equal(response.status(), 200)
    latest = await response.json()
    if (!['queued', 'running'].includes(latest.status)) return latest
    await page.waitForTimeout(2000)
  }
  throw new Error(`Run did not settle: ${JSON.stringify(latest)}`)
}

async function main() {
  if (['controlled_repair', 'controlled_repair_resume'].includes(command.action)) {
    const { execFileSync } = require('node:child_process')
    const summary = execFileSync(path.join(root, '.venv', 'Scripts', 'python.exe'),
      [path.join(root, 'tests', 'live_repair_e2e.py'), process.argv[2], output],
      { cwd: root, env: process.env, encoding: 'utf8', timeout: 1_300_000 })
    console.log(summary)
    return
  }
  const browser = await chromium.launch({
    executablePath: process.env.PIPEVERIFY_CHROME || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    headless: true,
  })
  const context = await browser.newContext({ acceptDownloads: true })
  const page = await context.newPage()
  page.setDefaultTimeout(30_000)
  const pageErrors = []
  page.on('pageerror', error => pageErrors.push(error.message))
  let projectId = command.projectId
  let runId = command.runId
  let rejectedConfirmation = null
  try {
    if (command.action === 'probe_ui') {
      const responses = []
      page.on('response', response => {
        if (response.status() >= 500) responses.push({ url: response.url(), status: response.status() })
      })
      for (const endpoint of ['/api/health', '/api/capabilities', '/api/dashboard',
        `/api/projects/${projectId}/sources`, `/api/runs/${runId}/detail`]) {
        const response = await page.request.get(`${base}${endpoint}`)
        assert.equal(response.status(), 200, endpoint)
        await response.json()
      }
      const report = await (await page.request.get(`${base}/api/runs/${runId}/report.json`)).json()
      assert.equal(report.status, 'passed')
      assert.deepEqual(report.result, [{ customer_id: 1, revenue: '55000.00' }])
      const specResponse = await page.request.get(`${base}/api/runs/${runId}/spec.json`)
      assert.equal(specResponse.status(), 200)
      assert.equal((await specResponse.json()).format_version, '1.0')
      const sqlResponse = await page.request.get(`${base}/api/runs/${runId}/pipeline.sql`)
      assert.equal(sqlResponse.status(), 200)
      assert.match(await sqlResponse.text(), /SELECT/)
      const csvResponse = await page.request.get(`${base}/api/runs/${runId}/result.csv`)
      assert.equal(csvResponse.status(), 200)
      assert.match(await csvResponse.text(), /55000/)
      const visited = []
      for (const [route, heading] of [['/', 'Обзор платформы'], ['/projects', 'Проекты'],
        [`/projects/${projectId}/sources?run=${runId}`, 'Источники данных']]) {
        await page.goto(`${base}${route}`)
        await page.getByRole('heading', { name: heading, exact: true }).waitFor()
        visited.push(route)
      }
      await page.locator('.source-list-item').first().waitFor()
      assert.equal(await page.locator('.source-list-item').count(), 2)
      await page.getByText('СХЕМА ТАБЛИЦЫ').waitFor()
      const uploadResponse = page.waitForResponse(response => response.request().method() === 'PUT'
        && response.url().includes('/sources/healthcheck_invalid.csv'))
      await page.getByLabel('Выбрать CSV').setInputFiles({ name: 'healthcheck_invalid.csv',
        mimeType: 'text/csv', buffer: Buffer.from('id,value\n1,2,3\n') })
      assert.ok([400, 422].includes((await uploadResponse).status()))
      await page.getByRole('alert').waitFor()
      assert.equal(await page.locator('.source-list-item').count(), 2)
      for (const [label, heading] of [['Конструктор', 'Конструктор конвейера'],
        ['Центр проверок', 'Центр проверок'], ['Активность агентов', 'Активность агентов'],
        ['Результаты', 'Результаты']]) {
        await page.getByRole('navigation', { name: 'Навигация проекта' }).getByRole('link', { name: label, exact: true }).click()
        await page.getByRole('heading', { name: heading, exact: true }).waitFor()
        assert.equal(new URL(page.url()).searchParams.get('run'), runId)
        visited.push(new URL(page.url()).pathname)
      }
      await page.locator('.data-table').waitFor()
      assert.match(await page.locator('.data-table').textContent(), /55000/)
      await page.getByRole('button', { name: 'Включить тёмную тему', exact: true }).click()
      await page.reload()
      await page.getByRole('button', { name: 'Включить светлую тему', exact: true }).waitFor()
      assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark')
      await page.getByRole('button', { name: 'Включить светлую тему', exact: true }).click()
      if (command.screenshot) await page.screenshot({ path: command.screenshot, fullPage: true })
      assert.deepEqual(pageErrors, [])
      assert.deepEqual(responses, [])
      fs.writeFileSync(output, JSON.stringify({ status: 'passed', projectId, runId, visited,
        invalidCsvRejected: true, sourceCount: 2, themePersists: true,
        pageErrors, serverErrors: responses, reportStatus: report.status, result: report.result }, null, 2))
      console.log(JSON.stringify({ status: 'passed', visited: visited.length }))
      return
    }
    if (command.action === 'begin') {
      await page.goto(`${base}/projects`)
      await page.getByRole('button', { name: 'Создать проект' }).click()
      const dialog = page.getByRole('dialog')
      await dialog.getByLabel('Название проекта').fill(command.name)
      await dialog.getByRole('button', { name: 'Создать проект' }).click()
      await page.waitForURL(/\/projects\/[^/]+\/sources/)
      projectId = page.url().match(/\/projects\/([^/]+)\/sources/)[1]
      const files = command.scenario === 'stock'
        ? ['stock/products.csv', 'stock/stock_movements.csv'] : ['orders.csv', 'order_items.csv']
      const sourceRoot = command.dataDir ? path.resolve(root, command.dataDir) : path.join(root, 'examples')
      await page.getByLabel('Выбрать CSV').setInputFiles(files.map(file => path.join(sourceRoot, file)))
      await page.waitForFunction(() => document.querySelectorAll('.source-list-item').length === 2)
      await page.goto(`${base}/projects/${projectId}/builder`)
      await page.getByLabel('Режим проектирования').selectOption(command.mode || 'real')
      await page.locator('#task-text').fill(command.task)
      await page.getByRole('button', { name: 'Начать проектирование' }).click()
      await page.waitForURL(/\?run=/)
      runId = new URL(page.url()).searchParams.get('run')
    } else {
      await page.goto(`${base}/projects/${projectId}/builder?run=${runId}`)
      if (command.action === 'confirm') {
        await page.getByRole('radio', { name: command.accept === false
          ? 'Продолжить без подтверждённого контракта' : 'Подтверждаю параметры контракта', exact: true }).check()
        await page.getByRole('button', { name: /Подтвердить и построить DAG/ }).click()
      } else if (command.action === 'verify') {
        await page.getByRole('button', { name: 'Запустить проверку', exact: true }).click()
      } else if (command.action === 'repair') {
        page.once('dialog', dialog => dialog.accept())
        await page.getByRole('button', { name: 'Автоматически исправить', exact: true }).click()
      } else if (command.action === 'clarify') {
        const current = await (await page.request.get(`${base}/api/runs/${runId}`)).json()
        for (const [id, answer] of Object.entries(command.answers || {})) {
          const question = current.pause.questions.find(item => item.id === id)
          assert.ok(question, `Unknown question ${id}`)
          await page.getByLabel(question.question, { exact: true }).fill(answer)
        }
        if (command.revisedTask) {
          await page.locator('#task-text').fill(command.revisedTask)
        }
        await page.getByRole('button', { name: 'Продолжить с уточнением', exact: true }).click()
      } else if (command.action === 'assert_clarification') {
        const current = await (await page.request.get(`${base}/api/runs/${runId}`)).json()
        assert.equal(current.status, 'needs_clarification')
        assert.equal(current.pause.role, 'analyst')
        assert.ok(current.requirements.clarifications.length)
        await page.getByRole('heading', { name: 'Нужны уточнения', exact: true }).waitFor()
        assert.equal(await page.getByRole('button', { name: /Подтвердить и построить DAG/ }).count(), 0)
        const response = await page.request.post(`${base}/api/runs/${runId}/confirm`, {
          headers: { 'X-Run-Version': String(current.run_version) },
          data: { revision: current.contract_review.revision, accept: true },
        })
        rejectedConfirmation = response.status()
        assert.equal(rejectedConfirmation, 409)
        const detail = await (await page.request.get(`${base}/api/runs/${runId}/detail`)).json()
        assert.equal(detail.versions.length, 0)
        assert.ok(detail.provider_stats.calls.every(call => call.agent === 'analyst'))
      } else if (command.action === 'assert_unsupported') {
        const current = await (await page.request.get(`${base}/api/runs/${runId}`)).json()
        assert.ok(current.contract_review.gaps.some(gap => gap.includes('100000')))
        await page.getByRole('button', { name: /Подтвердить и построить DAG/ }).waitFor()
        assert.equal(await page.getByRole('radio', { name: 'Подтверждаю параметры контракта', exact: true }).count(), 0)
        const response = await page.request.post(`${base}/api/runs/${runId}/confirm`, {
          headers: { 'X-Run-Version': String(current.run_version) },
          data: { revision: current.contract_review.revision, accept: true },
        })
        rejectedConfirmation = response.status()
        assert.equal(rejectedConfirmation, 409)
        const unchanged = await (await page.request.get(`${base}/api/runs/${runId}`)).json()
        assert.equal(unchanged.run_version, current.run_version)
      }
    }
    // Let the accepted command invalidate the page query before observing its terminal state.
    await page.waitForTimeout(1200)
    const run = await settled(page, runId)
    const detailResponse = await page.request.get(`${base}/api/runs/${runId}/detail`)
    const detail = detailResponse.ok() ? await detailResponse.json() : null
    const activity = await (await page.request.get(`${base}/api/runs/${runId}/activity`)).json()
    await page.reload()
    await page.getByRole('heading', { name: 'Конструктор конвейера' }).waitFor()
    if (command.screenshot) await page.screenshot({ path: command.screenshot, fullPage: true })
    if (run.status === 'completed') {
      await page.goto(`${base}/projects/${projectId}/results?run=${runId}`)
      await page.locator('.result-table-caption').waitFor()
      const rows = detail.attempts.at(-1).report.result
      await page.locator(rows.length ? '.data-table' : '.table-empty').waitFor()
      for (const [tab, label] of [['Таблица', 'CSV'], ['SQL', 'SQL'], ['PipelineSpec', 'JSON'], ['Отчёт', 'JSON']]) {
        await page.getByRole('tab', { name: tab, exact: true }).click()
        const download = page.waitForEvent('download')
        await page.getByRole('link', { name: label, exact: true }).click()
        assert.ok((await download).suggestedFilename())
      }
    }
    assert.deepEqual(pageErrors, [])
    const result = { command, projectId, runId, run, detail, activity, pageErrors, rejectedConfirmation, url: page.url() }
    fs.writeFileSync(output, JSON.stringify(result, null, 2))
    console.log(JSON.stringify({ projectId, runId, status: run.status, phase: run.phase,
      errors: run.errors, questions: run.pause, review: run.contract_review,
      stats: detail?.provider_stats, reports: detail?.attempts.map(item => item.report?.status) }))
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
