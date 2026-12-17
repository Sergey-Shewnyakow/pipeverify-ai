import { Activity, ArrowRight, BrainCircuit, CircleHelp, Code2, GitBranch, ShieldCheck } from 'lucide-react'
import { Link, useParams } from 'react-router-dom'
import { EmptyState, ErrorState, LoadingState } from '../components/PageState'
import { StatusBadge } from '../components/StatusBadge'
import type { AgentActivityEvent, TraceEvent } from '../types'
import { useWorkspaceRun } from '../useWorkspace'

const agents = [
  { id: 'analyst', name: 'Аналитик задач', description: 'Извлекает требования и обнаруживает неоднозначности.', icon: BrainCircuit },
  { id: 'architect', name: 'Проектировщик', description: 'Составляет план обработки по подтверждённым правилам.', icon: GitBranch },
  { id: 'developer', name: 'Разработчик', description: 'Помогает подготовить преобразования для компилятора SQL.', icon: Code2 },
  { id: 'verifier', name: 'Помощник по исправлениям', description: 'Анализирует нарушения и предлагает ограниченные исправления.', icon: ShieldCheck },
] as const

type TimelineEvent = Pick<AgentActivityEvent, 'agent' | 'event' | 'detail'> &
  Partial<Pick<AgentActivityEvent, 'occurred_at' | 'model' | 'duration_ms' | 'input_tokens' | 'output_tokens' | 'cost_usd' | 'error_code'>> & { id: number }

function timeline(activity: AgentActivityEvent[] | undefined, trace: TraceEvent[] | undefined): TimelineEvent[] {
  if (activity?.length) return activity
  return (trace || []).map(item => ({ ...item, id: item.sequence }))
}

function agentLabel(id: string) { return agents.find(agent => agent.id === id)?.name || 'Оркестратор' }

function eventTime(value?: string) {
  return value ? new Date(value).toLocaleString('ru-RU') : 'Время не записано'
}

function callCount(events: TimelineEvent[]) {
  return events.filter(item => item.event === 'model_call_completed' || item.event === 'model_call_failed')
}

