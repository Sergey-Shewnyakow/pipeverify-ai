import { Activity, ArrowRight, BrainCircuit, CircleHelp, Code2, GitBranch, ShieldCheck } from 'lucide-react'
import { Link, useParams } from 'react-router-dom'
import { EmptyState, ErrorState, LoadingState } from '../components/PageState'
import { StatusBadge } from '../components/StatusBadge'
import { useWorkspaceRun } from '../useWorkspace'

const agents = [
  { id: 'analyst', name: 'Requirements Analyst', description: 'Извлекает требования и обнаруживает неоднозначности.', icon: BrainCircuit },
  { id: 'architect', name: 'Pipeline Architect', description: 'Строит типизированную спецификацию DAG.', icon: GitBranch },
  { id: 'developer', name: 'Pipeline Developer', description: 'Компилирует разрешённые операции в SQL.', icon: Code2 },
  { id: 'verifier', name: 'Verification Agent', description: 'Анализирует нарушения и предлагает ограниченные исправления.', icon: ShieldCheck },
]

export default function Agents() {
  const { projectId = '' } = useParams()
  const workspace = useWorkspaceRun(projectId)
  const run = workspace.run.data
  const detail = workspace.detail.data
  return <div className="page-stack"><div className="page-heading"><div><div className="eyebrow">ОРКЕСТРАЦИЯ</div><h1>Активность агентов</h1><p>Структурированные события, ошибки и измерения работы каждой роли.</p></div>{run && <StatusBadge status={run.status} />}</div>
    {workspace.run.isError ? <ErrorState error={workspace.run.error} onRetry={() => workspace.run.refetch()} /> : !workspace.runId ? <EmptyState icon={<Activity size={29} />} title="Агенты ещё не запускались" text="Создайте задачу в конструкторе, чтобы увидеть историю работы." action={<Link to={`/projects/${projectId}/builder`} className="button button-primary">Открыть конструктор</Link>} /> : workspace.run.isPending ? <LoadingState /> : <>
      <div className="agents-grid">{agents.map((agent, index) => {
        const events = run?.trace.filter(event => event.agent === agent.id) || []
        const metrics = detail?.metrics.filter(item => item.agent === agent.id) || []
        const latest = events.at(-1)
        const status = run?.status === 'running' && run.phase === agent.id ? 'running'
          : !latest ? 'not_executed' : latest.event === 'started' ? 'running'
            : latest.event === 'failed' ? 'failed' : 'passed'
        const Icon = agent.icon
        return <div className="agent-card" key={agent.id}><div className="agent-card-top"><span className="agent-index">0{index + 1}</span><StatusBadge status={status} /></div><div className="agent-card-icon"><Icon size={21} /></div><h2>{agent.name}</h2><p>{agent.description}</p><div className="agent-card-metrics"><span>{metrics.length ? `${metrics.reduce((sum, metric) => sum + metric.duration_ms, 0).toFixed(0)} мс` : '—'}<small>Время</small></span><span>{metrics.reduce((sum, metric) => sum + metric.requests, 0)}<small>Запросы</small></span><span>{metrics.reduce((sum, metric) => sum + metric.errors, 0)}<small>Ошибки</small></span></div></div>
      })}</div>
      <div className="activity-columns"><section className="surface-card"><div className="section-header"><div><div className="eyebrow">ИСТОРИЯ</div><h2>События запуска</h2><p>Скрытые рассуждения модели не записываются.</p></div></div>{run?.trace.length ? <div className="event-timeline">{run.trace.map(event => <div className="event-item" key={event.sequence}><span className="event-marker" /><div className="event-body"><div><strong>{agentLabel(event.agent)}</strong><span>#{String(event.sequence).padStart(2, '0')}</span></div><p>{event.event} · {event.detail}</p></div></div>)}</div> : <EmptyState icon={<Activity size={23} />} title="Событий пока нет" text="История появится по мере выполнения запуска." />}</section><section className="surface-card"><div className="section-header"><div><div className="eyebrow">ДИАГНОСТИКА</div><h2>Попытки и решения</h2></div></div>{detail?.attempts.length ? <div className="repair-list">{detail.attempts.map((attempt, index) => <div className="repair-item" key={index}><div><strong>Попытка {index + 1} · версия {attempt.version}</strong><StatusBadge status={attempt.status === 'compiled' ? 'not_tested' : attempt.status === 'incomplete' ? 'inconclusive' : attempt.status === 'passed' ? 'passed' : attempt.status === 'violation' ? 'violation' : 'failed'} /></div><p>{attempt.repair?.explanation || (attempt.status === 'passed' ? 'Детерминированные проверки пройдены.' : attempt.status === 'compiled' ? 'SQL сформирован; проверка ещё не запускалась.' : 'Проверка завершена; изучите отчёт.')}</p>{attempt.repair && <code>Основание: {attempt.repair.based_on_check_id}</code>}</div>)}</div> : <EmptyState icon={<CircleHelp size={23} />} title="Попыток пока нет" text="После подтверждения требований здесь появятся результаты проверок." />}{detail?.errors.length ? <div className="inline-error" role="alert">{detail.errors.map(error => error.message).join('; ')}</div> : null}<Link to={`/projects/${projectId}/verification?run=${workspace.runId}`} className="text-link activity-link">Открыть отчёт проверок <ArrowRight size={15} /></Link></section></div>
      {workspace.detail.isError && <ErrorState error={workspace.detail.error} onRetry={() => workspace.detail.refetch()} />}
    </>}
  </div>
}

function agentLabel(id: string) { return agents.find(agent => agent.id === id)?.name || 'Оркестратор' }
