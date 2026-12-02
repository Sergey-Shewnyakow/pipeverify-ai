import type { AirflowExport, Capabilities, OrchestrationResult, PipelineSpec, Project, RunSummary, SourceItem, VerificationReport } from '../types'

const orders = { columns: [
  { name: 'order_id', type: 'integer' as const, nullable: false },
  { name: 'customer_id', type: 'integer' as const, nullable: false },
  { name: 'status', type: 'text' as const, nullable: false },
], grain: ['order_id'] }
const items = { columns: [
  { name: 'order_id', type: 'integer' as const, nullable: false },
  { name: 'product', type: 'text' as const, nullable: false },
  { name: 'quantity', type: 'integer' as const, nullable: false },
  { name: 'unit_price', type: 'decimal' as const, nullable: false },
], grain: [] as string[] }
const revenue = { columns: [
  { name: 'customer_id', type: 'integer' as const, nullable: false },
  { name: 'revenue', type: 'decimal' as const, nullable: false },
], grain: ['customer_id'] }

export const project: Project = { id: 'p1', name: 'Аналитика заказов', created_at: '2026-10-09T10:00:00Z', source_count: 2, run_count: 1 }
export const sources: SourceItem[] = [
  { id: 'orders', project_id: 'p1', file: 'orders.csv', row_count: 3, is_demo: true, created_at: project.created_at,
    source: { id: 'orders', kind: 'csv', file: 'orders.csv', input_schema: orders } },
  { id: 'order_items', project_id: 'p1', file: 'order_items.csv', row_count: 4, is_demo: true, created_at: project.created_at,
    source: { id: 'order_items', kind: 'csv', file: 'order_items.csv', input_schema: items } },
]
export const capabilities: Capabilities = {
  provider: 'mock', llm_available: false, demo_available: true,
  demo_text: 'Рассчитать сумму выручки по каждому клиенту, используя только оплаченные заказы. Стоимость позиции определяется как quantity * unit_price.',
  max_upload_bytes: 1000000, supported_operations: ['read', 'filter', 'join', 'aggregate'],
}
export const spec: PipelineSpec = {
  format_version: '1.0', id: 'paid_orders_revenue_v1',
  sources: sources.map(item => item.source),
  operations: [
    { id: 'read_orders', kind: 'read', inputs: ['orders'], output_schema: orders, requirement_ids: [] },
    { id: 'read_items', kind: 'read', inputs: ['order_items'], output_schema: items, requirement_ids: [] },
    { id: 'paid_orders', kind: 'filter', inputs: ['read_orders'], output_schema: orders,
      requirement_ids: ['paid_only'], column: 'status', equals: 'paid' },
    { id: 'joined_items', kind: 'join', inputs: ['paid_orders', 'read_items'], output_schema: { columns: [...orders.columns, ...items.columns.slice(1)], grain: [] },
      requirement_ids: ['paid_only'], left_on: 'order_id', right_on: 'order_id', how: 'inner' },
    { id: 'customer_revenue', kind: 'aggregate', inputs: ['joined_items'], output_schema: revenue,
      requirement_ids: ['customer_total'], by: ['customer_id'], aggregates: [{ function: 'sum', column: 'line_amount', alias: 'revenue' }] },
  ],
  dependencies: [
    { upstream: 'orders', downstream: 'read_orders', position: 0 },
    { upstream: 'order_items', downstream: 'read_items', position: 0 },
    { upstream: 'read_orders', downstream: 'paid_orders', position: 0 },
    { upstream: 'paid_orders', downstream: 'joined_items', position: 0 },
    { upstream: 'read_items', downstream: 'joined_items', position: 1 },
    { upstream: 'joined_items', downstream: 'customer_revenue', position: 0 },
  ],
  target: { id: 'revenue_output', operation_id: 'customer_revenue', output_schema: revenue },
  requirements: [{ id: 'paid_only', text: 'Использовать только оплаченные заказы' }],
  contracts: [{ id: 'paid_revenue', scope: 'cross_stage', rule: 'paid_revenue', target: 'customer_revenue',
    related_nodes: ['orders', 'order_items', 'customer_revenue'], requirement_ids: ['paid_only'],
    provenance: { origin: 'user', status: 'confirmed', evidence: 'explicit request' } }],
}
export const report: VerificationReport = {
  pipeline_id: spec.id, format_version: '1.0', status: 'passed',
  result: [{ customer_id: 1, revenue: '55000.00' }],
  checks: [
    { id: 'schema_paid_orders', status: 'passed', kind: 'output_schema', detail: 'Schema valid',
      contract_id: null, task_ids: ['paid_orders'], requirement_ids: [], expected: null, observed: null },
    { id: 'paid_revenue', status: 'passed', kind: 'cross_stage_contract', detail: 'Revenue matches source oracle',
      contract_id: 'paid_revenue', task_ids: ['customer_revenue'], requirement_ids: ['paid_only'],
      expected: [{ customer_id: 1, revenue: '55000.00' }], observed: [{ customer_id: 1, revenue: '55000.00' }] },
  ], sql: 'SELECT customer_id, SUM(line_amount) AS revenue FROM paid_orders GROUP BY customer_id',
  stage_row_counts: { paid_orders: 2, customer_revenue: 1 },
}
export const run: RunSummary = {
  id: 'r1', project_id: 'p1', project_name: project.name, task_text: capabilities.demo_text,
  source_ids: ['orders', 'order_items'], mode: 'demo_fixture', demo_fault: null,
  status: 'completed', phase: 'finished',
  trace: [
    { sequence: 1, agent: 'analyst', event: 'completed', detail: 'awaiting_confirmation' },
    { sequence: 2, agent: 'architect', event: 'completed', detail: 'ready' },
    { sequence: 3, agent: 'developer', event: 'compiled', detail: 'version 0' },
    { sequence: 4, agent: 'orchestrator', event: 'verification_finished', detail: 'passed' },
  ], requirements: { request_id: 'r1', original_text: capabilities.demo_text, sources: sources.map(item => item.source),
    requirements: [{ id: 'paid_only', text: 'Использовать только оплаченные заказы', evidence: 'только оплаченные заказы' }], clarifications: [] },
  errors: [], attempt_count: 1, version_count: 1, check_count: 2, violation_count: 0,
  error: null, created_at: project.created_at, updated_at: project.created_at, max_repair_attempts: 3,
}
export const detail: OrchestrationResult = {
  status: 'completed', requirements: run.requirements, architecture: { pipeline: spec, decisions: [] },
  versions: [{ version: 0, reason: 'initial architecture', specification: spec }],
  attempts: [{ attempt: 0, version: 0, status: 'passed', developer: { status: 'compiled', sql: report.sql, stage_sql: { paid_orders: 'SELECT * FROM read_orders WHERE status = \'paid\'' } }, report, repair: null, errors: [], counterexamples: [], violated_contract_ids: [] }],
  trace: run.trace, metrics: [{ agent: 'analyst', duration_ms: 12, requests: 1, errors: 0, input_tokens: 0, output_tokens: 0, cost_usd: '0' }], errors: [],
}

