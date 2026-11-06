import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App, { queryClient } from '../App'
import { buildGraph } from '../components/PipelineGraph'
import { apiFixture, airflowExport, capabilities, detail, project, report, run, sources, spec } from './fixtures'

let requests: Array<{ path: string; method: string; body?: unknown }>
let overridden: Record<string, unknown>

function respond(path: string, value: unknown, status = 200) {
  overridden[path] = { value, status }
}

function open(path: string) {
  window.history.replaceState({}, '', path)
  render(<App />)
}

beforeEach(() => {
  requests = []
  overridden = {}
  queryClient.clear()
  queryClient.setDefaultOptions({ queries: { retry: false, staleTime: 0 } })
  localStorage.clear()
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input)
    const method = init?.method || 'GET'
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body
    requests.push({ path, method, body })
    if (path in overridden) {
      const { value, status } = overridden[path] as { value: unknown; status: number }
      return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
    }
    if (method === 'POST' && path === '/api/projects') return Response.json({ ...project, name: body.name })
    if (method === 'POST' && path === '/api/projects/p1/db-connections') return Response.json({
      id: 'db_0123456789abcdef0123456789abcdef', project_id: 'p1', kind: body.kind,
      name: body.name, host: body.host, port: body.port, database: body.database,
      username: body.username, secure: body.secure, has_password: true, created_at: project.created_at,
    })
    if (path.includes('/db-connections/db_0123456789abcdef0123456789abcdef/tables?')) return Response.json({ tables: ['orders'], namespace: 'public' })
    if (path.endsWith('/tables/public/orders')) return Response.json({
      source: { namespace: 'public', table: 'orders', columns: [{ name: 'order_id', type: 'integer', nullable: false }] },
      columns: [{ name: 'order_id', type: 'integer', nullable: false }], rows: [{ order_id: 101 }], sample_count: 1, limited: true,
    })
    if (method === 'PUT' && path.startsWith('/api/projects/p1/sources/') && path.endsWith('.csv')) {
      const file = path.split('/').at(-1)!
      return Response.json({ ...sources[0], id: file.slice(0, -4), file, is_demo: false })
    }
    if (method === 'POST' && path === '/api/projects/p1/runs') return Response.json({ ...run, id: 'r2', status: 'queued', phase: 'queued' })
    if (method === 'POST' && path === '/api/runs/r1/confirm') return Response.json({ ...run, status: 'queued' })
    if (method === 'POST' && ['/api/runs/r1/verify', '/api/runs/r1/repair', '/api/runs/r1/clarify'].includes(path)) return Response.json({ ...run, status: 'queued' })
    if (method === 'POST' && path === '/api/runs/r1/cancel') return Response.json({ ...run, status: 'cancelled' })
    return Response.json(apiFixture(path))
  }))
})

afterEach(() => { cleanup(); queryClient.clear(); vi.unstubAllGlobals() })

