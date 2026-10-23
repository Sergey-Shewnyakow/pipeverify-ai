import { ArrowDownToLine, Check, Clipboard, Code2, Database, FileJson2, FileSpreadsheet, Table2 } from 'lucide-react'
import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api } from '../api'
import { DataTable } from '../components/DataTable'
import { EmptyState, ErrorState, LoadingState } from '../components/PageState'
import { StatusBadge, verificationState } from '../components/StatusBadge'
import { useWorkspaceRun } from '../useWorkspace'

type Tab = 'table' | 'sql' | 'spec' | 'report'

export default function Results() {
  const { projectId = '' } = useParams()
  const workspace = useWorkspaceRun(projectId)
  const [tab, setTab] = useState<Tab>('table')
  const [copied, setCopied] = useState(false)
  const detail = workspace.detail.data
  const attempt = detail?.attempts.at(-1)
  const report = attempt?.report
  const spec = detail?.versions.at(-1)?.specification
  const sql = attempt?.developer.sql
  const copy = async () => { if (sql) { await navigator.clipboard.writeText(sql); setCopied(true); window.setTimeout(() => setCopied(false), 1800) } }
  return <div className="page-stack"><div className="page-heading"><div><div className="eyebrow">АРТЕФАКТЫ ЗАПУСКА</div><h1>Результаты</h1><p>Итоговые строки, SQL, спецификация и полный отчёт проверки.</p></div><StatusBadge status={verificationState(report?.status)} /></div>
    {workspace.run.isError ? <ErrorState error={workspace.run.error} onRetry={() => workspace.run.refetch()} /> : !workspace.runId ? <EmptyState icon={<Database size={29} />} title="Результатов пока нет" text="Запустите конвейер в конструкторе, чтобы увидеть итоговые артефакты." action={<Link to={`/projects/${projectId}/builder`} className="button button-primary">Открыть конструктор</Link>} /> : workspace.run.isPending || ['queued', 'running'].includes(workspace.run.data?.status || '') ? <LoadingState label="Готовим результат и отчёт…" /> : workspace.detail.isError ? <ErrorState error={workspace.detail.error} onRetry={() => workspace.detail.refetch()} /> : !spec ? <EmptyState icon={<Table2 size={29} />} title="Результат ещё не готов" text="Подтвердите требования и дождитесь проектирования." action={<Link to={`/projects/${projectId}/builder?run=${workspace.runId}`} className="button button-secondary">Вернуться в конструктор</Link>} /> : <>
      <div className="results-summary"><div className="results-summary-icon"><Table2 size={24} /></div><div><span>ИТОГОВАЯ ТАБЛИЦА</span><h2>{spec.target.id}</h2><p>{report?.result.length ?? 0} строк · {spec.target.output_schema.columns.length} столбцов · версия {spec.format_version}</p></div><StatusBadge status={verificationState(report?.status)} /></div>
      <section className="surface-card results-card"><div className="results-toolbar"><div className="tab-row" role="tablist" aria-label="Артефакты результата">{([['table', 'Таблица', Table2], ['sql', 'SQL', Code2], ['spec', 'PipelineSpec', FileJson2], ['report', 'Отчёт', Clipboard]] as const).map(([key, label, Icon]) => <button role="tab" aria-selected={tab === key} className={`result-tab ${tab === key ? 'active' : ''}`} key={key} onClick={() => setTab(key)}><Icon size={16} />{label}</button>)}</div><div className="result-actions">{tab === 'table' && report && <a className="button button-secondary button-small" href={api.exportUrl(workspace.runId!, 'result.csv')} download><ArrowDownToLine size={15} /> CSV</a>}{tab === 'sql' && sql && <><button className="button button-secondary button-small" onClick={copy}>{copied ? <Check size={15} /> : <Clipboard size={15} />}{copied ? 'Скопировано' : 'Копировать'}</button><a className="button button-secondary button-small" href={api.exportUrl(workspace.runId!, 'pipeline.sql')} download><ArrowDownToLine size={15} /> SQL</a></>}{tab === 'spec' && <a className="button button-secondary button-small" href={api.exportUrl(workspace.runId!, 'spec.json')} download><ArrowDownToLine size={15} /> JSON</a>}{tab === 'report' && report && <a className="button button-secondary button-small" href={api.exportUrl(workspace.runId!, 'report.json')} download><ArrowDownToLine size={15} /> JSON</a>}</div></div>
        <div className="result-content">{tab === 'table' && (report ? <><div className="result-table-caption"><FileSpreadsheet size={16} /> Данные после преобразования {report.status !== 'passed' && <span>· проверка не пройдена</span>}</div><DataTable rows={report.result} columns={spec.target.output_schema.columns.map(column => column.name)} empty="Результирующая таблица пуста." /></> : <div className="side-empty">Таблица ещё не проверена. Запустите проверку в конструкторе.</div>)}{tab === 'sql' && <pre className="artifact-code">{sql || 'SQL недоступен.'}</pre>}{tab === 'spec' && <pre className="artifact-code">{JSON.stringify(spec, null, 2)}</pre>}{tab === 'report' && <pre className="artifact-code">{report ? JSON.stringify(report, null, 2) : 'Проверка ещё не запускалась.'}</pre>}</div>
      </section>
      <div className="result-bottom"><span>Сохранены спецификация, SQL и отчёт каждой попытки.</span><a className="button button-secondary" href={api.artifactUrl(workspace.runId!)} download><ArrowDownToLine size={16} /> Скачать полную историю JSON</a></div>
    </>}
  </div>
}
