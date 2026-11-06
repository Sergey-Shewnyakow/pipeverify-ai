import { useQuery } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { api } from './api'

const active = (status?: string) => status === 'queued' || status === 'running'

export function useWorkspaceRun(projectId: string) {
  const [searchParams, setSearchParams] = useSearchParams()
  const runs = useQuery({
    queryKey: ['project-runs', projectId], queryFn: () => api.projectRuns(projectId),
    enabled: Boolean(projectId), refetchInterval: query =>
      query.state.data?.some(item => active(item.status)) ? 2500 : false,
  })
  const runId = searchParams.get('run') || runs.data?.[0]?.id || null
  const run = useQuery({
    queryKey: ['run', runId], queryFn: () => api.run(runId!), enabled: Boolean(runId),
    refetchInterval: query => active(query.state.data?.status) ? 1200 : false,
  })
  const activity = useQuery({
    queryKey: ['run-activity', runId], queryFn: () => api.activity(runId!),
    enabled: Boolean(runId),
    refetchInterval: active(run.data?.status) ? 1200 : false,
  })
  const detail = useQuery({
    queryKey: ['run-detail', runId, run.data?.status],
    queryFn: () => api.detail(runId!),
    enabled: Boolean(runId && run.data && !active(run.data.status)),
  })
  const setRunId = (id: string) => {
    const next = new URLSearchParams(searchParams)
    next.set('run', id)
    next.delete('node')
    setSearchParams(next)
  }
  return { runs, runId, run, activity, detail, setRunId, searchParams, setSearchParams }
}
