import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'
import { Trash2 } from 'lucide-react'
import { api } from '../api'
import { ActionError } from './PageState'

export function DeleteDialog({ projectId, sourceId, onClose, onDeleted }: {
  projectId: string; sourceId?: string; onClose: () => void;
  onDeleted: (runIds: string[], cleanupPending: boolean) => void
}) {
  const client = useQueryClient()
  const dialog = useRef<HTMLDivElement>(null)
  const preview = useQuery({ queryKey: ['deletion-preview', projectId, sourceId],
    queryFn: () => api.deletionPreview(projectId, sourceId), staleTime: 0,
    refetchInterval: query => query.state.data?.blocked ? 1500 : false })
  const remove = useMutation({ mutationFn: () => api.deleteData(projectId, preview.data!.token, sourceId),
    onSuccess: result => {
      for (const id of result.deleted_run_ids) client.removeQueries({ predicate: query =>
        ['run', 'run-detail', 'run-activity', 'llm-calls'].includes(String(query.queryKey[0])) && query.queryKey[1] === id })
      client.invalidateQueries({ queryKey: ['projects'] })
      client.invalidateQueries({ queryKey: ['dashboard'] })
      client.invalidateQueries({ queryKey: ['project-runs', projectId] })
      client.invalidateQueries({ queryKey: ['sources', projectId] })
      client.invalidateQueries({ queryKey: ['project', projectId] })
      client.removeQueries({ queryKey: ['deletion-preview', projectId, sourceId] })
      onDeleted(result.deleted_run_ids, result.cleanup_pending)
    } })
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    dialog.current?.querySelector<HTMLButtonElement>('button')?.focus()
    const handle = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !remove.isPending) onClose()
      if (event.key !== 'Tab') return
      const buttons = Array.from(dialog.current?.querySelectorAll<HTMLButtonElement>('button:not(:disabled)') || [])
      const first = buttons[0], last = buttons.at(-1)
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
    }
    document.addEventListener('keydown', handle)
    return () => { document.removeEventListener('keydown', handle); previous?.focus() }
  }, [onClose, remove.isPending])
  return <div className="modal-backdrop" onClick={() => { if (!remove.isPending) onClose() }}>
    <div className="modal-card" ref={dialog} role="dialog" aria-modal="true" aria-labelledby="delete-title" aria-describedby="delete-description" onClick={event => event.stopPropagation()}>
      <div className="modal-icon delete-icon"><Trash2 size={22} /></div>
      <h2 id="delete-title">{sourceId ? 'Удалить источник?' : 'Удалить проект?'}</h2>
      {preview.isPending ? <p>Проверяем связанные данные…</p> : preview.isError ? <div role="alert"><ActionError error={preview.error} /></div> : <>
        <p id="delete-description"><strong>{preview.data.name}</strong><br />
          {sourceId ? 'Будут удалены копия файла в проекте и использующие её запуски с результатами.' : 'Будут удалены проект, его копии файлов, подключения и вся история запусков.'}<br />
          Файлов: {preview.data.source_count}. Связанных запусков: {preview.data.run_count}. Отменить удаление будет нельзя.</p>
        <p>Исходные файлы на компьютере, внешние базы и опубликованные DAG останутся на месте.</p>
        {preview.data.blocked && <p role="alert">Сейчас выполняются связанные задачи. После их завершения кнопка удаления станет доступна.</p>}
      </>}
      <div className="modal-actions"><button className="button button-secondary" disabled={remove.isPending} onClick={onClose}>Отмена</button>
        <button className="button button-danger" disabled={!preview.data || preview.isFetching || preview.data.blocked || remove.isPending || remove.isError}
          onClick={() => remove.mutate()}>{remove.isPending ? 'Удаляем…' : 'Удалить'}</button></div>
      {remove.isError && <div className="inline-error" role="alert"><ActionError error={remove.error} /><p>Закройте это окно и откройте удаление снова.</p></div>}
    </div>
  </div>
}
