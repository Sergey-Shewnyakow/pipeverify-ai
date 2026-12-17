import type { ClarificationReply, ContractDecision, LlmCall, LlmMode } from './types'
import type { AgentActivityEvent, AirflowExport, Capabilities, DashboardData, DatabaseConnection, DatabaseRevenueResult, DatabaseTablePreview, OrchestrationResult, PipelineSpec, Project, RunSummary, SourceItem, SourcePreview, StockDemo, VerificationReport } from './types'

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); this.name = 'ApiError' }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response
  try { response = await fetch(`/api${path}`, init) }
  catch { throw new ApiError(0, 'Сервер API недоступен. Проверьте, что FastAPI запущен на порту 8000.') }
  if (!response.ok) {
    let detail = `Ошибка API ${response.status}`
    try {
      const body = await response.json()
      detail = typeof body.detail === 'string' ? body.detail : detail
    } catch { /* Keep the HTTP status when the response has no JSON. */ }
    throw new ApiError(response.status, detail)
  }
  return response.json() as Promise<T>
}

const jsonBody = (value: unknown) => ({ headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) })

function runCommand(runId: string, command: string, version?: number, body?: unknown) {
  const headers: Record<string, string> = {}
  if (version !== undefined) headers['X-Run-Version'] = String(version)
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  return request<RunSummary>(`/runs/${runId}/${command}`, { method: 'POST', headers, body: JSON.stringify(body) })
}

