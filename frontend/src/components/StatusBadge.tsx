import { AlertCircle, Check, CircleHelp, Clock3, Minus, X } from 'lucide-react'

type Status = string | null | undefined

const labels: Record<string, string> = {
  passed: 'Пройдено', completed: 'Завершён', violation: 'Нарушение',
  infrastructure_error: 'Не удалось выполнить проверку', failed: 'Не удалось завершить',
  not_applicable: 'Неприменимо', not_executed: 'Не выполнено',
  verification_incomplete: 'Проверка не завершена', repair_refused: 'Исправление отклонено',
  repair_limit_exceeded: 'Лимит попыток', needs_clarification: 'Нужно уточнение',
  awaiting_confirmation: 'Ждёт подтверждения', queued: 'В очереди', running: 'Выполняется',
  ready_for_verification: 'Готов к проверке', verification_failed: 'Проверка выявила ошибку',
  cancelled: 'Отменено', verified: 'Проверено', check_failed: 'Проверка не пройдена',
  inconclusive: 'Нет заключения', not_tested: 'Не проверено',
}

export function statusLabel(status: Status) { return labels[status || ''] || status || 'Нет данных' }

export function verificationState(status?: string | null): 'verified' | 'check_failed' | 'inconclusive' | 'not_tested' {
  if (!status) return 'not_tested'
  if (status === 'passed') return 'verified'
  if (status === 'violation') return 'check_failed'
  return 'inconclusive'
}

export function toneForStatus(status: Status): 'success' | 'danger' | 'warning' | 'neutral' | 'active' {
  if (status === 'passed' || status === 'completed' || status === 'verified') return 'success'
  if (status === 'violation' || status === 'check_failed' || status === 'verification_failed' || status === 'repair_refused' || status === 'repair_limit_exceeded') return 'danger'
  if (status === 'failed' || status === 'infrastructure_error') return 'danger'
  if (status === 'not_executed' || status === 'inconclusive' || status === 'not_tested' || status === 'ready_for_verification' || status === 'verification_incomplete' || status === 'needs_clarification' || status === 'awaiting_confirmation') return 'warning'
  if (status === 'running' || status === 'queued') return 'active'
  return 'neutral'
}

export function StatusBadge({ status, compact = false }: { status: Status; compact?: boolean }) {
  const tone = toneForStatus(status)
  const Icon = tone === 'success' ? Check : tone === 'danger' ? X : tone === 'warning' ? AlertCircle : tone === 'active' ? Clock3 : status === 'not_applicable' ? Minus : CircleHelp
  return <span className={`status-badge status-${tone} ${compact ? 'status-compact' : ''}`} title={labels[status || ''] || status || 'Нет данных'} aria-label={compact ? labels[status || ''] || status || 'Нет данных' : undefined}>
    <Icon size={compact ? 12 : 14} strokeWidth={2.4} aria-hidden="true" />{!compact && <span>{labels[status || ''] || status || 'Нет данных'}</span>}
  </span>
}