describe('рабочий интерфейс', () => {
  it('открывает каждую основную страницу без ошибки', async () => {
    for (const [path, title] of [
      ['/', 'Обзор платформы'], ['/projects', 'Проекты'], ['/projects/p1/sources', 'Источники данных'],
      ['/projects/p1/builder?run=r1', 'Конструктор конвейера'],
      ['/projects/p1/verification?run=r1', 'Центр проверок'],
      ['/projects/p1/agents?run=r1', 'Активность агентов'],
      ['/projects/p1/results?run=r1', 'Результаты'],
    ]) {
      open(path)
      expect(await screen.findByRole('heading', { name: title, level: 1 })).toBeInTheDocument()
      expect(screen.queryByText(/Страница не найдена/)).not.toBeInTheDocument()
      cleanup()
      queryClient.clear()
    }
  })

  it('показывает сохранённые вызовы модели и метрики агента без содержимого запроса', async () => {
    respond('/api/runs/r1/activity', [{
      id: 1, run_id: 'r1', agent: 'analyst', event: 'model_call_completed',
      detail: 'Model response received', model: 'local-model', duration_ms: 1234,
      input_tokens: 40, output_tokens: 12, cost_usd: null, error_code: null,
      occurred_at: '2026-11-06T10:00:00Z',
    }])
    open('/projects/p1/agents?run=r1')
    expect(await screen.findByText(/Модель: local-model/)).toBeInTheDocument()
    expect(screen.getByText(/вход: 40/)).toBeInTheDocument()
    expect(screen.getByText(/выход: 12/)).toBeInTheDocument()
    expect(screen.queryByText(/секретный запрос/)).not.toBeInTheDocument()
  })

  it('создаёт проект и открывает его источники', async () => {
    open('/projects')
    await userEvent.click(await screen.findByRole('button', { name: 'Создать проект' }))
    await userEvent.type(screen.getByLabelText('Название проекта'), 'Новый проект')
    await userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Создать проект' }))
    await waitFor(() => expect(window.location.pathname).toBe('/projects/p1/sources'))
    expect(requests).toContainEqual({ path: '/api/projects', method: 'POST', body: { name: 'Новый проект' } })
  })

  it('загружает CSV и показывает схему и строки', async () => {
    respond('/api/projects/p1/sources/new/preview', {
      source: { ...sources[0], id: 'new', file: 'new.csv', is_demo: false },
      columns: [{ name: 'order_id', type: 'integer', nullable: false }], rows: [{ order_id: 42 }], total_rows: 1,
    })
    open('/projects/p1/sources')
    const input = screen.getByLabelText('Выбрать CSV')
    await userEvent.upload(input, new File(['order_id\n42\n'], 'new.csv', { type: 'text/csv' }))
    await waitFor(() => expect(requests.some(item => item.path === '/api/projects/p1/sources/new.csv' && item.method === 'PUT')).toBe(true))
    expect(await screen.findByText('СХЕМА ТАБЛИЦЫ')).toBeInTheDocument()
    expect(await screen.findByText('42')).toBeInTheDocument()
  })

  it('загружает два CSV в один проект', async () => {
    open('/projects/p1/sources')
    await userEvent.upload(screen.getByLabelText('Выбрать CSV'), [
      new File(['order_id\n1\n'], 'first.csv', { type: 'text/csv' }),
      new File(['order_id\n2\n'], 'second.csv', { type: 'text/csv' }),
    ])
    await waitFor(() => expect(requests.filter(item => item.method === 'PUT' && item.path.endsWith('.csv')).length).toBe(2))
  })

  it('сохраняет PostgreSQL connection без повторного показа пароля и открывает таблицу', async () => {
    open('/projects/p1/sources')
    await screen.findByRole('heading', { name: 'Источники данных' })
    await userEvent.type(screen.getByLabelText('Пароль'), 'secret-test-value')
    await userEvent.click(screen.getByRole('button', { name: 'Проверить и сохранить' }))
    await waitFor(() => expect(requests.some(item => item.method === 'POST' && item.path === '/api/projects/p1/db-connections')).toBe(true))
    const body = requests.find(item => item.method === 'POST' && item.path === '/api/projects/p1/db-connections')!.body
    expect(body).toMatchObject({ kind: 'postgresql', username: 'pipeverify_reader', password: 'secret-test-value' })
    expect(await screen.findByRole('button', { name: /^orders$/ })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /^orders$/ }))
    expect(await screen.findByText('public.orders')).toBeInTheDocument()
    expect(document.querySelector('.db-schema-preview')?.textContent).toContain('101')
    await userEvent.selectOptions(screen.getByLabelText('Тип подключения'), 'clickhouse')
    expect(screen.getByRole('button', { name: 'Проверить и сохранить' })).toBeEnabled()
  })

  it('показывает статусы Airflow теста и запрашивает явное подтверждение публикации', async () => {
    const approved = { ...airflowExport, state: 'APPROVED' as const, approval_confirmed: true }
    respond('/api/projects/p1/airflow/exports', [airflowExport])
    respond('/api/projects/p1/airflow/exports/airflow_export_1', airflowExport)
    respond('/api/projects/p1/airflow/exports/airflow_export_1/approve', approved)
    vi.stubGlobal('confirm', () => true)
    open('/projects/p1/sources')
    expect(await screen.findByRole('heading', { name: 'Apache Airflow 3' })).toBeInTheDocument()
    expect((await screen.findAllByText('TESTED')).length).toBeGreaterThanOrEqual(2)
    expect(await screen.findByText('Верификация: passed · ClickHouse: verified · строк: 1 · проверок пройдено: 12')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Подтвердить публикацию' }))
    await waitFor(() => expect(requests).toContainEqual({
      path: '/api/projects/p1/airflow/exports/airflow_export_1/approve', method: 'POST', body: { confirmed: true },
    }))
  })

  it('показывает предварительный DAG и запускает ручной Airflow тест', async () => {
    const validated = { ...airflowExport, state: 'VALIDATED' as const,
      test_status: 'not_started', test: null }
    respond('/api/projects/p1/airflow/exports', [validated])
    respond('/api/projects/p1/airflow/exports/airflow_export_1', validated)
    respond('/api/projects/p1/airflow/exports/airflow_export_1/test', validated)
    open('/projects/p1/sources')
    expect(await screen.findByRole('heading', { name: 'Apache Airflow 3' })).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: 'Тестовый запуск' })).toBeInTheDocument()
    await userEvent.click(screen.getByText('Предварительный просмотр DAG'))
    expect(screen.getByText(/from airflow\.sdk import DAG, task/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Тестовый запуск' }))
    await waitFor(() => expect(requests).toContainEqual({
      path: '/api/projects/p1/airflow/exports/airflow_export_1/test', method: 'POST', body: undefined,
    }))
  })

  it('разделяет проектирование, проверку и исправление на отдельные действия', async () => {
    respond('/api/runs/r1', { ...run, status: 'ready_for_verification', phase: 'finished' })
    respond('/api/runs/r1/detail', { ...detail, status: 'ready_for_verification',
      attempts: [{ ...detail.attempts[0], status: 'compiled', report: null }] })
    open('/projects/p1/builder?run=r1')
    await userEvent.click(await screen.findByRole('button', { name: 'Запустить проверку' }))
    await waitFor(() => expect(requests.some(item => item.path === '/api/runs/r1/verify' && item.method === 'POST')).toBe(true))
    cleanup(); queryClient.clear(); requests = []
    respond('/api/runs/r1', { ...run, status: 'verification_failed', phase: 'finished' })
    respond('/api/runs/r1/detail', { ...detail, status: 'verification_failed' })
    vi.stubGlobal('confirm', () => true)
    open('/projects/p1/builder?run=r1')
    await userEvent.click(await screen.findByRole('button', { name: 'Автоматически исправить' }))
    await waitFor(() => expect(requests.some(item => item.path === '/api/runs/r1/repair' && item.method === 'POST')).toBe(true))
  })

  it('сохраняет введённое уточнение вместо возврата к неоднозначной фразе', async () => {
    respond('/api/runs/r1', { ...run, status: 'needs_clarification', task_text: 'Рассчитайте выручку' })
    respond('/api/runs/r1/detail', { ...detail, status: 'needs_clarification',
      requirements: { ...detail.requirements, clarifications: [{ id: 'status_rule',
        question: 'Какие статусы заказов учитывать?', reason: 'Не указано' }] } })
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByRole('heading', { name: 'Нужны уточнения' })).toBeInTheDocument()
    const textarea = screen.getByLabelText('Описание обработки') as HTMLTextAreaElement
    fireEvent.change(textarea, { target: { value: capabilities.demo_text } })
    await waitFor(() => expect(textarea.value).toBe(capabilities.demo_text))
    await userEvent.click(screen.getByRole('button', { name: 'Продолжить с уточнением' }))
    await waitFor(() => expect(requests).toContainEqual({ path: '/api/runs/r1/clarify',
      method: 'POST', body: { task_text: capabilities.demo_text } }))
  })

  it('строит DAG из PipelineSpec и показывает SQL', async () => {
    const graph = buildGraph(spec, report)
    expect(graph.nodes).toHaveLength(spec.sources.length + spec.operations.length)
    expect(graph.edges).toHaveLength(spec.dependencies.length)
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByText('Граф операций')).toBeInTheDocument()
    expect(await screen.findByText(/SELECT customer_id, SUM\(line_amount\)/)).toBeInTheDocument()
  })

  it('запускает проектирование через API с выбранными источниками', async () => {
    open('/projects/p1/builder')
    const button = await screen.findByRole('button', { name: 'Начать проектирование' })
    await waitFor(() => expect(button).toBeEnabled())
    await userEvent.click(button)
    await waitFor(() => expect(requests.some(item => item.path === '/api/projects/p1/runs' && item.method === 'POST')).toBe(true))
    const call = requests.find(item => item.path === '/api/projects/p1/runs' && item.method === 'POST')!
    expect(call.body).toMatchObject({ task_text: capabilities.demo_text, source_ids: ['orders', 'order_items'] })
  })

  it('показывает контракт, задачу и статус проверки', async () => {
    open('/projects/p1/verification?run=r1')
    expect(await screen.findByText('paid_revenue')).toBeInTheDocument()
    expect(await screen.findByText('Revenue matches source oracle')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /paid_revenue/ }))
    expect(await screen.findByText('customer_revenue')).toBeInTheDocument()
    expect(screen.getByText('explicit request')).toBeInTheDocument()
    expect(screen.getByText('confirmed')).toBeInTheDocument()
  })

  it('показывает историю ремонта и не скрывает исходное нарушение', async () => {
    respond('/api/runs/r1/detail', {
      ...detail, repair_outcome: 'success',
      versions: [...detail.versions, { version: 1, reason: 'typed repair', specification: spec }],
      attempts: [
        { ...detail.attempts[0], status: 'violation', report: { ...report, status: 'violation',
          checks: [{ ...report.checks[1], status: 'violation', detail: 'Missing paid filter' }] },
          violated_contract_ids: ['paid_revenue'], counterexamples: [{ check_id: 'paid_revenue',
            contract_id: 'paid_revenue', task_ids: ['customer_revenue'], message: 'Missing paid filter',
            expected: 55000, observed: 60000 }] },
        { ...detail.attempts[0], attempt: 1, version: 1 },
      ],
    })
    open('/projects/p1/verification?run=r1')
    expect(await screen.findByText(/Итог исправления: успешно проверено/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /ПОПЫТКА 1/ }))
    expect((await screen.findAllByText('Missing paid filter')).length).toBeGreaterThan(0)
    expect(screen.getByText('Версия 0')).toBeInTheDocument()
  })

  it('показывает складской отчёт из API и происхождение контракта', async () => {
    respond('/api/demos/stock', {
      mode: 'deterministic_fixture', scenario: 'stock_ledger',
      specification: { ...spec, id: 'stock_balance_correct_v1',
        contracts: [{ ...spec.contracts[0], id: 'stock_balance', rule: 'stock_balance',
          provenance: { origin: 'user', status: 'confirmed', confirmed_by: 'user',
            evidence: 'Stock requirement from user' } }] },
      report: { ...report, pipeline_id: 'stock_balance_correct_v1',
        result: [{ product_id: 1, balance: 18 }],
        checks: [{ ...report.checks[1], id: 'stock_balance', contract_id: 'stock_balance',
          detail: 'balances match source movements' }] },
    })
    open('/projects/p1/verification?run=r1')
    await userEvent.click(screen.getByRole('button', { name: 'Показать складской пример' }))
    expect(await screen.findByText(/детерминированный запуск на CSV/)).toBeInTheDocument()
    await userEvent.click(await screen.findByRole('button', { name: /stock_balance/ }))
    expect(screen.getByText('Stock requirement from user')).toBeInTheDocument()
    expect(screen.getByText('confirmed · user')).toBeInTheDocument()
  })

  it('открывает таблицу результата, SQL, спецификацию и отчёт', async () => {
    open('/projects/p1/results?run=r1')
    expect(await screen.findByText('55000.00')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('tab', { name: 'SQL' }))
    expect(screen.getByText(/SELECT customer_id, SUM\(line_amount\)/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('tab', { name: 'PipelineSpec' }))
    expect(screen.getByText(/"paid_orders_revenue_v1"/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('tab', { name: 'Отчёт' }))
    expect(screen.getByText(/"paid_revenue"/)).toBeInTheDocument()
  })

  it('показывает ошибку API', async () => {
    respond('/api/projects', { detail: 'База недоступна' }, 503)
    open('/projects')
    expect(await screen.findByText('База недоступна')).toBeInTheDocument()
  })

  it('не запускает произвольный текст без LLM и явно сообщает об ограничении', async () => {
    open('/projects/p1/builder')
    const textarea = await screen.findByLabelText('Описание обработки')
    await userEvent.clear(textarea)
    await userEvent.type(textarea, 'Произвольная новая задача')
    expect(screen.getByText(/Для произвольной задачи настройте реальную LLM/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Начать проектирование' })).toBeDisabled()
  })

  it('показывает различие демо и живого выполнения', async () => {
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByText(/Демонстрационные CSV/)).toBeInTheDocument()
    expect(screen.getByText('Демо-режим')).toBeInTheDocument()
  })

  it('переключает светлую и тёмную темы', async () => {
    open('/')
    fireEvent.click(screen.getByRole('button', { name: 'Включить тёмную тему' }))
    expect(document.documentElement.dataset.theme).toBe('dark')
  })
})
