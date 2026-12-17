import { useQuery } from '@tanstack/react-query'
import { Check, Copy, MessageSquare, RefreshCw } from 'lucide-react'
import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api } from '../api'
import { EmptyState, ErrorState, LoadingState } from '../components/PageState'
import { StatusBadge } from '../components/StatusBadge'
import { useWorkspaceRun } from '../useWorkspace'
import './llm-calls.css'

const roles: Record<string, string> = {
  analyst: 'Аналитик задач', architect: 'Проектировщик',
  developer: 'Разработчик', verifier: 'Помощник по исправлениям',
}
const statuses = {
  pending: 'Ожидаем ответ', completed: 'Ответ получен',
  failed: 'Ошибка вызова', interrupted: 'Вызов прерван',
}
const fallbackReasons: Record<string, string> = {
  transport_error: 'локальная модель недоступна или превышено время ожидания',
  api_error: 'временная ошибка основного сервиса',
  invalid_provider_response: 'основная модель вернула некорректный ответ',
  incomplete_response: 'ответ основной модели оборван',
  invalid_requirements: 'не удалось получить требования нужной структуры',
  invalid_pipeline_spec: 'план основной модели не прошёл проверку',
  invalid_json: 'основная модель вернула некорректный JSON',
  invalid_structured_response: 'ответ основной модели не прошёл проверку структуры',
  local_repair_did_not_pass: 'предыдущее исправление не устранило нарушение',
}

function Message({ title, text }: { title: string; text: string }) {
  const [copied, setCopied] = useState(false)
  const [copyError, setCopyError] = useState(false)
  return <section className="llm-message" aria-label={title}>
    <div className="llm-message-heading"><h3>{title}</h3>
      <button className="button button-secondary button-small" aria-label={`Скопировать: ${title}`} onClick={async () => {
        try { await navigator.clipboard.writeText(text); setCopied(true); setCopyError(false) }
        catch { setCopyError(true) }
      }}>{copied ? <Check size={13} /> : <Copy size={13} />}{copied ? 'Скопировано' : 'Копировать'}</button>
    </div>
    <pre className="llm-message-content">{text || 'Пустое сообщение.'}</pre>
    {copyError && <small>Не удалось скопировать. Выделите текст вручную.</small>}
  </section>
}

export default function LlmCalls() {
  const { projectId = '' } = useParams()
  const workspace = useWorkspaceRun(projectId)
  const [role, setRole] = useState('all')
  const live = ['queued', 'running'].includes(workspace.run.data?.status || '')
  const calls = useQuery({
    queryKey: ['llm-calls', workspace.runId], queryFn: () => api.llmCalls(workspace.runId!),
    enabled: Boolean(workspace.runId), refetchInterval: live ? 1200 : false,
  })
  const selected = (calls.data || []).filter(call => role === 'all' || role === call.agent).reverse()
  return <div className="page-stack">
    <div className="page-heading"><div><div className="eyebrow">ДИАЛОГИ АГЕНТОВ</div>
      <h1>Запросы и ответы LLM</h1><p>Что агент отправил модели и какой ответ получил. Секреты подключения скрыты.</p>
    </div>{workspace.run.data && <StatusBadge status={workspace.run.data.status} />}</div>
    {workspace.run.isError ? <ErrorState error={workspace.run.error} onRetry={() => workspace.run.refetch()} />
      : !workspace.runId ? <EmptyState icon={<MessageSquare size={28} />} title="Вызовов модели пока нет"
        text="Создайте задачу или выберите существующий запуск."
        action={<Link to={`/projects/${projectId}/builder`} className="button button-primary">Открыть конструктор</Link>} />
        : <>
          {workspace.run.data && workspace.run.data.mode !== 'llm' && <p className="context-note">Учебный режим: здесь показаны запросы и ответы по готовым шаблонам. Для работы с моделью выберите «Реальная LLM» в конструкторе.</p>}
          <div className="llm-toolbar surface-card">
            <label>Агент<select className="input" aria-label="Фильтр по агенту" value={role} onChange={event => setRole(event.target.value)}>
              <option value="all">Все агенты</option>{Object.entries(roles).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
            </select></label>
            <span role="status" aria-live="polite">Вызовов: {calls.data?.length || 0} · {live ? 'Обновляется автоматически' : 'История запуска'}</span>
            <button className="button button-secondary" disabled={calls.isFetching} onClick={() => calls.refetch()}><RefreshCw size={15} className={calls.isFetching ? 'spin' : undefined} />Обновить</button>
          </div>
          {calls.isPending ? <LoadingState /> : calls.isError ? <ErrorState error={calls.error} onRetry={() => calls.refetch()} />
            : !selected.length ? <EmptyState icon={<MessageSquare size={28} />} title={role === 'all' ? 'Сообщений пока нет' : 'У этого агента нет вызовов'}
              text={live ? 'Отправленный запрос появится здесь до получения ответа.' : 'Для старого запуска подробный журнал мог не сохраняться. Новые вызовы будут показаны здесь.'} />
              : <div className="llm-call-list">{selected.map((call, index) => <details className="surface-card llm-call" key={`${workspace.runId}:${call.id}`} open={index === 0}>
                <summary><div><strong>{roles[call.agent] || call.agent}</strong><small>{new Date(call.started_at).toLocaleString('ru-RU')} · {call.model || 'Модель не указана'} · {call.provider || 'Провайдер не указан'}</small></div>
                  <span className={`llm-state llm-state-${call.status}`}>{statuses[call.status]}</span>
                </summary>
                <div className="llm-call-meta"><code>Вызов {call.id}</code>
                  {call.duration_ms != null && <span>{(call.duration_ms / 1000).toFixed(1)} с</span>}
                  {(call.input_tokens != null || call.output_tokens != null) && <span>Токены: {call.input_tokens ?? '—'} → {call.output_tokens ?? '—'}</span>}
                  {call.cost_usd != null && <span>Оценка стоимости: ${call.cost_usd}</span>}
                  {call.usage_estimated && <span>Расход зарезервирован: сервис не сообщил полную статистику</span>}
                </div>
                {call.fallback_reason && <p className="context-note">Переход на резервную модель: {fallbackReasons[call.fallback_reason] || call.fallback_reason}.</p>}
                <details className="llm-system"><summary>Системная инструкция</summary><Message title="Инструкция модели" text={call.system_prompt} /></details>
                <div className="llm-pair">
                  <Message title="Отправленное сообщение" text={typeof call.user_payload === 'string' ? call.user_payload : JSON.stringify(call.user_payload, null, 2)} />
                  {call.response !== null ? <Message title="Ответ модели" text={call.response} />
                    : <section className="llm-message llm-waiting"><h3>Ответ модели</h3><p role="status">{call.status === 'pending'
                      ? 'Модель обрабатывает запрос. Ответ появится после завершения вызова.'
                      : call.status === 'failed' ? `Вызов завершился ошибкой: ${call.error_code || 'неизвестная ошибка'}`
                        : 'Ответ не был сохранён. Запуск завершён или прерван.'}</p></section>}
                </div>
              </details>)}</div>}
        </>}
  </div>
}
