import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowRight, Boxes, Database, FolderPlus, GitBranch, Plus } from 'lucide-react'
import { useState, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { api } from '../api'
import { EmptyState, ErrorState, LoadingState } from '../components/PageState'

export default function Projects() {
  const projects = useQuery({ queryKey: ['projects'], queryFn: api.projects })
  const client = useQueryClient()
  const navigate = useNavigate()
  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const create = useMutation({ mutationFn: api.createProject, onSuccess: project => {
    client.invalidateQueries({ queryKey: ['projects'] })
    client.invalidateQueries({ queryKey: ['dashboard'] })
    setShowForm(false)
    setName('')
    navigate(`/projects/${project.id}/sources`)
  } })
  const submit = (event: FormEvent) => { event.preventDefault(); if (name.trim().length >= 2) create.mutate(name.trim()) }
  return <div className="page-stack">
    <div className="page-heading"><div><div className="eyebrow">РАБОЧИЕ ОБЛАСТИ</div><h1>Проекты</h1><p>Каждый проект хранит свои источники, спецификации и историю проверок.</p></div><button className="button button-primary" onClick={() => setShowForm(true)}><Plus size={17} /> Создать проект</button></div>
    {showForm && <div className="modal-backdrop" onClick={() => setShowForm(false)}><div className="modal-card" role="dialog" aria-modal="true" aria-labelledby="create-title" onClick={event => event.stopPropagation()}><div className="modal-icon"><FolderPlus size={22} /></div><h2 id="create-title">Новый проект</h2><p>Назовите рабочую область для источников и запусков.</p><form onSubmit={submit}><label className="form-label" htmlFor="project-name">Название проекта</label><input id="project-name" autoFocus className="input" placeholder="Например, Аналитика заказов" value={name} onChange={event => setName(event.target.value)} maxLength={80} /><div className="modal-actions"><button type="button" className="button button-secondary" onClick={() => setShowForm(false)}>Отмена</button><button className="button button-primary" disabled={name.trim().length < 2 || create.isPending}>{create.isPending ? 'Создаём…' : 'Создать проект'}</button></div>{create.isError && <div className="inline-error" role="alert">{create.error.message}</div>}</form></div></div>}
    {projects.isPending ? <LoadingState /> : projects.isError ? <ErrorState error={projects.error} onRetry={() => projects.refetch()} /> : projects.data.length ? <div className="project-grid">{projects.data.map(project => <Link to={`/projects/${project.id}/sources`} className="project-card" key={project.id}><div className="project-card-top"><div className="project-card-icon"><Boxes size={22} /></div><ArrowRight size={18} className="project-card-arrow" /></div><h2 title={project.name}>{project.name}</h2><p>Локальный проект PipeVerify AI</p><div className="project-card-meta"><span><Database size={15} /> {project.source_count ?? 0} источника</span><span><GitBranch size={15} /> {project.run_count ?? 0} запусков</span></div><div className="project-card-date">Создан {new Date(project.created_at).toLocaleDateString('ru-RU')}</div></Link>)}</div> : <EmptyState icon={<Boxes size={28} />} title="Создайте первый проект" text="В нём можно загрузить CSV или добавить демонстрационные данные заказов." action={<button className="button button-primary" onClick={() => setShowForm(true)}>Создать проект</button>} />}
  </div>
}