export const airflowExport: AirflowExport = {
  id: 'airflow_export_1', project_id: 'p1', pipeline_id: spec.id, version: 1,
  dag_id: 'pv_revenue_v1_12345678', state: 'TESTED', schedule: '@daily', specification: spec,
  dag_source: 'from airflow.sdk import DAG, task\n# generated test fixture',
  source_connection_ids: { orders: 'pv_orders', order_items: 'pv_items' },
  sink_connection_id: 'pv_clickhouse', sink_data_connection_id: 'ch-saved',
  validation_status: 'passed', validation_error: null,
  test_status: 'passed', test: { dag_run_id: 'manual__test', state: 'success',
    verification_status: 'passed', clickhouse_status: 'verified', output_rows: 1,
    checks_passed: 12, tasks: [{ task_id: 'op_customer_revenue_abcd1234', state: 'success', try_number: 1 }],
    error: null, updated_at: project.created_at }, approval_confirmed: false, deployed_path: null,
  history: [{ state: 'DRAFT', event: 'dag_generated', detail: 'Generated from verified PipelineSpec', occurred_at: project.created_at },
    { state: 'TESTED', event: 'airflow_test_passed', detail: 'Verification and ClickHouse read-back passed', occurred_at: project.created_at }],
  created_at: project.created_at, updated_at: project.created_at,
}

export function apiFixture(path: string) {
  if (path === '/api/capabilities') return capabilities
  if (path === '/api/health') return { status: 'ok' }
  if (path === '/api/dashboard') return { projects: [project], recent_runs: [run], project_count: 1, run_count: 1, passed_count: 1 }
  if (path === '/api/projects') return [project]
  if (path === '/api/projects/p1') return project
  if (path === '/api/projects/p1/db-connections') return []
  if (path === '/api/projects/p1/airflow/exports') return []
  if (path === '/api/projects/p1/airflow/exports/airflow_export_1') return airflowExport
  if (path === '/api/projects/p1/sources') return sources
  if (path === '/api/projects/p1/sources/orders/preview') return { source: sources[0], columns: orders.columns, rows: [{ order_id: 101, customer_id: 1, status: 'paid' }], total_rows: 3 }
  if (path === '/api/projects/p1/runs') return [run]
  if (path === '/api/runs/r1') return run
  if (path === '/api/runs/r1/activity') return []
  if (path === '/api/runs/r1/llm-calls') return []
  if (path === '/api/runs/r1/detail') return detail
  if (path === '/api/runs/r1/spec') return spec
  if (path === '/api/runs/r1/report') return report
  if (path === '/api/runs/r1/result') return { status: 'passed', rows: report.result }
  if (path === '/api/runs/r1/sql') return { sql: report.sql, stage_sql: {} }
  throw new Error(`Missing test fixture for ${path}`)
}
