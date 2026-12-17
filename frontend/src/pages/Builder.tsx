import type { RunPause, ClarificationReply, ContractDecision, LlmMode } from '../types'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, ArrowRight, Check, ChevronRight, CircleAlert, Code2, Database, GitBranch, Lightbulb, Play, Settings2, Sparkles, Workflow } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api } from '../api'
import { ActionError, EmptyState, ErrorState, LoadingState } from '../components/PageState'
import { PipelineGraph } from '../components/PipelineGraph'
import { StatusBadge, verificationState } from '../components/StatusBadge'
import { useWorkspaceRun } from '../useWorkspace'

const agentNames = [
  { id: 'analyst', label: 'Анализ задачи', number: '01' },
  { id: 'architect', label: 'План обработки', number: '02' },
  { id: 'developer', label: 'Подготовка SQL', number: '03' },
  { id: 'verifier', label: 'Разбор нарушений', number: '04' },
]
const llmLabels: Record<LlmMode, string> = {
  qwen: 'Только Qwen', deepseek: 'Только DeepSeek', hybrid: 'Qwen + DeepSeek',
}

export default function Builder() {
  const { projectId = '' } = useParams()
  const client = useQueryClient()
  const capabilities = useQuery({ queryKey: ['capabilities'], queryFn: api.capabilities })
  const sources = useQuery({ queryKey: ['sources', projectId], queryFn: () => api.sources(projectId), enabled: !!projectId })
  const workspace = useWorkspaceRun(projectId)
  const [task, setTask] = useState('')
  const [selectedSources, setSelectedSources] = useState<string[]>([])
  const [demoFault, setDemoFault] = useState('')
  const [providerMode, setProviderMode] = useState<'mock' | 'real'>('mock')
  const [llmMode, setLlmMode] = useState<LlmMode>('hybrid')
  const [repairLimit, setRepairLimit] = useState(3)
  const [selectedNode, setSelectedNode] = useState<string | null>(workspace.searchParams.get('node'))
  const restoredRun = useRef<string | null>(null)
  const taskInput = useRef<HTMLTextAreaElement>(null)
  useEffect(() => { if (capabilities.data?.demo_text) setTask(previous => previous || capabilities.data!.demo_text) }, [capabilities.data])
  useEffect(() => {
    const currentRun = workspace.run.data
    if (currentRun && restoredRun.current !== JSON.stringify([currentRun.id, currentRun.task_text])) {
      restoredRun.current = JSON.stringify([currentRun.id, currentRun.task_text])
      setTask(currentRun.task_text)
      setProviderMode(currentRun.mode === 'llm' ? 'real' : 'mock')
      if (currentRun.llm_mode) setLlmMode(currentRun.llm_mode)
      setRepairLimit(currentRun.max_repair_attempts)
    }
  }, [workspace.run.data])
  useEffect(() => {
    const modes = capabilities.data?.llm_modes
    if (modes && !modes[llmMode] && !workspace.run.data?.llm_mode) {
      const available = (['hybrid', 'qwen', 'deepseek'] as LlmMode[]).find(mode => modes[mode])
      if (available) setLlmMode(available)
    }
  }, [capabilities.data, llmMode, workspace.run.data?.llm_mode])
  useEffect(() => { if (sources.data?.length && !selectedSources.length) setSelectedSources(sources.data.map(source => source.id)) }, [sources.data, selectedSources.length])
  useEffect(() => {
    if (selectedSources.includes('products') && selectedSources.includes('stock_movements')
        && capabilities.data?.stock_text && task === capabilities.data.demo_text) {
      setTask(capabilities.data.stock_text)
    }
  }, [selectedSources, capabilities.data, task])
  useEffect(() => { const node = workspace.searchParams.get('node'); if (node) setSelectedNode(node) }, [workspace.searchParams])

  const start = useMutation({ mutationFn: () => api.startRun(projectId, task.trim(), selectedSources,
    demoFault || null, repairLimit, providerMode, true, llmMode), onSuccess: run => {
    workspace.setRunId(run.id)
    client.invalidateQueries({ queryKey: ['project-runs', projectId] })
    client.invalidateQueries({ queryKey: ['dashboard'] })
  } })
  const [choice, setChoice] = useState<ContractDecision | null>(null)
  const review = workspace.run.data?.contract_review
  const currentChoice = choice && review && choice.revision === review.revision ? choice : null
  const version = workspace.run.data?.run_version
  const confirm = useMutation({ mutationFn: () => api.confirmRun(workspace.runId!, currentChoice!, version), onSuccess: () => {
    client.invalidateQueries({ queryKey: ['run', workspace.runId] })
    client.invalidateQueries({ queryKey: ['run-detail', workspace.runId] })
  } })
  const refreshRun = () => { client.invalidateQueries({ queryKey: ['run', workspace.runId] }); client.invalidateQueries({ queryKey: ['run-detail', workspace.runId] }); client.invalidateQueries({ queryKey: ['project-runs', projectId] }) }

  const verify = useMutation({ mutationFn: () => api.verifyRun(workspace.runId!, version), onSuccess: refreshRun })
  const repair = useMutation({ mutationFn: () => api.repairRun(workspace.runId!, version), onSuccess: refreshRun })
  const resume = useMutation({ mutationFn: () => api.resumeRun(workspace.runId!, version), onSuccess: refreshRun })
  const cancel = useMutation({ mutationFn: () => api.cancelRun(workspace.runId!, version), onSuccess: refreshRun })
  const run = workspace.run.data
  const taskEdited = Boolean(run && task.trim() !== run.task_text.trim())
  const detail = workspace.detail.data
  const spec = detail?.versions.at(-1)?.specification || null
  const attempt = detail?.attempts.at(-1)
  const report = attempt?.report || null
  const selectedOperation = useMemo(() => spec?.operations.find(operation => operation.id === selectedNode), [spec, selectedNode])
  const selectedSource = useMemo(() => spec?.sources.find(source => source.id === selectedNode), [spec, selectedNode])
  const stageSql = selectedNode ? attempt?.developer.stage_sql[selectedNode] : null
  const mock = providerMode === 'mock'
  const revenueSources = selectedSources.length === 2 && selectedSources.includes('orders') && selectedSources.includes('order_items')
  const stockSources = selectedSources.length === 2 && selectedSources.includes('products') && selectedSources.includes('stock_movements')
  const supportsMock = !mock || (revenueSources && [capabilities.data?.demo_text, 'Рассчитайте выручку'].includes(task.trim()))
    || (stockSources && task.trim() === capabilities.data?.stock_text)
  const canStart = Boolean(task.trim() && selectedSources.length && supportsMock &&
    (mock || (capabilities.data?.llm_modes?.[llmMode] ?? capabilities.data?.real_available)) && !start.isPending)

  if (capabilities.isPending || sources.isPending) return <LoadingState />
  if (capabilities.isError) return <ErrorState error={capabilities.error} onRetry={() => capabilities.refetch()} />
  if (sources.isError) return <ErrorState error={sources.error} onRetry={() => sources.refetch()} />

  return <div className="page-stack builder-page">
    <div className="page-heading"><div><div className="eyebrow">РАБОЧЕЕ ПРОСТРАНСТВО</div><h1>Конструктор конвейера</h1><p>Расскажите, что нужно посчитать. Мы подготовим план, а вы подтвердите правила.</p></div>{run && <div className="heading-statuses"><StatusBadge status={run.status} /><StatusBadge status={verificationState(report?.status)} /></div>}</div>

    <ol className="workflow-guide" aria-label="Как получить результат"><li><span>1</span><div><strong>Опишите задачу</strong><small>Выберите файлы и ожидаемый результат</small></div></li><li><span>2</span><div><strong>Подтвердите правила</strong><small>Проверьте, как понята ваша задача</small></div></li><li><span>3</span><div><strong>Проверьте результат</strong><small>Запустите независимую проверку</small></div></li></ol>

    <section className="composer-card"><div className="composer-head"><div className="composer-icon"><Sparkles size={20} /></div><div><h2>Что нужно сделать с данными?</h2><p>Опишите результат своими словами — начните с одной задачи.</p></div><div className="composer-mode">{mock ? 'Учебный режим' : 'С ИИ-моделью'}</div></div>
      <label className="form-label" htmlFor="provider-mode">Режим проектирования</label><select id="provider-mode" name="provider-mode" className="input" value={providerMode} onChange={event => { setProviderMode(event.target.value as 'mock' | 'real'); setDemoFault('') }}><option value="mock">Учебный режим · выручка и склад</option><option value="real" disabled={!capabilities.data.real_available}>Реальная LLM{!capabilities.data.real_available ? ' (подключите модель)' : ''}</option></select>
      {!mock && <>
        <label className="form-label" htmlFor="llm-mode">Модель для нового запуска</label>
        <select id="llm-mode" name="llm-mode" className="input" value={llmMode} onChange={event => setLlmMode(event.target.value as LlmMode)}>
          {(Object.keys(llmLabels) as LlmMode[]).map(mode => <option key={mode} value={mode}
            disabled={capabilities.data.llm_modes?.[mode] === false}>{llmLabels[mode]}{capabilities.data.llm_modes?.[mode] === false ? ' (не настроено)' : ''}</option>)}
        </select>
        <p className="field-hint">{llmMode === 'qwen' ? 'Все агенты используют локальную Qwen.'
          : llmMode === 'deepseek' ? 'Все агенты используют DeepSeek через настроенный API.'
            : 'Сначала Qwen. При ошибках включается резерв DeepSeek.'}</p>
      </>}
      <label htmlFor="task-text" className="form-label">Описание обработки</label><textarea ref={taskInput} id="task-text" name="task" autoComplete="off" aria-describedby="task-hint" className="task-input" value={task} onChange={event => setTask(event.target.value)} rows={3} placeholder="Например: выведи товары и сколько купили…" /><p className="field-hint" id="task-hint">Пишите обычным языком, без SQL и названий столбцов. Аналитик предложит понятное толкование задачи и спросит, если возможны разные варианты.</p>
      <div className="composer-source-header"><label className="form-label">Источники данных</label><Link to={`/projects/${projectId}/sources`} className="text-link">Управлять <ArrowRight size={14} /></Link></div>
      {sources.data.length ? <div className="source-chips">{sources.data.map(source => <label key={source.id} className={`source-chip ${selectedSources.includes(source.id) ? 'chosen' : ''}`}><input type="checkbox" checked={selectedSources.includes(source.id)} onChange={() => { setDemoFault(''); setSelectedSources(previous => previous.includes(source.id) ? previous.filter(id => id !== source.id) : [...previous, source.id]) }} /><Database size={15} /><span title={source.file}>{source.file}</span>{source.is_demo && <small>ДЕМО</small>}</label>)}</div> : <div className="composer-empty"><Database size={17} /> Добавьте CSV на странице источников.</div>}
      <div className="composer-footer"><div className="composer-options"><label title="Максимальное число попыток исправить найденное нарушение. Каждая попытка проверяется заново."><Settings2 size={15} /> Лимит исправлений <select aria-label="Лимит исправлений" value={repairLimit} onChange={event => setRepairLimit(Number(event.target.value))}>{[0, 1, 2, 3].map(value => <option key={value} value={value}>{value}</option>)}</select></label>{mock && <label title="Добавьте ошибку в учебный план, чтобы посмотреть, как система её обнаружит и исправит.">Учебная ошибка <select aria-label="Учебная ошибка" value={demoFault} onChange={event => setDemoFault(event.target.value)}><option value="">Без ошибки</option>{revenueSources && <option value="missing_filter">Пропущен фильтр</option>}{(revenueSources || stockSources) && <option value="wrong_join">Неверная связь таблиц</option>}{stockSources && <option value="wrong_sign">Неверный знак отгрузки</option>}{stockSources && <option value="wrong_grouping">Неверная группировка</option>}{stockSources && <option value="missing_category">Пропущена категория</option>}</select></label>}</div><button className="button button-primary" aria-busy={start.isPending} disabled={!canStart} onClick={() => start.mutate()}><Play size={16} fill="currentColor" /> {start.isPending ? 'Запускаем…' : 'Начать проектирование'}</button></div>
      {mock && <div className="context-note"><Lightbulb size={16} /><span>Учебный режим работает без ИИ: выберите пример выручки или складских остатков. Расчёты и проверки выполняются на выбранных файлах.</span></div>}
      {!mock && <div className="context-note"><Lightbulb size={16} /><span>Можно запросить выборку столбцов, фильтрацию, соединение таблиц, уникальные строки или SUM, COUNT, AVG по группам. Аналитик покажет условия и состав результата для подтверждения.</span></div>}
      {mock && !supportsMock && <div className="inline-warning">Для произвольной задачи настройте реальную LLM. В учебном режиме доступны примеры выручки и складских остатков.</div>}
      {start.isError && <div className="inline-error" role="alert"><ActionError error={start.error} /></div>}
    </section>

    {run && <section className="surface-card run-strip"><div className="run-strip-top"><div><span className="eyebrow">ТЕКУЩИЙ ЗАПУСК</span><h2>От задачи к проверенному результату</h2><p>{run.mode === 'demo_fixture' ? 'Демонстрационные CSV' : run.mode === 'mock_uploaded' ? 'Загруженные CSV · mock-проектирование' : run.llm_mode ? llmLabels[run.llm_mode] : 'Настроенный LLM-провайдер'} · {new Date(run.created_at).toLocaleString('ru-RU')}</p></div><StatusBadge status={run.status} /></div><div className="agent-strip">{agentNames.map((agent, index) => {
      const events = run.trace.filter(event => event.agent === agent.id)
      const last = events.at(-1)
      const state = run.status === 'running' && run.phase === agent.id ? 'running'
        : !last ? 'idle' : last.event === 'started' ? 'running'
          : last.event === 'failed' ? 'failed' : 'done'
      return <div className={`agent-step agent-step-${state}`} key={agent.id}><span className="agent-step-number">{agent.number}</span><span>{agent.label}</span>{state === 'done' ? <Check size={15} /> : state === 'running' ? <span className="step-pulse" /> : null}{index < agentNames.length - 1 && <ChevronRight size={16} className="agent-step-arrow" />}</div>
    })}</div></section>}
    {run?.mode === 'llm' && run.demo_fault === 'misplaced_paid_filter' &&
      <div className="inline-warning">Учебный повтор: исходная спецификация построена реальной моделью в ранее подтверждённом запуске. Фильтр оплаченных заказов находится после JOIN. Ошибка воспроизведена детерминированной проверкой; нажмите «Автоматически исправить», чтобы вызвать локальный Verification Agent. Исходный запуск сохранён отдельно.</div>}

    {run?.status === 'awaiting_confirmation' && run.requirements && <section className="confirm-card"><div className="confirm-heading"><div className="confirm-icon"><CircleAlert size={22} /></div><div><h2>Подтвердите требования</h2><p>Проектировщик начнёт работу только после вашего подтверждения.</p></div></div><div className="requirement-list">{run.requirements.requirements.map(item => <div className="requirement-row" key={item.id}><span className="requirement-check"><Check size={14} /></span><div><strong>{item.text}</strong><small>Основание: «{item.evidence}»</small></div></div>)}</div>{review && <fieldset className="detail-group">
      <legend>Независимая проверка</legend>
      <p>{review.applicability}</p>
      {review.rules.some(rule => rule.description) && <p><strong>Как аналитик понял задачу</strong><br />Проверьте правила ниже. Если смысл другой, уточните исходный запрос перед новым анализом.</p>}
      {review.rules.map(rule => <div className="requirement-row" key={`${rule.kind}:${rule.expression}`}><div>
        <strong>{{ filter: 'Фильтр', join: 'Связь таблиц', formula: 'Формула', group: 'Группировка', select: 'Выходные столбцы', distinct: 'Повторы' }[rule.kind]} · {rule.description || rule.expression}</strong>
        {rule.description && <details><summary>Технические параметры</summary><code>{rule.expression}</code></details>}
        {rule.requirement_ids.map(id => <small key={id}>«{run.requirements?.requirements.find(r => r.id === id)?.evidence}»</small>)}
        {rule.kind === 'join' && !rule.requirement_ids.length && <small>Основание — ключи в схемах выбранных источников.</small>}
      </div></div>)}
      {review.gaps.map(gap => <p key={gap}>{gap}</p>)}
      {!review.gaps.length && <label><input type="radio" name="contract-decision" checked={currentChoice?.accept === true}
        onChange={() => setChoice({ revision: review.revision, accept: true })} /> Подтверждаю параметры контракта</label>}
      <label><input type="radio" name="contract-decision" checked={currentChoice?.accept === false}
        onChange={() => setChoice({ revision: review.revision, accept: false })} /> Продолжить без подтверждённого контракта</label>
    </fieldset>}<div className="confirm-actions"><span>{taskEdited ? 'Запрос изменён. Запустите новый анализ кнопкой «Начать проектирование» выше.' : 'Проверьте смысл извлечённых правил перед продолжением.'}</span><button className="button button-secondary" onClick={() => { setChoice(null); taskInput.current?.focus(); taskInput.current?.scrollIntoView?.({ behavior: 'smooth', block: 'center' }) }}>Уточнить исходный запрос</button><button className="button button-primary" onClick={() => confirm.mutate()} disabled={!currentChoice || taskEdited || confirm.isPending}>{confirm.isPending ? 'Продолжаем…' : 'Подтвердить и построить DAG'} <ArrowRight size={16} /></button></div>{confirm.isError && <div className="inline-error" role="alert"><ActionError error={confirm.error} /></div>}</section>}

    {review?.decision && <p>Контракт {review.decision.accept ? 'подтверждён' : 'отклонён'} для версии требований <code>{review.revision.slice(0, 12)}</code>.</p>}
    {review?.binding_error && <div className="inline-warning">{review.binding_error}</div>}
      {run?.status === 'verification_incomplete' && review?.binding_error && !review.gaps.length && review.decision?.accept &&
        <button className="button button-primary" aria-busy={verify.isPending} disabled={verify.isPending} onClick={() => verify.mutate()}>Запустить проверку</button>}

    {run && ['needs_clarification', 'verification_incomplete'].includes(run.status) && run.pause && <ClarificationForm key={run.pause.id}
      pause={run.pause} task={task} originalTask={run.task_text} runId={run.id} version={version} onSuccess={refreshRun} />}
    {!!run?.requirements?.clarification_answers?.length && <section className="surface-card">
      <h2>Уточнения к задаче</h2>{run.requirements.clarification_answers.map((item, index) =>
        <div className="clarification-row" key={`${index}:${item.question_id}`}><strong>{item.question}</strong><p>Ваш ответ: {item.answer}</p></div>)}
    </section>}
    {detail?.prior_branches?.map((branch, index) => <details key={index} className="surface-card">
      <summary>Предыдущая версия требований · {index + 1}</summary><p>{branch.requirements?.original_text}</p>
      {branch.attempts.map(item => <p key={item.attempt}>DAG v{item.version} · {item.report?.status ?? item.status}
        {item.counterexamples.map(c => ` · ${c.check_id}`)}</p>)}
    </details>)}
    {run?.status === 'ready_for_verification' && <section className="confirm-card"><div className="confirm-heading"><div className="confirm-icon"><Check size={22} /></div><div><h2>Спецификация и SQL готовы</h2><p>План ещё не проверен. Посмотрите план обработки и запустите независимую проверку.</p></div></div><div className="confirm-actions"><span>Контракты и источник их подтверждения доступны в центре проверок после запуска.</span><button className="button button-primary" aria-busy={verify.isPending} disabled={verify.isPending} onClick={() => verify.mutate()}>{verify.isPending ? 'Запускаем…' : 'Запустить проверку'}</button></div>{verify.isError && <div className="inline-error" role="alert"><ActionError error={verify.error} /></div>}</section>}
    {run?.status === 'verification_failed' && <section className="confirm-card"><div className="confirm-heading"><div className="confirm-icon"><CircleAlert size={22} /></div><div><h2>Результат требует исправления</h2><p>Посмотрите, какое правило нарушено, или запустите исправление. После него система проверит результат заново.</p></div></div><div className="confirm-actions"><Link className="button button-secondary" to={`/projects/${projectId}/verification?run=${workspace.runId}`}>Посмотреть нарушения</Link><button className="button button-primary" aria-busy={repair.isPending} disabled={repair.isPending || run.max_repair_attempts === 0} onClick={() => { if (window.confirm(`Запустить до ${run.max_repair_attempts} типизированных попыток исправления? Требования и контракты сохраняются.`)) repair.mutate() }}>{repair.isPending ? 'Исправляем…' : 'Автоматически исправить'}</button></div>{repair.isError && <div className="inline-error" role="alert"><ActionError error={repair.error} /></div>}</section>}
    {run && ['queued', 'running'].includes(run.status) && <div><button className="button button-secondary" aria-busy={cancel.isPending} disabled={cancel.isPending} onClick={() => { if (window.confirm('Отменить текущую операцию? Уже запущенный вызов модели может завершиться в фоне.')) cancel.mutate() }}>Отменить операцию</button>{cancel.isError && <div className="inline-error" role="alert"><ActionError error={cancel.error} /></div>}</div>}
    {run?.status === 'cancelled' && <div className="inline-warning">Операция отменена. Сохранённые ранее результаты доступны в истории проекта.</div>}
    {run?.can_resume && <section className="confirm-card"><h2>Операция прервана</h2>
      <p>Последняя контрольная точка сохранена. Доступно исправлений: {run.remaining_budget?.repairs}.
        Осталось вызовов модели: {run.remaining_budget?.requests ?? '—'}.</p>
      <button className="button button-primary" aria-busy={resume.isPending} disabled={resume.isPending} onClick={() => resume.mutate()}>Продолжить с контрольной точки</button>
      {resume.isError && <p role="alert">{resume.error.message}</p>}</section>}
    {run?.status === 'failed' && !run.can_resume && <div className="inline-error" role="alert">
      <p>{run.failure_kind === 'model_error' ? 'Ошибка модели: ' : run.failure_kind === 'response_error' ? 'Некорректный ответ модели: ' : run.failure_kind === 'pipeline_error' ? 'Ошибка конвейера: ' : ''}{run.error || run.errors.map(error => error.message).join('; ') || 'Запуск завершился ошибкой.'}</p>
      {run.errors.map((error, errorIndex) => error.details?.length ? <ul key={errorIndex}>
        {error.details.map((item, index) => <li key={index}><code>{item.location || error.agent}</code> — {item.message}</li>)}
      </ul> : null)}
    </div>}

    <div className="builder-graph-grid"><section className="surface-card graph-panel"><div className="section-header"><div><div className="eyebrow">ПАЙПЛАЙН</div><h2>Граф операций</h2><p>Выберите узел, чтобы увидеть схему и SQL этапа.</p></div>{spec && <div className="mini-stat">{spec.operations.length} операций</div>}</div>{spec ? <PipelineGraph spec={spec} report={report} selectedNode={selectedNode} onSelect={setSelectedNode} /> : <EmptyState icon={<Workflow size={29} />} title="Граф появится после проектирования" text="Пока можно загрузить данные и описать цель обработки." />}</section>
      <section className="surface-card node-panel"><div className="section-header"><div><div className="eyebrow">ВЫБРАННЫЙ ШАГ</div><h2>Детали узла</h2></div></div>{selectedOperation || selectedSource ? <><div className="node-detail-head"><div className="node-detail-icon"><GitBranch size={19} /></div><div><strong>{selectedNode}</strong><span>{selectedOperation?.kind || 'CSV источник'}</span></div></div><div className="detail-group"><span>Входы</span><strong>{selectedOperation?.inputs.join(', ') || 'Исходный CSV'}</strong></div><div className="detail-group"><span title="Столбцы, которые определяют одну строку результата.">Что определяет строку</span><strong>{(selectedOperation?.output_schema.grain || selectedSource?.input_schema.grain || []).join(', ') || 'Не объявлено'}</strong></div><div className="detail-group"><span>Выходная схема</span><div className="detail-columns">{(selectedOperation?.output_schema.columns || selectedSource?.input_schema.columns || []).map(column => <div key={column.name}><code>{column.name}</code><span>{column.type}{column.nullable ? ' · NULL' : ''}</span></div>)}</div></div>{stageSql && <div className="detail-group"><span>SQL этапа</span><pre className="sql-snippet">{stageSql}</pre></div>}{report?.checks.filter(check => check.task_ids.includes(selectedNode || '') && check.status === 'violation').map(check => <Link key={check.id} to={`/projects/${projectId}/verification?run=${workspace.runId}`} className="node-issue"><CircleAlert size={15} />{check.detail}<ArrowRight size={13} /></Link>)}</> : <EmptyState icon={<LayersIcon />} title="Узел не выбран" text="Нажмите на операцию в графе, чтобы открыть детали." />}</section></div>

    {attempt?.developer.sql && <details className="surface-card sql-preview"><summary>Посмотреть сгенерированный SQL</summary><div className="section-header"><div><div className="eyebrow">АРТЕФАКТ</div><h2>Сгенерированный SQL</h2><p>Собран детерминированным компилятором из PipelineSpec.</p></div><Link className="text-link" to={`/projects/${projectId}/results?run=${workspace.runId}`}>Открыть результат <ArrowRight size={15} /></Link></div><pre className="sql-block">{attempt.developer.sql}</pre><div className="sql-footer"><Code2 size={15} /> Только разрешённые операции · DuckDB SQL</div></details>}
  </div>
}

