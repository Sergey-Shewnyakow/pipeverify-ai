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
    if (method === 'DELETE') {
      if (path === '/api/projects/p1') respond('/api/projects', [])
      if (path === '/api/projects/p1/sources/orders') respond('/api/projects/p1/sources', sources.filter(item => item.id !== 'orders'))
      return Response.json({ deleted: true, deleted_run_ids: ['r1'], cleanup_pending: false })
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
  it('показывает последствия удаления проекта и удаляет только после подтверждения', async () => {
    respond('/api/projects/p1/deletion', { name: project.name, source_count: 2, run_count: 1, blocked: false, token: 'a'.repeat(64) })
    open('/projects')
    await userEvent.click(await screen.findByRole('button', { name: `Удалить проект ${project.name}` }))
    const dialog = await screen.findByRole('dialog', { name: 'Удалить проект?' })
    expect(await within(dialog).findByText(/Файлов: 2. Связанных запусков: 1/)).toBeInTheDocument()
    expect(requests.some(item => item.method === 'DELETE')).toBe(false)
    await userEvent.click(within(dialog).getByRole('button', { name: 'Отмена' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(requests.some(item => item.method === 'DELETE')).toBe(false)
    await userEvent.click(screen.getByRole('button', { name: `Удалить проект ${project.name}` }))
    const reopened = await screen.findByRole('dialog')
    await waitFor(() => expect(within(reopened).getByRole('button', { name: 'Удалить' })).toBeEnabled())
    await userEvent.click(within(reopened).getByRole('button', { name: 'Удалить' }))
    expect(await screen.findByText('Проект удалён.')).toBeInTheDocument()
    await waitFor(() => expect(requests).toContainEqual({ path: '/api/projects/p1', method: 'DELETE', body: { token: 'a'.repeat(64) } }))
  })

  it('удаляет выбранный источник и обновляет список файлов', async () => {
    respond('/api/projects/p1/sources/orders/deletion', { name: 'orders.csv', source_count: 1, run_count: 1, blocked: false, token: 'b'.repeat(64) })
    respond('/api/projects/p1/sources/order_items/preview', { source: sources[1], rows: [], columns: sources[1].source.input_schema.columns, total_rows: 0 })
    open('/projects/p1/sources')
    await userEvent.click(await screen.findByRole('button', { name: 'Удалить источник orders.csv' }))
    const dialog = await screen.findByRole('dialog', { name: 'Удалить источник?' })
    await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Удалить' })).toBeEnabled())
    expect(within(dialog).getByText(/использующие её запуски с результатами/)).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole('button', { name: 'Удалить' }))
    expect(await screen.findByText('Источник и связанные запуски удалены.')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Удалить источник orders.csv' })).not.toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Удалить источник order_items.csv' })).toBeInTheDocument()
    expect(requests).toContainEqual({ path: '/api/projects/p1/sources/orders', method: 'DELETE', body: { token: 'b'.repeat(64) } })
  })

  it('запрещает удаление при активной задаче и показывает причину', async () => {
    respond('/api/projects/p1/deletion', { name: project.name, source_count: 2, run_count: 1, blocked: true, token: 'c'.repeat(64) })
    open('/projects')
    await userEvent.click(await screen.findByRole('button', { name: `Удалить проект ${project.name}` }))
    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText(/Сейчас выполняются связанные задачи/)).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: 'Удалить' })).toBeDisabled()
    expect(requests.some(item => item.method === 'DELETE')).toBe(false)
  })

  it('сохраняет окно и показывает ошибку, если данные изменились до удаления', async () => {
    respond('/api/projects/p1/deletion', { name: project.name, source_count: 2, run_count: 1, blocked: false, token: 'd'.repeat(64) })
    respond('/api/projects/p1', { detail: 'Состав данных изменился.' }, 409)
    open('/projects')
    await userEvent.click(await screen.findByRole('button', { name: `Удалить проект ${project.name}` }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Удалить' })).toBeEnabled())
    await userEvent.click(within(dialog).getByRole('button', { name: 'Удалить' }))
    expect(await within(dialog).findByText('Состав данных изменился.')).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it.each(['question_answers', 'revised_task'])('отправляет короткий ответ аналитику для паузы %s', async expectedAnswer => {
    const text = 'Выведи товары и сколько купили'
    const question = 'Учитывать только оплаченные заказы или все статусы?'
    respond('/api/runs/r1', { ...run, status: 'needs_clarification', task_text: text, pause: {
      id: 'short-answer', role: 'analyst', return_stage: 'analysis', expected_answer: expectedAnswer,
      requirements_revision: 'dialogue-rev', specification_version: null,
      questions: [{ id: 'status', question, reason: 'Неясно, какие заказы учитывать.' }],
    } })
    open('/projects/p1/builder?run=r1')
    const answer = await screen.findByRole('textbox', { name: question })
    const send = screen.getByRole('button', { name: 'Продолжить с уточнением' })
    expect(send).toBeDisabled()
    await userEvent.type(answer, 'только оплаченные')
    expect(screen.getByLabelText('Описание обработки')).toHaveValue(text)
    await userEvent.click(send)
    await waitFor(() => expect(requests).toContainEqual({ path: '/api/runs/r1/clarify', method: 'POST',
      body: { pause_id: 'short-answer', answers: { status: 'только оплаченные' } } }))
  })

  it('показывает сохранённый вопрос и ответ вместе с исходным запросом', async () => {
    respond('/api/runs/r1', { ...run, requirements: { ...run.requirements,
      clarification_answers: [{ question_id: 'status', question: 'Какие заказы учитывать?', answer: 'только оплаченные' }] } })
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByText('Уточнения к задаче')).toBeInTheDocument()
    expect(screen.getByText('Ваш ответ: только оплаченные')).toBeInTheDocument()
    expect(screen.getByLabelText('Описание обработки')).toHaveValue(run.task_text)
  })

  it('объясняет обычную фразу и позволяет уточнить её до подтверждения', async () => {
    const text = 'Выведи товары и сколько купили. Учитывай только оплаченные заказы.'
    const description = 'Сложить значения поля «количество единиц». Отдельный итог для каждой группы: «товар».'
    respond('/api/runs/r1', { ...run, mode: 'llm', llm_mode: 'deepseek', status: 'awaiting_confirmation',
      task_text: text, requirements: { ...run.requirements,
        requirements: [{ id: 'units', text: 'Показать каждый товар и общее количество купленных единиц.', evidence: text }] },
      contract_review: { revision: 'f'.repeat(64), applicability: 'Выборка оплаченных заказов.',
        rules: [{ kind: 'group', description, expression: 'SUM(order_items.quantity) BY product', requirement_ids: ['units'] }],
        gaps: [], decision: null, binding_error: null } })
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByText('Как аналитик понял задачу')).toBeInTheDocument()
    expect(screen.getByText(`Группировка · ${description}`)).toBeInTheDocument()
    const technical = screen.getByText('Технические параметры')
    expect(technical.closest('details')).not.toHaveAttribute('open')
    await userEvent.click(screen.getByRole('radio', { name: 'Подтверждаю параметры контракта' }))
    const confirmButton = screen.getByRole('button', { name: /Подтвердить и построить DAG/ })
    expect(confirmButton).toBeEnabled()
    await userEvent.click(screen.getByRole('button', { name: 'Уточнить исходный запрос' }))
    const input = screen.getByLabelText('Описание обработки')
    expect(input).toHaveFocus()
    expect(input).toHaveValue(text)
    await userEvent.type(input, ' За последний месяц.')
    await userEvent.click(screen.getByRole('radio', { name: 'Подтверждаю параметры контракта' }))
    expect(confirmButton).toBeDisabled()
    expect(screen.getByText(/Запрос изменён. Запустите новый анализ/)).toBeInTheDocument()
    expect(requests.some(item => item.path === '/api/runs/r1/confirm' && item.method === 'POST')).toBe(false)
  })

  it('показывает выходные столбцы и повторы общего запроса перед подтверждением', async () => {
    const text = 'Выведи товары из заказов со статусом paid, сохрани повторы.'
    respond('/api/runs/r1', { ...run, mode: 'llm', llm_mode: 'deepseek', status: 'awaiting_confirmation',
      task_text: text, requirements: { ...run.requirements,
        requirements: [{ id: 'products', text, evidence: text }] },
      contract_review: { revision: 'e'.repeat(64), applicability: 'Выборка товаров из оплаченных заказов.',
        oracle: 'query_result', rules: [
          { kind: 'filter', expression: "orders.status = 'paid'", requirement_ids: ['products'] },
          { kind: 'select', expression: 'order_items.product AS product', requirement_ids: ['products'] },
          { kind: 'distinct', expression: 'Повторы строк результата сохраняются', requirement_ids: ['products'] },
        ], gaps: [], decision: null, binding_error: null } })
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByText('Выходные столбцы · order_items.product AS product')).toBeInTheDocument()
    expect(screen.getByText('Повторы · Повторы строк результата сохраняются')).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'Подтверждаю параметры контракта' })).not.toBeChecked()
    expect(screen.getByRole('button', { name: /Подтвердить и построить DAG/ })).toBeDisabled()
  })

  it.each(['qwen', 'deepseek', 'hybrid'])('отправляет выбранный LLM-режим %s для нового запуска', async mode => {
    respond('/api/capabilities', { ...capabilities, real_available: true, llm_available: true,
      llm_modes: { qwen: true, deepseek: true, hybrid: true } })
    open('/projects/p1/builder')
    await userEvent.selectOptions(await screen.findByLabelText('Режим проектирования'), 'real')
    await userEvent.selectOptions(await screen.findByLabelText('Модель для нового запуска'), mode)
    await userEvent.click(screen.getByRole('button', { name: 'Начать проектирование' }))
    await waitFor(() => expect(requests).toContainEqual({ path: '/api/projects/p1/runs', method: 'POST',
      body: expect.objectContaining({ provider_mode: 'real', llm_mode: mode }) }))
  })

  it('восстанавливает выбранную модель сохранённого запуска', async () => {
    respond('/api/capabilities', { ...capabilities, real_available: true, llm_available: true,
      llm_modes: { qwen: true, deepseek: true, hybrid: true } })
    respond('/api/runs/r1', { ...run, mode: 'llm', llm_mode: 'deepseek' })
    open('/projects/p1/builder?run=r1')
    await waitFor(() => expect(screen.getByLabelText('Модель для нового запуска')).toHaveValue('deepseek'))
  })

  it('показывает доступную Qwen при отсутствии настройки DeepSeek', async () => {
    respond('/api/capabilities', { ...capabilities, real_available: true, llm_available: true,
      llm_modes: { qwen: true, deepseek: false, hybrid: false } })
    open('/projects/p1/builder')
    await userEvent.selectOptions(await screen.findByLabelText('Режим проектирования'), 'real')
    const selection = await screen.findByLabelText('Модель для нового запуска')
    expect(selection).toHaveValue('qwen')
    expect(within(selection).getByRole('option', { name: 'Только DeepSeek (не настроено)' })).toBeDisabled()
    expect(within(selection).getByRole('option', { name: 'Qwen + DeepSeek (не настроено)' })).toBeDisabled()
  })

  it('позволяет уточнить старый запуск без проверенного контракта', async () => {
    respond('/api/runs/r1', { ...run, status: 'verification_incomplete', run_version: 12,
      pause: { id: 'contract-pause', role: 'analyst', return_stage: 'analysis',
        requirements_revision: 'c'.repeat(64), specification_version: 0, expected_answer: 'revised_task',
        questions: [{ id: 'contract_rules', question: 'Уточните правила независимой проверки.',
          reason: 'Исходная формулировка не связана с проверяемым правилом.' }] } })
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByRole('heading', { name: 'Нужны уточнения' })).toBeInTheDocument()
    expect(screen.getByText('Уточните правила независимой проверки.')).toBeInTheDocument()
    const updated = 'Учитывай только paid, умножай quantity на unit_price и суммируй по customer_id.'
    fireEvent.change(document.querySelector('#task-text')!, { target: { value: updated } })
    await userEvent.click(screen.getByRole('button', { name: 'Продолжить с уточнением' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/runs/r1/clarify', expect.objectContaining({
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Run-Version': '12' },
      body: JSON.stringify({ pause_id: 'contract-pause', revised_task: updated }),
    })))
  })

  it('показывает формальное правило и исходные слова перед подтверждением', async () => {
    const quote = 'Посчитай, сколько каждый клиент потратил на оплаченные заказы.'
    respond('/api/runs/r1', { ...run, status: 'awaiting_confirmation',
      requirements: { ...run.requirements, requirements: [{ id: 'paid_only',
        text: "Оплаченный заказ имеет status = 'paid'.", evidence: quote }] },
      contract_review: { revision: 'd'.repeat(64), applicability: 'Выручка по клиентам',
        rules: [{ kind: 'filter', expression: "orders.status = 'paid'", requirement_ids: ['paid_only'] }],
        gaps: [], decision: null, binding_error: null } })
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByText("Фильтр · orders.status = 'paid'")).toBeInTheDocument()
    expect(screen.getByText(`Основание: «${quote}»`)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Подтвердить и построить DAG/ })).toBeDisabled()
  })

  it('показывает конкретное поле некорректного ответа агента', async () => {
    respond('/api/runs/r1', { ...run, status: 'failed', failure_kind: 'response_error', errors: [{
      agent: 'architect', code: 'invalid_pipeline_spec', message: 'architect output failed validation',
      details: [{ location: 'operations.3.join.left_on', message: 'Bare column identifier required', type: 'string_pattern_mismatch' }],
    }] })
    open('/projects/p1/builder?run=r1')
    const alert = await screen.findByRole('alert')
    expect(within(alert).getByText('operations.3.join.left_on')).toBeInTheDocument()
    expect(within(alert).getByText(/Bare column identifier required/)).toBeInTheDocument()
  })

  it('возобновляет прерванную операцию по сохранённой версии запуска', async () => {
    respond('/api/runs/r1', { ...run, status: 'failed', phase: 'interrupted', run_version: 7,
      can_resume: true, remaining_budget: { repairs: 2, requests: 9 } })
    respond('/api/runs/r1/resume', { ...run, status: 'queued' })
    open('/projects/p1/builder?run=r1')
    await userEvent.click(await screen.findByRole('button', { name: 'Продолжить с контрольной точки' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/runs/r1/resume', expect.objectContaining({
      method: 'POST', headers: { 'X-Run-Version': '7' },
    })))
  })

  it('открывает каждую основную страницу без ошибки', async () => {
    for (const [path, title] of [
      ['/', 'Обзор платформы'], ['/projects', 'Проекты'], ['/projects/p1/sources', 'Источники данных'],
      ['/projects/p1/builder?run=r1', 'Конструктор конвейера'],
      ['/projects/p1/verification?run=r1', 'Центр проверок'],
      ['/projects/p1/agents?run=r1', 'Активность агентов'],
      ['/projects/p1/llm?run=r1', 'Запросы и ответы LLM'],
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

  it('показывает исходные сообщения модели и фильтрует вызовы по агенту', async () => {
    const call = {
      id: '0123456789ab', agent: 'analyst', provider: 'openai_compatible', model: 'local-qwen',
      started_at: '2026-12-02T10:00:00Z', finished_at: '2026-12-02T10:00:02Z', status: 'completed',
      system_prompt: 'Extract user rules', user_payload: { text: 'Посчитай количество заказов' },
      response: '<img src=x onerror="danger()">', error_code: null, duration_ms: 2000,
      input_tokens: 42, output_tokens: 7, legacy: false,
    }
    respond('/api/runs/r1/llm-calls', [call, { ...call, id: '0123456789ac', agent: 'architect',
      provider: 'deepseek', model: 'deepseek-flash', fallback_reason: 'transport_error',
      cost_usd: '0.001', usage_estimated: true,
      user_payload: { text: 'Build a DAG' }, status: 'failed', response: null, error_code: 'model_timeout' }])
    open('/projects/p1/llm?run=r1')
    expect(await screen.findByText(/Посчитай количество заказов/)).toBeInTheDocument()
    expect(screen.getByText('<img src=x onerror="danger()">')).toBeInTheDocument()
    expect(document.querySelector('img[src="x"]')).toBeNull()
    expect(screen.getAllByText('Токены: 42 → 7').length).toBe(2)
    expect(screen.getByText(/Переход на резервную модель: локальная модель недоступна/)).toBeInTheDocument()
    expect(screen.getByText('Оценка стоимости: $0.001')).toBeInTheDocument()
    expect(screen.getByText(/Расход зарезервирован/)).toBeInTheDocument()
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Фильтр по агенту' }), 'architect')
    expect(screen.queryByText(/Посчитай количество заказов/)).not.toBeInTheDocument()
    expect(screen.getByText(/Вызов завершился ошибкой: model_timeout/)).toBeInTheDocument()
  })

  it('показывает запрос во время ожидания и полученный ответ после обновления', async () => {
    const call = { id: '0123456789ab', agent: 'analyst', provider: 'openai_compatible', model: 'local-qwen',
      started_at: '2026-12-02T10:00:00Z', finished_at: null, status: 'pending', system_prompt: 'Analyze',
      user_payload: { text: 'Текущий вопрос' }, response: null, error_code: null,
      duration_ms: null, input_tokens: null, output_tokens: null, legacy: false }
    respond('/api/runs/r1', { ...run, status: 'running', phase: 'analyst', mode: 'llm' })
    respond('/api/runs/r1/llm-calls', [call])
    open('/projects/p1/llm?run=r1')
    expect(await screen.findByText(/Текущий вопрос/)).toBeInTheDocument()
    expect(screen.getByText(/Ответ появится после завершения вызова/)).toBeInTheDocument()
    respond('/api/runs/r1/llm-calls', [{ ...call, status: 'completed', response: 'Готовый ответ модели' }])
    await userEvent.click(screen.getByRole('button', { name: 'Обновить' }))
    expect(await screen.findByText('Готовый ответ модели')).toBeInTheDocument()
    expect(screen.getByText('Ответ получен')).toBeInTheDocument()
  })

  it('открывает журнал из навигации с сохранением выбранного запуска', async () => {
    open('/projects/p1/agents?run=r1')
    const navigation = await screen.findByRole('navigation', { name: 'Навигация проекта' })
    await userEvent.click(within(navigation).getByRole('link', { name: 'Запросы и ответы LLM' }))
    expect(await screen.findByRole('heading', { name: 'Запросы и ответы LLM', level: 1 })).toBeInTheDocument()
    expect(window.location.search).toBe('?run=r1')
    expect(await screen.findByText('Сообщений пока нет')).toBeInTheDocument()
  })

  it('показывает непокрытое правило при незавершённой проверке', async () => {
    const threshold = { id: 'min_revenue', text: 'Выручка выше 100 000' }
    const coverage = {
      id: 'verification_coverage', kind: 'coverage', status: 'not_executed',
      detail: 'Missing functional evidence for: min_revenue', requirement_ids: [threshold.id],
      observed: {
        paid_only: { status: 'passed', contract_id: 'paid_revenue', check_ids: ['paid_revenue:paid_filter'] },
        min_revenue: { status: 'not_executed', contract_id: null, check_ids: [] },
      },
    }
    respond('/api/runs/r1/detail', {
      ...detail, versions: [{ ...detail.versions[0], specification: { ...spec, requirements: [...spec.requirements, threshold] } }],
      attempts: [{ ...detail.attempts[0], report: { ...report, status: 'not_executed', checks: [coverage] } }],
    })
    open('/projects/p1/verification?run=r1')
    expect(await screen.findByRole('heading', { name: 'Покрытие требований' })).toBeInTheDocument()
    expect(screen.getByText(threshold.text)).toBeInTheDocument()
    expect(screen.getByText('Нет подтверждённой проверки для этого правила')).toBeInTheDocument()
    expect(screen.getByText('paid_revenue:paid_filter')).toBeInTheDocument()
  })

  it('привязывает отдельное решение по контракту к показанной версии', async () => {
    const revision = 'a'.repeat(64)
    respond('/api/runs/r1', { ...run, status: 'awaiting_confirmation', contract_review: {
      revision, applicability: 'Заказы и позиции', decision: null, gaps: [],
      rules: [{ kind: 'filter', expression: "orders.status = 'paid'", requirement_ids: ['paid_only'] }],
    } })
    open('/projects/p1/builder?run=r1')
    const button = await screen.findByRole('button', { name: /Подтвердить и построить DAG/ })
    expect(button).toBeDisabled()
    expect(screen.getByText(/Фильтр · orders.status/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('radio', { name: 'Подтверждаю параметры контракта' }))
    await userEvent.click(button)
    await waitFor(() => expect(requests).toContainEqual({
      path: '/api/runs/r1/confirm', method: 'POST', body: { revision, accept: true },
    }))
  })

  it('показывает непроверенную формулу и позволяет явно отклонить контракт', async () => {
    const revision = 'b'.repeat(64)
    const gap = 'discount — отсутствует независимая проверка: применить скидку 10%'
    respond('/api/runs/r1', { ...run, status: 'awaiting_confirmation', contract_review: {
      revision, applicability: 'Заказы', decision: null, gaps: [gap], rules: [],
    } })
    open('/projects/p1/builder?run=r1')
    expect(await screen.findByText(gap)).toBeInTheDocument()
    expect(screen.queryByRole('radio', { name: 'Подтверждаю параметры контракта' })).toBeNull()
    await userEvent.click(screen.getByRole('radio', { name: 'Продолжить без подтверждённого контракта' }))
    await userEvent.click(screen.getByRole('button', { name: /Подтвердить и построить DAG/ }))
    await waitFor(() => expect(requests).toContainEqual({
      path: '/api/runs/r1/confirm', method: 'POST', body: { revision, accept: false },
    }))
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
    respond('/api/runs/r1', { ...run, status: 'needs_clarification', task_text: 'Рассчитайте выручку', pause: {
      id: 'p1', role: 'analyst', expected_answer: 'revised_task', return_stage: 'analysis', requirements_revision: 'rev1',
      specification_version: null, questions: [{ id: 'status_rule', question: 'Какие статусы заказов учитывать?', reason: 'Не указано' }],
    } })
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
      method: 'POST', body: { pause_id: 'p1', revised_task: capabilities.demo_text } }))
  })

  it('отправляет ответ верификатору с идентификаторами паузы и вопроса', async () => {
    respond('/api/runs/r1', { ...run, status: 'needs_clarification', pause: {
      id: 'p2', role: 'verifier', return_stage: 'repair', expected_answer: 'question_answers',
      requirements_revision: 'rev2', specification_version: 0, questions: [
        { id: 'join', question: 'Какой узел исправить?', reason: 'Пропущен фильтр' }],
    } })
    open('/projects/p1/builder?run=r1')
    const field = await screen.findByRole('textbox', { name: 'Какой узел исправить?' })
    const send = screen.getByRole('button', { name: 'Продолжить с уточнением' })
    expect(send).toBeDisabled()
    await userEvent.type(field, 'joined_items')
    await userEvent.click(send)
    await waitFor(() => expect(requests).toContainEqual({ path: '/api/runs/r1/clarify',
      method: 'POST', body: { pause_id: 'p2', answers: { join: 'joined_items' } } }))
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
