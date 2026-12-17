import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowRight, Boxes, Database, FolderPlus, GitBranch, Plus, Trash2 } from 'lucide-react'
import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api } from '../api'
import { ActionError, EmptyState, ErrorState, LoadingState } from '../components/PageState'
import { DeleteDialog } from '../components/DeleteDialog'

export default function Projects() {
  const projects = useQuery({ queryKey: ['projects'], queryFn: api.projects })
  const client = useQueryClient()
  const navigate = useNavigate()
  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const [deletingProject, setDeletingProject] = useState<string | null>(null)
  const [deleteMessage, setDeleteMessage] = useState('')
  const dialogRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!showForm) return
    const previousFocus = document.activeElement as HTMLElement | null
    const dialog = dialogRef.current
    dialog?.querySelector<HTMLInputElement>('input')?.focus()
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { setShowForm(false); return }
      if (event.key !== 'Tab' || !dialog) return
      const controls = Array.from(dialog.querySelectorAll<HTMLElement>('button:not(:disabled), input, [tabindex="0"]'))
      const first = controls[0]
      const last = controls.at(-1)
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => { document.removeEventListener('keydown', handleKeyDown); if (previousFocus?.isConnected) previousFocus.focus() }
  }, [showForm])
  const create = useMutation({ mutationFn: api.createProject, onSuccess: project => {
    client.invalidateQueries({ queryKey: ['projects'] })
    client.invalidateQueries({ queryKey: ['dashboard'] })
    setShowForm(false)
    setName('')
    navigate(`/projects/${project.id}/sources`)
  } })
  const submit = (event: FormEvent) => { event.preventDefault(); if (name.trim().length >= 2) create.mutate(name.trim()) }
  return <div className="page-stack">
    {deleteMessage && <p role="status">{deleteMessage}</p>}
    {deletingProject && <DeleteDialog projectId={deletingProject} onClose={() => setDeletingProject(null)} onDeleted={(_, pending) => {
      client.removeQueries({ predicate: query => ['project', 'sources', 'preview', 'project-runs', 'db-connections', 'airflow-exports', 'airflow-export', 'db-tables', 'db-preview'].includes(String(query.queryKey[0])) && query.queryKey[1] === deletingProject })
      setDeletingProject(null); setDeleteMessage(pending ? 'Проект удалён. Часть локальных копий пока занята другой программой.' : 'Проект удалён.')
    }} />}
    <div className="page-heading"><div><div className="eyebrow">РАБОЧИЕ ОБЛАСТИ</div><h1>Проекты</h1><p>Все файлы, задачи и результаты проекта хранятся вместе.</p></div><button className="button button-primary" onClick={() => setShowForm(true)}><Plus size={17} /> Создать проект</button></div>
    {showForm && <div className="modal-backdrop" onClick={() => setShowForm(false)}><div ref={dialogRef} className="modal-card" role="dialog" aria-modal="true" aria-labelledby="create-title" onClick={event => event.stopPropagation()}><div className="modal-icon"><FolderPlus size={22} /></div><h2 id="create-title">Новый проект</h2><p>Дайте проекту понятное имя, чтобы его было легко найти.</p><form onSubmit={submit}><label className="form-label" htmlFor="project-name">Название проекта</label><input id="project-name" className="input" name="project-name" autoComplete="off" aria-describedby="project-name-hint" placeholder="Например, аналитика заказов…" value={name} onChange={event => setName(event.target.value)} maxLength={80} /><p className="field-hint" id="project-name-hint">От 2 до 80 символов. Например, тема анализа или название команды.</p><div className="modal-actions"><button type="button" className="button button-secondary" onClick={() => setShowForm(false)}>Отмена</button><button className="button button-primary" disabled={name.trim().length < 2 || create.isPending}>{create.isPending ? 'Создаём…' : 'Создать проект'}</button></div>{create.isError && <div className="inline-error" role="alert"><ActionError error={create.error} /></div>}</form></div></div>}
    {projects.isPending ? <LoadingState /> : projects.isError ? <ErrorState error={projects.error} onRetry={() => projects.refetch()} /> : projects.data.length ? <div className="project-grid">{projects.data.map(project => <article className="project-card-container" key={project.id}><Link to={`/projects/${project.id}/sources`} className="project-card"><div className="project-card-top"><div className="project-card-icon"><Boxes size={22} /></div><ArrowRight size={18} className="project-card-arrow" /></div><h2 title={project.name}>{project.name}</h2><p>Файлы и история обработки</p><div className="project-card-meta"><span><Database size={15} /> {project.source_count ?? 0} источника</span><span><GitBranch size={15} /> {project.run_count ?? 0} запусков</span></div><div className="project-card-date">Создан {new Date(project.created_at).toLocaleDateString('ru-RU')}</div></Link><button className="button button-small project-card-delete" aria-label={`Удалить проект ${project.name}`} onClick={() => setDeletingProject(project.id)}><Trash2 size={15} /> Удалить</button></article>)}</div> : <EmptyState icon={<Boxes size={28} />} title="Создайте первый проект" text="В нём можно загрузить CSV или добавить демонстрационные данные заказов." action={<button className="button button-primary" onClick={() => setShowForm(true)}>Создать проект</button>} />}
  </div>
}
