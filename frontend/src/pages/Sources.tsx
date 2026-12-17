import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowRight, Check, CircleAlert, Clock3, Code2, Database, Download, ExternalLink, FileSpreadsheet, HardDriveDownload, Info, Play, Plus, ShieldCheck, Table2, UploadCloud, Trash2 } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api } from '../api'
import { DataTable } from '../components/DataTable'
import { ActionError, EmptyState, ErrorState, LoadingState } from '../components/PageState'
import type { DatabaseConnection } from '../types'
import { DeleteDialog } from '../components/DeleteDialog'

export default function Sources() {
  const { projectId = '' } = useParams()
  const client = useQueryClient()
  const inputRef = useRef<HTMLInputElement>(null)
  const [selected, setSelected] = useState<string | null>(null)
  const [deletingSource, setDeletingSource] = useState<string | null>(null)
  const [deleteMessage, setDeleteMessage] = useState('')
  const [dragging, setDragging] = useState(false)
  const [dbKind, setDbKind] = useState<'postgresql' | 'clickhouse'>('postgresql')
  const [dbForm, setDbForm] = useState({ name: 'PostgreSQL source', host: '127.0.0.1', port: '5433',
    database: 'pipeverify', username: 'pipeverify_reader', password: '', namespace: 'public', secure: false })
  const [postgresId, setPostgresId] = useState('')
  const [clickhouseId, setClickhouseId] = useState('')
  const [tableName, setTableName] = useState('')
  const [dbResult, setDbResult] = useState<Awaited<ReturnType<typeof api.databaseRevenue>> | null>(null)
  const [airflowExportId, setAirflowExportId] = useState('')
  const [airflowSchedule, setAirflowSchedule] = useState('@once')
  const sources = useQuery({ queryKey: ['sources', projectId], queryFn: () => api.sources(projectId), enabled: !!projectId })
  const preview = useQuery({ queryKey: ['preview', projectId, selected], queryFn: () => api.preview(projectId, selected!), enabled: !!selected })
  const connections = useQuery({ queryKey: ['db-connections', projectId], queryFn: () => api.dbConnections(projectId), enabled: !!projectId })
  const airflowExports = useQuery({ queryKey: ['airflow-exports', projectId], queryFn: () => api.airflowExports(projectId), enabled: !!projectId })
  useEffect(() => {
    if (!airflowExportId && airflowExports.data?.length) setAirflowExportId(airflowExports.data[0].id)
  }, [airflowExports.data, airflowExportId])
  const airflowExport = useQuery({ queryKey: ['airflow-export', projectId, airflowExportId],
    queryFn: () => api.airflowExport(projectId, airflowExportId), enabled: !!airflowExportId,
    refetchInterval: query => {
      const current = query.state.data
      if (!current) return false
      if (current.validation_status === 'queued') return 1500
      if (['queued', 'scheduled', 'running'].includes(current.test?.state || '')) return 1500
      return false
    } })
  const pgConnections = (connections.data || []).filter(item => item.kind === 'postgresql')
  const chConnections = (connections.data || []).filter(item => item.kind === 'clickhouse')
  const tables = useQuery({ queryKey: ['db-tables', projectId, postgresId, dbForm.namespace],
    queryFn: () => api.dbTables(projectId, postgresId, dbForm.namespace), enabled: !!postgresId })
  const dbPreview = useQuery({ queryKey: ['db-preview', projectId, postgresId, dbForm.namespace, tableName],
    queryFn: () => api.dbTablePreview(projectId, postgresId, dbForm.namespace, tableName),
    enabled: !!postgresId && !!tableName })
  useEffect(() => { if (sources.data?.length && !selected) setSelected(sources.data[0].id) }, [sources.data, selected])
  const refresh = () => { client.invalidateQueries({ queryKey: ['sources', projectId] }); client.invalidateQueries({ queryKey: ['dashboard'] }); client.invalidateQueries({ queryKey: ['project', projectId] }) }
  const upload = useMutation({ mutationFn: async (files: File[]) => {
    const uploaded = []
    for (const file of files) uploaded.push(await api.uploadCsv(projectId, file))
    return uploaded
  }, onSuccess: items => { refresh(); setSelected(items.at(-1)?.id ?? null) },
     onError: () => refresh() })
  const seed = useMutation({ mutationFn: () => api.demoSources(projectId), onSuccess: items => { refresh(); setSelected(items[0]?.id ?? null) } })
  const saveConnection = useMutation({ mutationFn: () => api.createDbConnection(projectId, {
    kind: dbKind, name: dbForm.name, host: dbForm.host, port: Number(dbForm.port),
    database: dbForm.database, username: dbForm.username, password: dbForm.password,
    secure: dbKind === 'clickhouse' && dbForm.secure, sslmode: 'prefer',
  }), onSuccess: (connection: DatabaseConnection) => {
    client.invalidateQueries({ queryKey: ['db-connections', projectId] })
    if (connection.kind === 'postgresql') setPostgresId(connection.id)
    else setClickhouseId(connection.id)
    setDbForm(previous => ({ ...previous, password: '' }))
    setTableName('')
  } })
  const databaseRun = useMutation({ mutationFn: () => api.databaseRevenue(projectId, postgresId, clickhouseId, dbForm.namespace),
    onSuccess: result => setDbResult(result) })
  const createDag = useMutation({ mutationFn: () => {
    if (!dbResult?.specification) throw new Error('Сначала выполните и проверьте конвейер PostgreSQL → ClickHouse.')
    return api.createAirflowExport(projectId, dbResult.specification, clickhouseId, airflowSchedule === '@once' ? null : airflowSchedule)
  }, onSuccess: item => {
    setAirflowExportId(item.id)
    client.invalidateQueries({ queryKey: ['airflow-exports', projectId] })
  } })
  const validateDag = useMutation({ mutationFn: () => api.validateAirflowExport(projectId, airflowExportId),
    onSuccess: () => client.invalidateQueries({ queryKey: ['airflow-export', projectId, airflowExportId] }) })
  const testDag = useMutation({ mutationFn: () => api.testAirflowExport(projectId, airflowExportId),
    onSuccess: () => client.invalidateQueries({ queryKey: ['airflow-export', projectId, airflowExportId] }) })
  const approveDag = useMutation({ mutationFn: () => api.approveAirflowExport(projectId, airflowExportId),
    onSuccess: () => client.invalidateQueries({ queryKey: ['airflow-export', projectId, airflowExportId] }) })
  const publishDag = useMutation({ mutationFn: () => api.publishAirflowExport(projectId, airflowExportId),
    onSuccess: () => client.invalidateQueries({ queryKey: ['airflow-export', projectId, airflowExportId] }) })
  const chooseFiles = (files?: FileList | null) => { if (files?.length) upload.mutate(Array.from(files)) }

  return <div className="page-stack">
    {deleteMessage && <p role="status">{deleteMessage}</p>}
    {deletingSource && <DeleteDialog projectId={projectId} sourceId={deletingSource} onClose={() => setDeletingSource(null)} onDeleted={(_, pending) => {
      client.setQueryData<Awaited<ReturnType<typeof api.sources>>>(['sources', projectId], previous => previous?.filter(item => item.id !== deletingSource))
      client.removeQueries({ queryKey: ['preview', projectId, deletingSource] })
      setSelected(previous => previous === deletingSource ? null : previous)
      setDeletingSource(null); setDeleteMessage(pending ? 'Источник удалён. Часть локальных копий пока занята другой программой.' : 'Источник и связанные запуски удалены.')
    }} />}
    <div className="page-heading"><div><div className="eyebrow">ДАННЫЕ ПРОЕКТА</div><h1>Источники данных</h1><p>Добавьте CSV-файлы. Здесь можно посмотреть столбцы и первые строки перед обработкой.</p></div><div className="heading-actions"><input ref={inputRef} type="file" multiple accept=".csv,text/csv" className="visually-hidden" aria-label="Выбрать CSV" onChange={event => { chooseFiles(event.target.files); event.target.value = '' }} /><button className="button button-primary" onClick={() => inputRef.current?.click()} disabled={upload.isPending}><Plus size={17} /> {upload.isPending ? 'Загружаем…' : 'Загрузить CSV'}</button></div></div>
    <div className="source-layout">
      <div className="source-left">
        <div className="source-dropzone" onDragOver={event => { event.preventDefault(); setDragging(true) }} onDragLeave={() => setDragging(false)} onDrop={event => { event.preventDefault(); setDragging(false); chooseFiles(event.dataTransfer.files) }} data-dragging={dragging}>
          <div className="drop-icon"><UploadCloud size={24} /></div><strong>Добавьте CSV-файлы</strong><p>Перетащите сюда или выберите с компьютера. До 1 МБ и 10 000 строк на файл.</p><button className="button button-secondary button-small" onClick={() => inputRef.current?.click()}>Выбрать файлы</button>
        </div>
        {upload.isError && <div className="inline-error" role="alert"><ActionError error={upload.error} /></div>}
        {seed.isError && <div className="inline-error" role="alert"><ActionError error={seed.error} /></div>}
        {!sources.data?.length && <button className="demo-source-button" onClick={() => seed.mutate()} disabled={seed.isPending}><HardDriveDownload size={19} /><span><strong>{seed.isPending ? 'Добавляем пример…' : 'Добавить демонстрационные данные'}</strong><small>orders.csv и order_items.csv из проекта</small></span><ArrowRight size={17} /></button>}
        <div className="section-title-small">ИСТОЧНИКИ <span>{sources.data?.length || 0}</span></div>
        {sources.isPending ? <LoadingState /> : sources.isError ? <ErrorState error={sources.error} onRetry={() => sources.refetch()} /> : sources.data.length ? <div className="source-list">{sources.data.map(item => <div className="source-list-row" key={item.id}><button className={`source-list-item ${selected === item.id ? 'selected' : ''}`} onClick={() => setSelected(item.id)}><div className="source-file-icon"><FileSpreadsheet size={19} /></div><span className="source-list-copy"><strong title={item.file}>{item.file}</strong><small>{item.row_count} строк · {item.source.input_schema.columns.length} столбцов</small></span>{item.is_demo && <span className="demo-tag">ДЕМО</span>}</button><button className="button source-delete" title={`Удалить источник ${item.file}`} aria-label={`Удалить источник ${item.file}`} onClick={() => setDeletingSource(item.id)}><Trash2 size={17} /></button></div>)}</div> : <div className="side-empty">Источники пока не добавлены.</div>}
        <div className="integration-note"><Info size={17} /><span>CSV и DuckDB доступны локально. Подключения БД хранятся на сервере; пароль шифруется и не возвращается интерфейсу.</span></div>
      </div>
      <section className="surface-card source-detail">
        {!selected ? <EmptyState icon={<Database size={25} />} title="Выберите источник" text="После загрузки здесь появятся схема и первые строки таблицы." /> : preview.isPending ? <LoadingState /> : preview.isError ? <ErrorState error={preview.error} onRetry={() => preview.refetch()} /> : <>
          <div className="section-header"><div><div className="eyebrow">ПРЕДПРОСМОТР</div><h2>{preview.data.source.file}</h2><p>{preview.data.total_rows} строк · CSV · {preview.data.source.is_demo ? 'демонстрационный источник' : 'загруженный файл'}</p></div><Link className="button button-secondary button-small" to={`/projects/${projectId}/builder`}>Использовать <ArrowRight size={15} /></Link></div>
          <div className="schema-section"><div className="section-title-small">СХЕМА ТАБЛИЦЫ</div><div className="column-grid">{preview.data.columns.map(column => <div className="column-pill" key={column.name}><Table2 size={15} /><strong>{column.name}</strong><span>{column.type}</span>{column.nullable && <small>NULL</small>}</div>)}</div>{preview.data.source.source.input_schema.grain.length > 0 && <div className="grain-line" title="Столбцы, которые определяют одну строку таблицы.">Ключи строки: <code>{preview.data.source.source.input_schema.grain.join(', ')}</code></div>}</div>
          <div className="section-title-small preview-label">ПЕРВЫЕ СТРОКИ <span>до 20</span></div>
          <DataTable rows={preview.data.rows} columns={preview.data.columns.map(column => column.name)} />
        </>}
      </section>
    </div>
    <details className="surface-card db-integrations integration-disclosure"><summary><Database size={20} aria-hidden="true" /><span><strong>Подключить базу данных</strong><small>PostgreSQL и ClickHouse · дополнительные возможности</small></span></summary>
      <div className="section-header"><div><div className="eyebrow">ВНЕШНИЕ ИСТОЧНИКИ</div><h2>PostgreSQL и ClickHouse</h2><p>Подключения проверяются перед сохранением. PostgreSQL открывается в режиме только для чтения.</p></div></div>
      <div className="db-connection-grid">
        <div className="db-form-panel">
          <label className="form-label" htmlFor="db-kind">Тип подключения</label>
          <select id="db-kind" className="input" value={dbKind} onChange={event => {
            const next = event.target.value as 'postgresql' | 'clickhouse'; setDbKind(next)
            setDbForm(previous => next === 'postgresql'
              ? { ...previous, name: 'PostgreSQL source', port: '5433', database: 'pipeverify', username: 'pipeverify_reader', secure: false }
              : { ...previous, name: 'ClickHouse target', port: '8124', database: 'default', username: 'default' })
          }}><option value="postgresql">PostgreSQL · источник</option><option value="clickhouse">ClickHouse · результат</option></select>
          <div className="db-form-fields">
            {([['name', 'Название'], ['host', 'Адрес'], ['port', 'Порт'], ['database', 'База данных'], ['username', 'Пользователь'], ['password', 'Пароль']] as const).map(([key, label]) => <label key={key} className="db-field"><span>{label}</span><input name={`db-${key}`} placeholder={key === 'password' ? 'Введите пароль…' : `${label} подключения…`} className="input" type={key === 'password' ? 'password' : key === 'port' ? 'number' : 'text'} value={dbForm[key]} autoComplete={key === 'password' ? 'new-password' : 'off'} onChange={event => setDbForm(previous => ({ ...previous, [key]: event.target.value }))} /></label>)}
          </div>
          {dbKind === 'postgresql' && <label className="db-field"><span>Схема</span><input name="db-namespace" autoComplete="off" placeholder="Например, public…" className="input" value={dbForm.namespace} onChange={event => setDbForm(previous => ({ ...previous, namespace: event.target.value }))} /></label>}
          {dbKind === 'clickhouse' && <label className="db-secure"><input type="checkbox" checked={dbForm.secure} onChange={event => setDbForm(previous => ({ ...previous, secure: event.target.checked }))} /> TLS / HTTPS</label>}
          <button className="button button-primary" aria-busy={saveConnection.isPending} disabled={saveConnection.isPending || !dbForm.host || (dbKind === 'postgresql' && !dbForm.password)} onClick={() => saveConnection.mutate()}>{saveConnection.isPending ? 'Проверяем…' : 'Проверить и сохранить'}</button>
          {saveConnection.isError && <div role="alert" className="inline-error"><ActionError error={saveConnection.error} /></div>}
        </div>
        <div className="db-browser-panel">
          {connections.isError && <ErrorState error={connections.error} onRetry={() => connections.refetch()} />}
          <label className="db-field"><span>Источник PostgreSQL</span><select className="input" value={postgresId} onChange={event => { setPostgresId(event.target.value); setTableName('') }}><option value="">Выберите подключение</option>{pgConnections.map(item => <option key={item.id} value={item.id}>{item.name} · {item.host}:{item.port}/{item.database}</option>)}</select></label>
          <label className="db-field"><span>Результат ClickHouse</span><select className="input" value={clickhouseId} onChange={event => setClickhouseId(event.target.value)}><option value="">Выберите подключение</option>{chConnections.map(item => <option key={item.id} value={item.id}>{item.name} · {item.host}:{item.port}/{item.database}</option>)}</select></label>
          {postgresId && <div className="db-table-list"><strong>Таблицы PostgreSQL · {dbForm.namespace}</strong>{tables.isPending ? <LoadingState label="Загружаем таблицы…" /> : tables.isError ? <ErrorState error={tables.error} onRetry={() => tables.refetch()} /> : tables.data.tables.map(name => <button key={name} className={`source-list-item ${tableName === name ? 'selected' : ''}`} onClick={() => setTableName(name)}><Database size={16} />{name}<ArrowRight size={14} /></button>)}</div>}
          {dbPreview.data && <div className="db-schema-preview"><strong>{dbPreview.data.source.namespace}.{dbPreview.data.source.table}</strong><div className="column-grid">{dbPreview.data.columns.map(column => <div className="column-pill" key={column.name}><Table2 size={14} /><strong>{column.name}</strong><span>{column.type}</span>{column.nullable && <small>NULL</small>}</div>)}</div><DataTable rows={dbPreview.data.rows} columns={dbPreview.data.columns.map(column => column.name)} /></div>}
          {dbPreview.isError && <ErrorState error={dbPreview.error} onRetry={() => dbPreview.refetch()} />}
          <button title="Вычисляет выручку в DuckDB, независимо проверяет её и только после успеха загружает результат в ClickHouse." className="button button-secondary db-run-button" disabled={!postgresId || !clickhouseId || databaseRun.isPending} onClick={() => { setDbResult(null); databaseRun.mutate() }}>{databaseRun.isPending ? 'Выполняем и загружаем…' : 'Рассчитать и проверить выручку'}</button>
          {databaseRun.isError && <div role="alert" className="inline-error"><ActionError error={databaseRun.error} /></div>}
        </div>
      </div>
      {dbResult && <div className={`db-transfer-result ${dbResult.status === 'verified_and_loaded' ? 'db-transfer-success' : 'db-transfer-failed'}`}>
        <strong>{dbResult.status === 'verified_and_loaded' ? 'Проверено и загружено' : 'Проверка не пройдена; загрузки в ClickHouse не было'}</strong>
        <span>{dbResult.clickhouse ? `${dbResult.clickhouse.read_rows} строк · сумма ${dbResult.clickhouse.observed_total} · поколение ${dbResult.clickhouse.generation} · ${dbResult.clickhouse.table}` : `Статус проверки: ${dbResult.verification.status}`}</span>
        {dbResult.clickhouse && <DataTable rows={dbResult.clickhouse.rows} columns={['customer_id', 'revenue']} />}
      </div>}
    </details>

    <details className="surface-card airflow-panel integration-disclosure"><summary><Clock3 size={20} aria-hidden="true" /><span><strong>Настроить запуск по расписанию</strong><small>Apache Airflow · экспорт и публикация</small></span></summary>
      <div className="section-header"><div><div className="eyebrow">ЭКСПОРТ И ИСПОЛНЕНИЕ</div><h2>Apache Airflow 3</h2><p>Экспорт доступен после независимой проверки конвейера PostgreSQL → ClickHouse.</p></div><ShieldCheck size={22} /></div>
      <div className="airflow-create-row">
        <label className="db-field"><span>Расписание</span><select className="input" value={airflowSchedule} onChange={event => setAirflowSchedule(event.target.value)}><option value="@once">Только вручную</option><option value="@hourly">Каждый час</option><option value="@daily">Ежедневно</option><option value="0 9 * * 1-5">По будням в 09:00 UTC</option></select></label>
        <button className="button button-primary" aria-busy={createDag.isPending} disabled={createDag.isPending || dbResult?.status !== 'verified_and_loaded' || !clickhouseId}
          onClick={() => createDag.mutate()}><Code2 size={16} />{createDag.isPending ? 'Проверяем и собираем DAG…' : 'Создать версию DAG'}</button>
      </div>
      {dbResult?.status !== 'verified_and_loaded' && <div className="integration-note"><Info size={16} /><span>Сначала выполните PostgreSQL → DuckDB → проверка → ClickHouse выше. Экспорт будет повторно проверен на текущих данных PostgreSQL.</span></div>}
      {createDag.isError && <div className="inline-error" role="alert"><ActionError error={createDag.error} /></div>}
      {airflowExports.isError && <div className="inline-error" role="alert">Не удалось загрузить версии Airflow DAG.</div>}
      {airflowExports.data && airflowExports.data.length > 1 && <label className="db-field airflow-version-picker"><span>Версия конвейера</span><select className="input" value={airflowExportId || airflowExports.data[0].id} onChange={event => setAirflowExportId(event.target.value)}>{airflowExports.data.map(item => <option key={item.id} value={item.id}>v{item.version} · {item.state} · {item.dag_id}</option>)}</select></label>}
      {airflowExport.isPending && airflowExportId && <div className="integration-note"><Clock3 size={16} /><span>Загружаем сохранённую версию DAG…</span></div>}
      {airflowExport.data && <div className="airflow-version-card">
        <div className="airflow-version-head"><div><span className="eyebrow">ВЕРСИЯ v{airflowExport.data.version}</span><h3>{airflowExport.data.dag_id}</h3><p>{airflowExport.data.schedule || 'Запуск только вручную'} · {airflowExport.data.specification.operations.length} задач</p></div><span className={`airflow-state airflow-state-${airflowExport.data.state.toLowerCase()}`}>{airflowExport.data.state}</span></div>
        <div className="airflow-flow-states">{(['DRAFT', 'VALIDATED', 'TESTED', 'APPROVED', 'DEPLOYED'] as const).map((state, index) => <div key={state} className={`airflow-flow-step ${airflowExport.data.state === state ? 'active' : ''} ${['DRAFT', 'VALIDATED', 'TESTED', 'APPROVED', 'DEPLOYED'].indexOf(airflowExport.data.state) > index ? 'done' : ''}`}><span>{['DRAFT', 'VALIDATED', 'TESTED', 'APPROVED', 'DEPLOYED'].indexOf(airflowExport.data.state) > index ? <Check size={12} /> : index + 1}</span>{state}</div>)}</div>
        <div className="airflow-connection-note"><Info size={15} /><span>Пароли не включены в DAG. При проверке выбранные подключения передаются в изолированную Airflow-среду и сохраняются там как Connections. Для публикационной среды создайте Connections с теми же ID.</span></div>
        <div className="airflow-actions">
          {airflowExport.data.state === 'DRAFT' && <button className="button button-secondary" aria-busy={validateDag.isPending} disabled={validateDag.isPending || airflowExport.data.validation_status === 'queued'} onClick={() => validateDag.mutate()}><ShieldCheck size={15} />{airflowExport.data.validation_status === 'queued' ? 'Проверяем импорт DAG…' : 'Проверить импорт в Airflow'}</button>}
          {airflowExport.data.state === 'VALIDATED' && <button className="button button-secondary" aria-busy={testDag.isPending} disabled={testDag.isPending || ['queued', 'running', 'scheduled'].includes(airflowExport.data.test_status)} onClick={() => testDag.mutate()}><Play size={15} />{['queued', 'running', 'scheduled'].includes(airflowExport.data.test_status) ? 'DAG выполняется…' : 'Тестовый запуск'}</button>}
          {airflowExport.data.state === 'TESTED' && <button className="button button-primary" aria-busy={approveDag.isPending} disabled={approveDag.isPending} onClick={() => { if (window.confirm('Подтвердить проверенную версию DAG для публикации?')) approveDag.mutate() }}><Check size={15} />Подтвердить публикацию</button>}
          {airflowExport.data.state === 'APPROVED' && <button className="button button-primary" aria-busy={publishDag.isPending} disabled={publishDag.isPending} onClick={() => { if (window.confirm('Опубликовать одобренный DAG в настроенную директорию Airflow?')) publishDag.mutate() }}><ExternalLink size={15} />{publishDag.isPending ? 'Публикуем…' : 'Опубликовать DAG'}</button>}
          <a className="button button-secondary" href={api.airflowDagUrl(projectId, airflowExport.data.id)}><Download size={15} />Скачать .py</a>
        </div>
        {[validateDag, testDag, approveDag, publishDag].some(item => item.isError) && <div className="inline-error" role="alert">{validateDag.error?.message || testDag.error?.message || approveDag.error?.message || publishDag.error?.message}</div>}
        {airflowExport.data.validation_error && <div className="inline-error" role="alert">Airflow не импортировал DAG: {airflowExport.data.validation_error}</div>}
        {airflowExport.data.test && <div className={`airflow-test-result ${airflowExport.data.test_status === 'passed' ? 'passed' : airflowExport.data.test_status === 'failed' ? 'failed' : ''}`}>
          <strong>Тестовый запуск: {airflowExport.data.test.state}</strong>
          {airflowExport.data.test.verification_status && <span>Верификация: {airflowExport.data.test.verification_status} · ClickHouse: {airflowExport.data.test.clickhouse_status} · строк: {airflowExport.data.test.output_rows} · проверок пройдено: {airflowExport.data.test.checks_passed}</span>}
          {airflowExport.data.test.tasks.length > 0 && <div className="airflow-task-list">{airflowExport.data.test.tasks.map(task => <div key={task.task_id}><code>{task.task_id}</code><span>{task.state}</span></div>)}</div>}
          {airflowExport.data.test.error && <pre className="airflow-error" role="alert">{airflowExport.data.test.error}</pre>}
        </div>}
        {airflowExport.data.deployed_path && <div className="inline-success">Опубликовано: {airflowExport.data.deployed_path}</div>}
        <details className="airflow-preview"><summary>Предварительный просмотр DAG</summary><pre>{airflowExport.data.dag_source}</pre></details>
        <details className="airflow-history"><summary>История версии</summary>{airflowExport.data.history.map((event, index) => <div key={`${event.event}-${index}`}><span>{event.state}</span><strong>{event.event}</strong><small>{event.detail} · {new Date(event.occurred_at).toLocaleString('ru-RU')}</small></div>)}</details>
      </div>}
    </details>
  </div>
}