export default function Agents() {
  const { projectId = '' } = useParams()
  const workspace = useWorkspaceRun(projectId)
  const run = workspace.run.data
  const detail = workspace.detail.data
  const events = timeline(workspace.activity.data, run?.trace)

  return <div className="page-stack">
    <div className="page-heading">
      <div><div className="eyebrow">ОРКЕСТРАЦИЯ</div><h1>Активность агентов</h1>
        <p>События, ошибки, запросы модели и проверенные артефакты каждого запуска.</p></div>
      {run && <StatusBadge status={run.status} />}
      {workspace.runId && <Link className="button button-secondary" to={`/projects/${projectId}/llm?run=${workspace.runId}`}>Запросы и ответы LLM</Link>}
    </div>
    {workspace.run.isError ? <ErrorState error={workspace.run.error} onRetry={() => workspace.run.refetch()} />
      : !workspace.runId ? <EmptyState icon={<Activity size={29} />} title="Агенты ещё не запускались"
        text="Создайте задачу в конструкторе, чтобы увидеть историю работы."
        action={<Link to={`/projects/${projectId}/builder`} className="button button-primary">Открыть конструктор</Link>} />
        : workspace.run.isPending ? <LoadingState /> : <>
          <div className="agents-grid">{agents.map((agent, index) => {
            const agentEvents = events.filter(item => item.agent === agent.id)
            const metrics = detail?.metrics.filter(item => item.agent === agent.id) || []
            const calls = callCount(agentEvents)
            const latest = agentEvents.at(-1)
            const status = run?.status === 'running' && run.phase === agent.id ? 'running'
              : !latest ? 'not_executed'
                : agent.id === 'verifier' && run?.status === 'needs_clarification' ? 'inconclusive'
                : latest.event === 'started' || latest.event === 'model_call_started' ? 'running'
                  : latest.event === 'failed' || latest.event === 'model_call_failed' ? 'failed' : 'passed'
            const requests = metrics.length ? metrics.reduce((sum, item) => sum + item.requests, 0) : calls.length
            const errors = metrics.length ? metrics.reduce((sum, item) => sum + item.errors, 0)
              : calls.filter(item => item.error_code).length
            const duration = metrics.length ? metrics.reduce((sum, item) => sum + item.duration_ms, 0)
              : calls.reduce((sum, item) => sum + (item.duration_ms || 0), 0)
            const inputTokens = metrics.length ? metrics.reduce((sum, item) => sum + item.input_tokens, 0)
              : calls.reduce((sum, item) => sum + (item.input_tokens || 0), 0)
            const outputTokens = metrics.length ? metrics.reduce((sum, item) => sum + item.output_tokens, 0)
              : calls.reduce((sum, item) => sum + (item.output_tokens || 0), 0)
            const Icon = agent.icon
            return <div className="agent-card" key={agent.id}>
              <div className="agent-card-top"><span className="agent-index">0{index + 1}</span><StatusBadge status={status} /></div>
              <div className="agent-card-icon"><Icon size={21} /></div>
              <h2>{agent.name}</h2><p>{agent.description}</p>
              <div className="agent-card-metrics">
                <span>{calls.length || metrics.length ? `${duration.toFixed(0)} мс` : '—'}<small>Время</small></span>
                <span>{requests}<small>Запросы</small></span><span>{errors}<small>Ошибки</small></span>
                <span>{calls.length || metrics.length ? `${inputTokens}/${outputTokens}` : '—'}<small>Токены вход/выход</small></span>
              </div>
            </div>
          })}</div>
          <section className="surface-card agent-outputs">
            <div className="section-header"><div><div className="eyebrow">АРТЕФАКТЫ</div>
              <h2>Что передали агенты</h2><p>Структурированные ответы и предложения модели. Итоговый статус определяет независимый движок проверки.</p></div></div>
            <div className="agent-output-grid">
              <div><strong>1. Требования</strong>
                {run?.requirements?.requirements.length ? run.requirements.requirements.map(item =>
                  <p key={item.id}><code>{item.id}</code> — {item.text}<small>Основание: «{item.evidence}»</small></p>)
                  : <p>Ожидается результат анализа.</p>}
              </div>
              <div><strong>2. Архитектура</strong>
                {detail?.architecture?.decisions.length ? detail.architecture.decisions.map((item, index) =>
                  <p key={index}>{item.decision}<small>{item.rationale}</small></p>)
                  : <p>Решения появятся после подтверждения требований.</p>}
              </div>
              <div><strong>3. Преобразования</strong><p>{detail?.attempts.at(-1)?.developer.sql
                ? <>SQL собран из проверенного PipelineSpec. <Link to={`/projects/${projectId}/results?run=${workspace.runId}`}>Открыть SQL</Link></>
                : 'Компиляция ещё не выполнена.'}</p></div>
              <div><strong>4. Диагностика</strong>
                {detail?.attempts.some(item => item.repair) ? detail.attempts.filter(item => item.repair).map((item, index) =>
                  <p key={index}>Предложение модели: {item.repair?.explanation}<small>Проверка: {item.repair?.based_on_check_id}</small></p>)
                  : <p>Агент вызывается при обнаруженном нарушении.</p>}
              </div>
            </div>
          </section>
          <div className="activity-columns">
            <section className="surface-card">
              <div className="section-header"><div><div className="eyebrow">ИСТОРИЯ</div><h2>События запуска</h2>
                <p>Здесь показана лента событий. Отправленные сообщения и ответы доступны на странице «Запросы и ответы LLM».</p>
              </div></div>
              {events.length ? <div className="event-timeline">{events.map(item => <div className="event-item" key={item.id}>
                <span className="event-marker" /><div className="event-body">
                  <div><strong>{agentLabel(item.agent)}</strong><span>{eventTime(item.occurred_at)}</span></div>
                  <p>{item.event} · {item.detail}</p>
                  {(item.model || item.error_code) && <p className="event-metadata">
                    {item.model && <>Модель: {item.model}</>}
                    {item.duration_ms != null && <> · {item.duration_ms.toFixed(0)} мс</>}
                    {item.input_tokens != null && <> · вход: {item.input_tokens}</>}
                    {item.output_tokens != null && <> · выход: {item.output_tokens}</>}
                    {item.cost_usd != null && <> · оценка: ${item.cost_usd}</>}
                    {item.error_code && <> · ошибка: {item.error_code}</>}
                  </p>}
                </div>
              </div>)}</div> : <EmptyState icon={<Activity size={23} />} title="Событий пока нет"
                text="История появится по мере выполнения запуска." />}
            </section>
            <section className="surface-card"><div className="section-header"><div><div className="eyebrow">ДИАГНОСТИКА</div>
              <h2>Попытки и решения</h2></div></div>
              {detail?.attempts.length ? <div className="repair-list">{detail.attempts.map((attempt, index) =>
                <div className="repair-item" key={index}><div><strong>Попытка {index + 1} · версия {attempt.version}</strong>
                  <StatusBadge status={attempt.status === 'compiled' ? 'not_tested' : attempt.status === 'incomplete' ? 'inconclusive'
                    : attempt.status === 'passed' ? 'passed' : attempt.status === 'violation' ? 'violation' : 'failed'} /></div>
                  <p>{attempt.repair?.explanation || (attempt.status === 'passed' ? 'Детерминированные проверки пройдены.'
                    : attempt.status === 'compiled' ? 'SQL сформирован; проверка ещё не запускалась.'
                      : 'Проверка завершена; изучите отчёт.')}</p>
                  {attempt.repair && <code>Основание: {attempt.repair.based_on_check_id}</code>}
                </div>)}</div> : <EmptyState icon={<CircleHelp size={23} />} title="Попыток пока нет"
                  text="После подтверждения требований здесь появятся результаты проверок." />}
              {detail?.errors.length ? <div className="inline-error" role="alert">{detail.errors.map(error => error.message).join('; ')}</div> : null}
              <Link to={`/projects/${projectId}/verification?run=${workspace.runId}`} className="text-link activity-link">
                Открыть отчёт проверок <ArrowRight size={15} /></Link>
            </section>
          </div>
          {workspace.activity.isError && <ErrorState error={workspace.activity.error} onRetry={() => workspace.activity.refetch()} />}
          {workspace.detail.isError && <ErrorState error={workspace.detail.error} onRetry={() => workspace.detail.refetch()} />}
        </>}
  </div>
}
