import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { Activity, ArrowRight, Boxes, ChevronDown, ChevronRight, Code2, Database, Gauge, GitBranch, Layers3, MessageSquare, Moon, ShieldCheck, Sun } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { BrowserRouter, Link, Navigate, Route, Routes, useLocation, useSearchParams } from 'react-router-dom'
import { api } from './api'
import Dashboard from './pages/Dashboard'
import Projects from './pages/Projects'
import Sources from './pages/Sources'
import Builder from './pages/Builder'
import Verification from './pages/Verification'
import Agents from './pages/Agents'
import Results from './pages/Results'
import LlmCalls from './pages/LlmCalls'
import { statusLabel } from './components/StatusBadge'

export const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, staleTime: 3000 } } })

const workspaceLinks = [
  { segment: 'sources', label: 'Источники данных', icon: Database },
  { segment: 'builder', label: 'Конструктор', icon: GitBranch },
  { segment: 'verification', label: 'Центр проверок', icon: ShieldCheck },
  { segment: 'agents', label: 'Активность агентов', icon: Activity },
  { segment: 'llm', label: 'Запросы и ответы LLM', icon: MessageSquare },
  { segment: 'results', label: 'Результаты', icon: Code2 },
]

function Shell() {
  const location = useLocation()
  const [searchParams, setSearchParams] = useSearchParams()
  const projectId = location.pathname.match(/^\/projects\/([^/]+)/)?.[1] || null
  const [theme, setTheme] = useState<'light' | 'dark'>(() =>
    localStorage.getItem('pipeverify:theme') === 'dark' ? 'dark' : 'light')
  useEffect(() => {
    document.documentElement.dataset.theme = theme
    localStorage.setItem('pipeverify:theme', theme)
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', theme === 'dark' ? '#101825' : '#f6f8fc')
  }, [theme])
  useEffect(() => { if (projectId) localStorage.setItem('pipeverify:lastProject', projectId) }, [projectId])
  const project = useQuery({ queryKey: ['project', projectId], queryFn: () => api.project(projectId!), enabled: Boolean(projectId) })
  const capabilities = useQuery({ queryKey: ['capabilities'], queryFn: api.capabilities })
  const runs = useQuery({ queryKey: ['project-runs', projectId], queryFn: () => api.projectRuns(projectId!), enabled: Boolean(projectId) })
  const runId = searchParams.get('run') || runs.data?.[0]?.id
  const pageTitle = useMemo(() => {
    if (location.pathname === '/') return 'Обзор'
    if (location.pathname === '/projects') return 'Проекты'
    return workspaceLinks.find(item => location.pathname.endsWith(`/${item.segment}`))?.label || 'Проект'
  }, [location.pathname])
  const contextProject = projectId || localStorage.getItem('pipeverify:lastProject')
  const navHref = (segment: string) => contextProject ? `/projects/${contextProject}/${segment}${runId ? `?run=${runId}` : ''}` : '/projects'

  return <div className="app-shell">
    <a className="skip-link" href="#main-content">Перейти к содержимому</a>
    <aside className="sidebar">
      <Link to="/" className="brand"><span className="brand-mark" aria-hidden="true"><span /></span><span><strong>PipeVerify<span className="brand-ai"> AI</span></strong><small>Данные под контролем</small></span></Link>
      <div className="sidebar-section-label">РАБОЧАЯ ОБЛАСТЬ</div>
      <nav className="sidebar-nav" aria-label="Главная навигация">
        <Link to="/" aria-current={location.pathname === '/' ? 'page' : undefined} className={`nav-link ${location.pathname === '/' ? 'active' : ''}`}><Gauge size={18} />Обзор</Link>
        <Link to="/projects" aria-current={location.pathname === '/projects' ? 'page' : undefined} className={`nav-link ${location.pathname === '/projects' ? 'active' : ''}`}><Boxes size={18} />Проекты</Link>
      </nav>
      <div className="sidebar-section-label sidebar-section-space">ТЕКУЩИЙ ПРОЕКТ</div>
      <nav className="sidebar-nav" aria-label="Навигация проекта">
        {workspaceLinks.map(item => <Link key={item.segment} to={navHref(item.segment)}
          aria-current={location.pathname.endsWith(`/${item.segment}`) ? 'page' : undefined}
          className={`nav-link ${location.pathname.endsWith(`/${item.segment}`) ? 'active' : ''}`}>
          <item.icon size={18} />{item.label}
        </Link>)}
      </nav>
      <div className="sidebar-bottom">
        <div className="engine-tile"><ShieldCheck size={20} aria-hidden="true" /><div><strong>Независимая проверка</strong><small>Сверяем результат с правилами</small></div></div>
        <div className="sidebar-version">PIPEVERIFY AI <span>v0.1 · WEB</span></div>
      </div>
    </aside>

    <div className="main-column">
      <header className="topbar">
        <div className="breadcrumbs"><Link to="/">Рабочая область</Link><ChevronRight size={14} />{projectId && <><Link to="/projects">Проекты</Link><ChevronRight size={14} /><span className="breadcrumb-project" title={project.data?.name}>{project.data?.name || 'Проект'}</span><ChevronRight size={14} /></>}<strong>{pageTitle}</strong></div>
        <div className="topbar-actions">
          {projectId && runs.data?.length ? <label className="run-picker"><Layers3 size={15} /><select aria-label="Выбрать запуск" value={runId || ''} onChange={event => {
            const next = new URLSearchParams(searchParams)
            next.set('run', event.target.value)
            setSearchParams(next)
          }}>{runs.data.map(item => <option key={item.id} value={item.id}>{new Date(item.created_at).toLocaleString('ru-RU')} · {statusLabel(item.status)}</option>)}</select><ChevronDown size={13} /></label> : null}
          <span className={`provider-pill ${capabilities.data?.llm_available ? 'provider-live' : ''}`} title="Доступность модели. Режим задачи выбирается в конструкторе."><span />{capabilities.data?.llm_available ? 'LLM настроена' : 'Демо-режим'}</span>
          <button className="icon-button theme-button" aria-label={theme === 'light' ? 'Включить тёмную тему' : 'Включить светлую тему'} onClick={() => setTheme(theme === 'light' ? 'dark' : 'light')}>
            {theme === 'light' ? <Moon size={18} /> : <Sun size={18} />}
          </button>
        </div>
      </header>
      <main className="content-area" id="main-content" tabIndex={-1}>
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/projects" element={<Projects />} />
          <Route path="/projects/:projectId" element={<Navigate to="sources" replace />} />
          <Route path="/projects/:projectId/sources" element={<Sources />} />
          <Route path="/projects/:projectId/builder" element={<Builder />} />
          <Route path="/projects/:projectId/verification" element={<Verification />} />
          <Route path="/projects/:projectId/agents" element={<Agents />} />
          <Route path="/projects/:projectId/llm" element={<LlmCalls />} />
          <Route path="/projects/:projectId/results" element={<Results />} />
          <Route path="*" element={<div className="not-found"><h2>Страница не найдена</h2><Link to="/" className="button button-primary">На обзор <ArrowRight size={16} /></Link></div>} />
        </Routes>
      </main>
    </div>
  </div>
}

export default function App() {
  return <QueryClientProvider client={queryClient}><BrowserRouter><Shell /></BrowserRouter></QueryClientProvider>
}
