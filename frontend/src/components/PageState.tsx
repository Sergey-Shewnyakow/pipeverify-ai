import { AlertTriangle, LoaderCircle } from 'lucide-react'
import type { ReactNode } from 'react'

export function LoadingState({ label = 'Загружаем данные…' }: { label?: string }) {
  return <div className="page-state"><LoaderCircle className="spin" size={24} /><p>{label}</p></div>
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const message = error instanceof Error ? error.message : String(error)
  return <div className="page-state error-state" role="alert">
    <AlertTriangle size={24} /><strong>Не удалось получить данные</strong><p>{message}</p>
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
