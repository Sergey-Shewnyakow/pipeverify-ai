import { AlertTriangle, ArrowRight, CheckCircle2, ChevronRight, CircleDashed, ListChecks, ShieldCheck } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useParams } from 'react-router-dom'
import { EmptyState, ErrorState, LoadingState } from '../components/PageState'
import { StatusBadge, verificationState } from '../components/StatusBadge'
import type { VerificationCheck } from '../types'
import { api } from '../api'
import { useWorkspaceRun } from '../useWorkspace'

type Filter = 'all' | 'local' | 'cross_stage' | 'metamorphic' | 'other'

export default function Verification() {
  const { projectId = '' } = useParams()
  const workspace = useWorkspaceRun(projectId)
  const detail = workspace.detail.data
  const [showStock, setShowStock] = useState(false)
  const stock = useQuery({ queryKey: ['stock-demo'], queryFn: api.stockDemo, enabled: showStock })
  const [attemptIndex, setAttemptIndex] = useState(0)
  const [filter, setFilter] = useState<Filter>('all')
  const [selectedCheck, setSelectedCheck] = useState<string | null>(null)
  useEffect(() => { if (detail?.attempts.length) setAttemptIndex(detail.attempts.length - 1) }, [detail?.attempts.length])
  const attempt = detail?.attempts[attemptIndex]
  const report = showStock ? stock.data?.report : attempt?.report
  const spec = showStock ? stock.data?.specification : detail?.versions.find(version => version.version === attempt?.version)?.specification
  const contracts = useMemo(() => new Map(spec?.contracts.map(contract => [contract.id, contract]) || []), [spec])
  const groupOf = (check: VerificationCheck): Filter => {
    if (check.kind === 'local_contract') return 'local'
    const scope = check.contract_id ? contracts.get(check.contract_id)?.scope : null
    return scope === 'cross_stage' ? 'cross_stage' : scope === 'metamorphic' ? 'metamorphic' : 'other'
  }
  const checks = report?.checks.filter(check => filter === 'all' || groupOf(check) === filter) || []
  const chosen = checks.find(check => check.id === selectedCheck)
    || checks.find(check => check.status === 'violation' || check.status === 'infrastructure_error')
    || checks.find(check => check.kind === 'coverage' && check.status !== 'passed')
    || checks[0]
  const counts = report ? {
    passed: report.checks.filter(check => check.status === 'passed').length,
    violation: report.checks.filter(check => check.status === 'violation').length,
    skipped: report.checks.filter(check => check.status === 'not_executed' || check.status === 'not_applicable').length,
    error: report.checks.filter(check => check.status === 'infrastructure_error').length,
  } : null

  return <div className="page-stack">
    <div className="page-heading"><div><div className="eyebrow">КАЧЕСТВО ДАННЫХ</div><h1>Центр проверок</h1><p>Вердикт выносит движок проверки по результатам выполнения DAG.</p></div><button className="button button-secondary" onClick={() => { setShowStock(value => !value); setSelectedCheck(null) }}>{showStock ? 'Вернуться к запуску' : 'Показать складской пример'}</button><StatusBadge status={verificationState(report?.status)} /></div>
    {showStock && <p>Складской пример: детерминированный запуск на CSV из репозитория, без ИИ-агентов.</p>}
    {showStock && stock.isPending ? <LoadingState label="Выполняется проверка складского примера…" /> : showStock && stock.isError ? <ErrorState error={stock.error} onRetry={() => stock.refetch()} /> : !showStock && workspace.run.isError ? <ErrorState error={workspace.run.error} onRetry={() => workspace.run.refetch()} /> : !showStock && !workspace.runId ? <EmptyState icon={<ShieldCheck size={29} />} title="Проверок пока нет" text="Создайте конвейер в конструкторе, чтобы увидеть независимый отчёт." action={<Link to={`/projects/${projectId}/builder`} className="button button-primary">Перейти в конструктор</Link>} /> : !showStock && (workspace.run.isPending || (workspace.run.data && ['queued', 'running'].includes(workspace.run.data.status))) ? <LoadingState label="Агенты и верификатор выполняют задачу…" /> : !showStock && workspace.detail.isError ? <ErrorState error={workspace.detail.error} onRetry={() => workspace.detail.refetch()} /> : !report ? <EmptyState icon={<CircleDashed size={29} />} title="Отчёт пока не создан" text="Анализ требований ещё не дошёл до проверки конвейера." action={<Link to={`/projects/${projectId}/builder?run=${workspace.runId}`} className="button button-secondary">Открыть конструктор</Link>} /> : <>
      {!showStock && detail?.repair_outcome && <p>Итог исправления: {({ success: 'успешно проверено', partial: 'частично исправлено, проверка не пройдена', unrepairable: 'не исправлено', needs_clarification: 'нужно уточнение пользователя' })[detail.repair_outcome]}.</p>}
      <div className="verification-metrics"><div className="verification-metric"><CheckCircle2 size={21} /><div><strong>{counts?.passed}</strong><span>Пройдено</span></div></div><div className="verification-metric metric-fail"><AlertTriangle size={21} /><div><strong>{counts?.violation}</strong><span>Нарушений</span></div></div><div className="verification-metric"><CircleDashed size={21} /><div><strong>{counts?.skipped}</strong><span>Пропущено</span></div></div><div className="verification-metric"><ListChecks size={21} /><div><strong>{counts?.error}</strong><span>Ошибок среды</span></div></div></div>
      {!showStock && detail && detail.attempts.length > 1 && <section className="surface-card"><div className="section-header"><div><h2>История попыток</h2><p>Выберите версию, чтобы сравнить нарушения до и после исправления.</p></div></div><div className="attempt-track">{detail.attempts.map((item, index) => <button key={index} className={`attempt-card ${index === attemptIndex ? 'active' : ''}`} aria-pressed={index === attemptIndex} onClick={() => { setAttemptIndex(index); setSelectedCheck(null) }}><span className="attempt-number">ПОПЫТКА {index + 1}</span><strong>Версия {item.version}</strong><StatusBadge status={item.status === 'passed' ? 'passed' : item.status === 'violation' ? 'violation' : 'not_executed'} /></button>)}</div></section>}
      {!showStock && attempt?.repair && <p><strong>Рекомендация агента-верификатора</strong> · {attempt.repair.explanation}</p>}
      <div className="verification-grid"><section className="surface-card check-list-panel"><div className="section-header"><div><div className="eyebrow">РЕЗУЛЬТАТЫ</div><h2>Проверки <span className="heading-count">{checks.length}</span></h2></div></div><div className="filter-row">{([['all', 'Все'], ['local', 'Локальные'], ['cross_stage', 'Сквозные'], ['metamorphic', 'Метаморфные'], ['other', 'Структура']] as const).map(([key, label]) => <button key={key} className={`filter-pill ${filter === key ? 'active' : ''}`} aria-pressed={filter === key} title={({ all: 'Все проверки', local: 'Правила отдельного шага обработки', cross_stage: 'Согласованность между несколькими шагами', metamorphic: 'Как меняется результат при контролируемом изменении данных', other: 'Проверка структуры плана и столбцов' })[key]} onClick={() => { setFilter(key); setSelectedCheck(null) }}>{label}</button>)}</div><div className="check-list">{checks.map(check => <button key={check.id} className={`check-row ${chosen?.id === check.id ? 'selected' : ''}`} onClick={() => setSelectedCheck(check.id)}><StatusBadge status={check.status} compact /><div><strong title={check.id}>{check.id}</strong><span>{check.detail}</span></div><ChevronRight size={15} /></button>)}{!checks.length && <div className="side-empty">Проверок этого типа нет.</div>}</div></section>
        <section className="surface-card check-detail-panel"><div className="section-header"><div><div className="eyebrow">ДИАГНОСТИКА</div><h2>Детали проверки</h2></div></div>{chosen?.kind === 'coverage' ? <CoverageDetails check={chosen} requirements={spec?.requirements || []} /> : chosen ? <><div className="check-detail-title"><StatusBadge status={chosen.status} /><h3>{chosen.id}</h3></div><p className="check-explanation">{chosen.detail}</p><div className="detail-group"><span>Тип</span><strong>{groupLabel(groupOf(chosen))}</strong></div><div className="detail-group"><span>Контракт</span><strong>{chosen.contract_id || 'Структурная проверка'}</strong></div>{chosen.contract_id && contracts.get(chosen.contract_id) && <><div className="detail-group"><span>Происхождение</span><strong>{contracts.get(chosen.contract_id)?.provenance.origin}</strong></div><div className="detail-group"><span>Подтверждение</span><strong>{contracts.get(chosen.contract_id)?.provenance.status}{contracts.get(chosen.contract_id)?.provenance.confirmed_by ? ` · ${contracts.get(chosen.contract_id)?.provenance.confirmed_by}` : ''}</strong></div><div className="detail-group"><span>Почему проверяется</span><strong>{contracts.get(chosen.contract_id)?.provenance.evidence}</strong></div></>}{chosen.requirement_ids.length > 0 && <div className="detail-group"><span>Требования</span><strong>{chosen.requirement_ids.map(id => spec?.requirements.find(item => item.id === id)?.text || id).join('; ')}</strong></div>}{chosen.task_ids.length > 0 && <div className="detail-group"><span>Связанные задачи DAG</span><div className="related-tasks">{chosen.task_ids.map(task => showStock ? <span key={task}>{task}</span> : <Link key={task} to={`/projects/${projectId}/builder?run=${workspace.runId}&node=${task}`}>{task}<ArrowRight size={13} /></Link>)}</div></div>}{chosen.expected !== null && <div className="detail-group"><span>Ожидалось</span><pre className="json-evidence">{JSON.stringify(chosen.expected, null, 2)}</pre></div>}{chosen.observed !== null && <div className="detail-group"><span>Наблюдалось</span><pre className="json-evidence">{JSON.stringify(chosen.observed, null, 2)}</pre></div>}</> : <EmptyState icon={<ListChecks size={25} />} title="Выберите проверку" text="Нажмите на строку слева для подробной диагностики." />}</section></div>
    </>}
  </div>
}

function CoverageDetails({ check, requirements }: {
  check: VerificationCheck
  requirements: { id: string; text: string }[]
}) {
  return <>
    <h3>Покрытие требований</h3>
    {check.observed && typeof check.observed === 'object' ? Object.entries(check.observed).map(([id, evidence]) =>
      <div className="detail-group" key={id}>
        <strong>{requirements.find(item => item.id === id)?.text || id}</strong>
        <StatusBadge status={evidence.status} />
        {evidence.contract_id ? <span>Контракт: {evidence.contract_id}</span> : <span>Нет подтверждённой проверки для этого правила</span>}
        {evidence.check_ids.length > 0 && <small>{evidence.check_ids.join(', ')}</small>}
      </div>
    ) : <p>{check.detail}</p>}
  </>
}

function groupLabel(group: Filter) { return ({ all: 'Все', local: 'Локальный контракт', cross_stage: 'Сквозной контракт', metamorphic: 'Метаморфная проверка', other: 'Структура и схема' })[group] }
