import { useQuery } from '@tanstack/react-query'
import { ArrowRight, Boxes, CircleCheck, Clock3, GitBranch, Plus, ShieldCheck } from 'lucide-react'
import { Link } from 'react-router-dom'
import { api } from '../api'
import { EmptyState, ErrorState, LoadingState } from '../components/PageState'
import { StatusBadge } from '../components/StatusBadge'

export default function Dashboard() {
  const dashboard = useQuery({ queryKey: ['dashboard'], queryFn: api.dashboard })
  if (dashboard.isPending) return <LoadingState />
  if (dashboard.isError) return <ErrorState error={dashboard.error} onRetry={() => dashboard.refetch()} />
  const data = dashboard.data
  const active = data.recent_runs.filter(run => run.status === 'queued' || run.status === 'running').length
  return <div className="page-stack">
    <div className="page-heading"><div><div className="eyebrow">РАБОЧАЯ ПАНЕЛЬ</div><h1>Обзор платформы</h1><p>Продолжите работу с данными или создайте новый проект.</p></div><Link to="/projects" className="button button-primary"><Plus size={17} /> Новый проект</Link></div>

    <section className="hero-card"><div className="hero-copy"><span className="hero-kicker"><span className="hero-kicker-dot" /> От данных к результату</span><h2>Понятная задача.<br />Проверяемый результат.</h2><p>Загрузите данные, опишите задачу и подтвердите правила. PipeVerify подготовит план обработки и поможет проверить результат.</p><Link to="/projects" className="hero-link">Открыть проекты <ArrowRight size={17} /></Link></div><div className="hero-visual" aria-hidden="true"><div className="hero-node hero-node-a"><Boxes size={18} /><span>Источники</span></div><div className="hero-line hero-line-a" /><div className="hero-node hero-node-b"><GitBranch size={18} /><span>Обработка</span></div><div className="hero-line hero-line-b" /><div className="hero-node hero-node-c"><ShieldCheck size={18} /><span>Проверка</span></div><div className="hero-orbit hero-orbit-one" /><div className="hero-orbit hero-orbit-two" /></div></section>

    <div className="metric-grid">
      <div className="metric-card"><div className="metric-icon metric-blue"><Boxes size={20} /></div><div><span>Всего проектов</span><strong>{data.project_count}</strong><small>рабочих областей</small></div></div>
      <div className="metric-card"><div className="metric-icon metric-purple"><GitBranch size={20} /></div><div><span>Запусков</span><strong>{data.run_count}</strong><small>история конвейеров</small></div></div>
      <div className="metric-card"><div className="metric-icon metric-green"><CircleCheck size={20} /></div><div><span>Проверено</span><strong>{data.passed_count}</strong><small>из недавних запусков</small></div></div>
      <div className="metric-card"><div className="metric-icon metric-orange"><Clock3 size={20} /></div><div><span>В работе</span><strong>{active}</strong><small>активных задач</small></div></div>
    </div>

    <div className="dashboard-columns">
      <section className="surface-card"><div className="section-header"><div><h2>Проекты</h2><p>Продолжайте работу с данными</p></div><Link to="/projects" className="text-link">Все проекты <ArrowRight size={15} /></Link></div>
        {data.projects.length ? <div className="project-compact-list">{data.projects.slice(0, 4).map(project => <Link to={`/projects/${project.id}/sources`} className="project-compact" key={project.id}><div className="project-avatar">{project.name.slice(0, 1).toUpperCase()}</div><div><strong title={project.name}>{project.name}</strong><span>{project.source_count ?? 0} источника · {project.run_count ?? 0} запусков</span></div><ChevronArrow /></Link>)}</div> : <EmptyState icon={<Boxes size={25} />} title="Проектов пока нет" text="Создайте проект и загрузите CSV. Если файлов под рукой нет, можно начать с учебного примера." action={<Link to="/projects" className="button button-primary">Создать проект</Link>} />}
      </section>
      <section className="surface-card"><div className="section-header"><div><h2>Последние проверки</h2><p>Статусы запусков и результаты</p></div></div>
        {data.recent_runs.length ? <div className="recent-list">{data.recent_runs.map(run => <Link to={`/projects/${run.project_id}/verification?run=${run.id}`} className="recent-item" key={run.id}><div className="recent-icon"><ShieldCheck size={18} /></div><div className="recent-content"><strong title={run.task_text}>{run.task_text}</strong><span>{run.project_name} · {new Date(run.updated_at).toLocaleString('ru-RU')}</span></div><StatusBadge status={run.status} /></Link>)}</div> : <EmptyState icon={<ShieldCheck size={25} />} title="Проверок пока нет" text="Запустите проектирование, чтобы увидеть отчёты здесь." />}
      </section>
    </div>
  </div>
}

function ChevronArrow() { return <ArrowRight size={16} className="muted" /> }
