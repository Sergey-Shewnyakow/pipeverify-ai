import { AlertTriangle, LoaderCircle } from 'lucide-react'
import type { ReactNode } from 'react'
import { ApiError } from '../api'

export function ActionError({ error }: { error: unknown }) {
  const message = error instanceof Error ? error.message : String(error)
  const status = error instanceof ApiError ? error.status : null
  const hint = status === 0 ? 'Проверьте соединение и убедитесь, что приложение запущено.'
    : status === 409 ? 'Состояние задачи изменилось. Обновите страницу и повторите действие.'
      : status === 413 ? 'Выберите CSV размером до 1 МБ и попробуйте загрузить его снова.'
        : status === 422 || status === 400 ? 'Проверьте заполненные поля. Подробности помогут найти, что нужно изменить.'
          : 'Попробуйте ещё раз. Если ошибка повторится, посмотрите подробности.'
  return <><strong>Не удалось завершить действие</strong><p>{hint}</p>
    <details className="error-details"><summary>Подробности ошибки</summary><p>{message}</p></details></>
}

export function LoadingState({ label = 'Загружаем данные…' }: { label?: string }) {
  return <div className="page-state" role="status" aria-live="polite" aria-busy="true"><span className="loading-icon"><LoaderCircle className="spin" size={26} aria-hidden="true" /></span><strong>{label}</strong><p>Это займёт немного времени.</p><div className="loading-skeleton" aria-hidden="true"><span /><span /><span /></div></div>
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const message = error instanceof Error ? error.message : String(error)
  return <div className="page-state error-state" role="alert">
    <AlertTriangle size={28} aria-hidden="true" /><strong>Не удалось загрузить данные</strong><p>Проверьте соединение и попробуйте ещё раз. Если ошибка повторится, откройте подробности.</p>
    <details className="error-details"><summary>Подробности ошибки</summary><p>{message}</p></details>
    {onRetry && <button className="button button-secondary" onClick={onRetry}>Повторить</button>}
  </div>
}

export function EmptyState({ icon, title, text, action }: {
  icon: ReactNode; title: string; text: string; action?: ReactNode
}) {
  return <div className="empty-state"><div className="empty-icon">{icon}</div>
    <h3>{title}</h3><p>{text}</p>{action && <div className="empty-action">{action}</div>}
  </div>
}