export const api = {
  health: () => request<{ status: string }>('/health'),
  stockDemo: () => request<StockDemo>('/demos/stock'),
  capabilities: () => request<Capabilities>('/capabilities'),
  dashboard: () => request<DashboardData>('/dashboard'),
  projects: () => request<Project[]>('/projects'),
  project: (id: string) => request<Project>(`/projects/${id}`),
  createProject: (name: string) => request<Project>('/projects', { method: 'POST', ...jsonBody({ name }) }),
  deletionPreview: (projectId: string, sourceId?: string) => request<{
    name: string; source_count: number; run_count: number; blocked: boolean; token: string;
  }>(`/projects/${projectId}${sourceId ? `/sources/${encodeURIComponent(sourceId)}` : ''}/deletion`),
  deleteData: (projectId: string, token: string, sourceId?: string) => request<{
    deleted: boolean; deleted_run_ids: string[]; cleanup_pending: boolean;
  }>(`/projects/${projectId}${sourceId ? `/sources/${encodeURIComponent(sourceId)}` : ''}`,
    { method: 'DELETE', ...jsonBody({ token }) }),
  sources: (projectId: string) => request<SourceItem[]>(`/projects/${projectId}/sources`),
  demoSources: (projectId: string) => request<SourceItem[]>(`/projects/${projectId}/demo-sources`, { method: 'POST' }),
  uploadCsv: (projectId: string, file: File) => request<SourceItem>(
    `/projects/${projectId}/sources/${encodeURIComponent(file.name)}`,
    { method: 'PUT', headers: { 'Content-Type': 'text/csv' }, body: file },
  ),
  preview: (projectId: string, sourceId: string) => request<SourcePreview>(`/projects/${projectId}/sources/${sourceId}/preview`),
  dbConnections: (projectId: string) => request<DatabaseConnection[]>(`/projects/${projectId}/db-connections`),
  createDbConnection: (projectId: string, connection: Record<string, unknown>) =>
    request<DatabaseConnection>(`/projects/${projectId}/db-connections`, { method: 'POST', ...jsonBody(connection) }),
  dbTables: (projectId: string, connectionId: string, namespace = 'public') =>
    request<{ tables: string[]; namespace: string }>(`/projects/${projectId}/db-connections/${connectionId}/tables?namespace=${encodeURIComponent(namespace)}`),
  dbTablePreview: (projectId: string, connectionId: string, namespace: string, table: string) =>
    request<DatabaseTablePreview>(`/projects/${projectId}/db-connections/${connectionId}/tables/${encodeURIComponent(namespace)}/${encodeURIComponent(table)}`),
  databaseRevenue: (projectId: string, postgresql_connection_id: string,
    clickhouse_connection_id: string, namespace = 'public') =>
    request<DatabaseRevenueResult>(`/projects/${projectId}/database-demo/revenue`, {
      method: 'POST', ...jsonBody({ postgresql_connection_id, clickhouse_connection_id, namespace }),
    }),
  airflowExports: (projectId: string) => request<AirflowExport[]>(`/projects/${projectId}/airflow/exports`),
  createAirflowExport: (projectId: string, specification: PipelineSpec,
    clickhouse_connection_id: string, schedule: string | null) =>
    request<AirflowExport>(`/projects/${projectId}/airflow/exports`, {
      method: 'POST', ...jsonBody({ specification, clickhouse_connection_id, schedule }),
    }),
  airflowExport: (projectId: string, exportId: string) =>
    request<AirflowExport>(`/projects/${projectId}/airflow/exports/${exportId}`),
  validateAirflowExport: (projectId: string, exportId: string) =>
    request<AirflowExport>(`/projects/${projectId}/airflow/exports/${exportId}/validate`, { method: 'POST' }),
  testAirflowExport: (projectId: string, exportId: string) =>
    request<AirflowExport>(`/projects/${projectId}/airflow/exports/${exportId}/test`, { method: 'POST' }),
  approveAirflowExport: (projectId: string, exportId: string) =>
    request<AirflowExport>(`/projects/${projectId}/airflow/exports/${exportId}/approve`, {
      method: 'POST', ...jsonBody({ confirmed: true }),
    }),
  publishAirflowExport: (projectId: string, exportId: string) =>
    request<AirflowExport>(`/projects/${projectId}/airflow/exports/${exportId}/publish`, {
      method: 'POST', ...jsonBody({ confirmed: true }),
    }),
  airflowDagUrl: (projectId: string, exportId: string) =>
    `/api/projects/${projectId}/airflow/exports/${exportId}/dag.py`,
  projectRuns: (projectId: string) => request<RunSummary[]>(`/projects/${projectId}/runs`),
  startRun: (projectId: string, task_text: string, source_ids: string[], demo_fault: string | null,
    max_repair_attempts: number, provider_mode: 'mock' | 'real' = 'mock', defer_verification = true,
    llm_mode?: LlmMode) =>
    request<RunSummary>(`/projects/${projectId}/runs`, { method: 'POST', ...jsonBody({ task_text, source_ids, demo_fault, max_repair_attempts, provider_mode, defer_verification, ...(provider_mode === 'real' ? { llm_mode } : {}) }) }),
  confirmRun: (id: string, decision: ContractDecision, version?: number) => runCommand(id, 'confirm', version, decision),
  clarifyRun: (id: string, reply: ClarificationReply, version?: number) => runCommand(id, 'clarify', version, reply),
  verifyRun: (id: string, version?: number) => runCommand(id, 'verify', version),
  repairRun: (id: string, version?: number) => runCommand(id, 'repair', version),
  cancelRun: (id: string, version?: number) => runCommand(id, 'cancel', version),
  resumeRun: (id: string, version?: number) => runCommand(id, 'resume', version),
  run: (runId: string) => request<RunSummary>(`/runs/${runId}`),
  activity: (runId: string) => request<AgentActivityEvent[]>(`/runs/${runId}/activity`),
  llmCalls: (runId: string) => request<LlmCall[]>(`/runs/${runId}/llm-calls`),
  detail: (runId: string) => request<OrchestrationResult>(`/runs/${runId}/detail`),
  spec: (runId: string) => request<PipelineSpec>(`/runs/${runId}/spec`),
  report: (runId: string) => request<VerificationReport>(`/runs/${runId}/report`),
  result: (runId: string) => request<{ status: string; rows: Record<string, unknown>[] }>(`/runs/${runId}/result`),
  sql: (runId: string) => request<{ sql: string; stage_sql: Record<string, string> }>(`/runs/${runId}/sql`),
  artifactUrl: (runId: string) => `/api/runs/${runId}/artifact`,
  exportUrl: (runId: string, format: 'spec.json' | 'report.json' | 'pipeline.sql' | 'result.csv') => `/api/runs/${runId}/${format}`,
}