function LayersIcon() { return <Activity size={27} /> }

function ClarificationForm({ pause, task, originalTask, runId, version, onSuccess }: {
  pause: RunPause; task: string; originalTask: string; runId: string; version?: number; onSuccess: () => void
}) {
  const [answers, setAnswers] = useState<Record<string, string>>({})
  const [changeRules, setChangeRules] = useState(false)
  const [revision, setRevision] = useState(task)
  const analyst = pause.role === 'analyst'
  const editedAbove = analyst && task.trim() !== originalTask.trim()
  const revise = editedAbove || changeRules
  const revisedTask = (editedAbove ? task : revision).trim()
  const ready = revise ? !!revisedTask : pause.questions.every(q => answers[q.id]?.trim())
  const send = useMutation({ mutationFn: (reply: ClarificationReply) => api.clarifyRun(runId, reply, version), onSuccess })
  const role = { analyst: 'Аналитик', architect: 'Архитектор', developer: 'Разработчик', verifier: 'Верификатор', orchestrator: 'Оркестратор' }[pause.role]
  const stage = { analysis: 'анализ требований', design: 'проектирование', compile: 'компиляция', verify: 'проверка', repair: 'исправление' }[pause.return_stage]
  return <section className="confirm-card">
    <div className="confirm-heading"><div className="confirm-icon"><CircleAlert size={22} /></div>
      <div><h2>Нужны уточнения</h2><p>{role} · {stage} · требования {pause.requirements_revision.slice(0, 12)}
        {pause.specification_version !== null && ` · DAG v${pause.specification_version}`}</p></div></div>
    {pause.questions.map(q => <div className="clarification-row" key={q.id}>
      <strong>{q.question}</strong><small>{q.reason}</small>
      {!revise && <textarea aria-label={q.question} maxLength={2000} value={answers[q.id] || ''}
        onChange={event => setAnswers({ ...answers, [q.id]: event.target.value })} />}
    </div>)}
    {analyst && <p>{editedAbove ? 'Отправится изменённое описание задачи выше.' : 'Ответьте прямо под вопросом. Исходный запрос сохраняется; переписывать его не нужно.'}</p>}
    <label><input type="checkbox" checked={changeRules} onChange={event => setChangeRules(event.target.checked)} />
      {analyst ? 'Переписать всё задание' : 'Ответ меняет бизнес-правило'}</label>
    {changeRules && <label>Новое полное задание<textarea maxLength={2000} value={revision}
      onChange={event => setRevision(event.target.value)} /><small>Аналитик подготовит новую версию для подтверждения. Предыдущая версия сохранится в истории.</small></label>}
    <div className="confirm-actions"><button className="button button-primary" disabled={!ready || send.isPending}
      onClick={() => send.mutate(revise ? { pause_id: pause.id, revised_task: revisedTask }
        : { pause_id: pause.id, answers })}>{send.isPending ? 'Продолжаем…' : 'Продолжить с уточнением'}</button></div>
    {send.isError && <div role="alert" className="inline-error"><ActionError error={send.error} /></div>}
  </section>
}
