export type CheckStatus = 'passed' | 'violation' | 'not_applicable' | 'not_executed' | 'infrastructure_error'

export interface LlmCall {
  id: string; agent: string; provider: string | null; model: string | null;
  fallback_reason?: string | null;
  cost_usd?: string | null; usage_estimated?: boolean;
  started_at: string; finished_at: string | null;
  status: 'pending' | 'completed' | 'failed' | 'interrupted';
  system_prompt: string; user_payload: unknown; response: string | null;
  error_code: string | null; duration_ms: number | null;
  input_tokens: number | null; output_tokens: number | null; legacy: boolean;
}
export type RunStatus = 'queued' | 'running' | 'awaiting_confirmation' | 'needs_clarification' |
  'ready_for_verification' | 'verification_failed' | 'completed' | 'repair_refused' |
  'repair_limit_exceeded' | 'verification_incomplete' | 'cancelled' | 'failed'

export interface AgentError {
  agent: string; code: string; message: string
  details?: { location: string; message: string; type: string }[]
}

export interface ColumnSpec { name: string; type: 'integer' | 'decimal' | 'text' | 'date' | 'datetime'; nullable: boolean }
export interface DataSchema { columns: ColumnSpec[]; grain: string[] }
export interface DataSource {
  id: string; kind: 'csv' | 'table'; file: string | null; input_schema: DataSchema;
  connection_id?: string | null; namespace?: string | null; table?: string | null
}
export interface SourceItem {
  id: string; project_id: string; file: string; row_count: number; is_demo: boolean;
  created_at: string; source: DataSource
}
export interface SourcePreview { source: SourceItem; columns: ColumnSpec[]; rows: Record<string, unknown>[]; total_rows: number }
export interface DatabaseConnection {
  id: string; project_id: string; kind: 'postgresql' | 'clickhouse'; name: string;
  host: string; port: number; database: string; username: string; secure: boolean;
  has_password: boolean; created_at: string
}
export interface DatabaseTableInfo { namespace: string; table: string; columns: ColumnSpec[] }
export interface DatabaseTablePreview {
  source: DatabaseTableInfo; columns: ColumnSpec[]; rows: Record<string, unknown>[];
  sample_count: number; limited: boolean
}
export interface DatabaseRevenueResult {
  status: string; specification: PipelineSpec; verification: VerificationReport;
  expected: Record<string, unknown>[]; clickhouse: {
    table: string; generation: number; written_rows: number; read_rows: number;
    expected_total: string; observed_total: string; rows: Record<string, unknown>[]
  } | null
}
export type AirflowDagState = 'DRAFT' | 'VALIDATED' | 'TESTED' | 'APPROVED' | 'DEPLOYED'
export interface AirflowExport {
  id: string; project_id: string; pipeline_id: string; version: number; dag_id: string;
  state: AirflowDagState; schedule: string | null; specification: PipelineSpec;
  dag_source: string; source_connection_ids: Record<string, string>; sink_connection_id: string;
  sink_data_connection_id: string | null;
  validation_status: string; validation_error: string | null; test_status: string;
  test: null | { dag_run_id: string; state: string; verification_status: string | null;
    clickhouse_status: string | null; output_rows: number | null; checks_passed: number | null;
    tasks: { task_id: string; state: string; try_number: number | null }[];
    error: string | null; updated_at: string };
  approval_confirmed: boolean; deployed_path: string | null;
  history: { state: AirflowDagState; event: string; detail: string; occurred_at: string }[];
  created_at: string; updated_at: string
}
export interface Project { id: string; name: string; created_at: string; source_count?: number; run_count?: number }
export interface Requirement { id: string; text: string; evidence: string }
export interface Clarification { id: string; question: string; reason: string }
export interface RunPause {
  id: string; role: 'analyst' | 'architect' | 'developer' | 'verifier' | 'orchestrator';
  questions: Clarification[]; return_stage: 'analysis' | 'design' | 'compile' | 'verify' | 'repair';
  requirements_revision: string; specification_version: number | null;
  expected_answer: 'revised_task' | 'question_answers' | 'contract_decision' | 'verify' | 'repair'
}
export interface ClarificationReply {
  pause_id: string; answers?: Record<string, string>; revised_task?: string
}
export interface RequirementsSpec {
  request_id: string; original_text: string; sources: DataSource[];
  requirements: Requirement[]; clarifications: Clarification[]
  clarification_answers?: { question_id: string; question: string; answer: string }[]
}
export interface Operation {
  id: string; kind: string; inputs: string[]; output_schema: DataSchema;
  requirement_ids: string[]; [key: string]: unknown
}
export interface Contract {
  id: string; scope: 'local' | 'cross_stage' | 'metamorphic'; rule: string;
  target: string; related_nodes: string[]; requirement_ids: string[];
  provenance: { status: string; origin: string; evidence: string; confirmed_by?: string | null }
}
export interface PipelineSpec {
  format_version: string; id: string; sources: DataSource[]; operations: Operation[];
  dependencies: { upstream: string; downstream: string; position: number }[];
  target: { id: string; operation_id: string; output_schema: DataSchema };
  requirements: { id: string; text: string }[]; contracts: Contract[]
}
export interface VerificationCheck {
  id: string; status: CheckStatus; kind: string; detail: string;
  contract_id: string | null; task_ids: string[]; requirement_ids: string[];
  expected: unknown; observed: unknown
}
export interface VerificationReport {
  pipeline_id: string; format_version: string | null; status: CheckStatus; result: Record<string, unknown>[];
  checks: VerificationCheck[]; sql: string | null; stage_row_counts: Record<string, number>
}
export interface StockDemo {
  mode: 'deterministic_fixture'; scenario: 'stock_ledger';
  specification: PipelineSpec; report: VerificationReport
}
export interface TraceEvent { sequence: number; agent: string; event: string; detail: string; occurred_at?: string }
export interface AgentActivityEvent {
  id: number; run_id: string; agent: string; event: string; detail: string;
  model: string | null; duration_ms: number | null;
  input_tokens: number | null; output_tokens: number | null;
  cost_usd: string | null; error_code: string | null; occurred_at: string
}
export interface AgentMetric {
  agent: string; duration_ms: number; requests: number; errors: number;
  input_tokens: number; output_tokens: number; cost_usd: string | null
}
export interface RepairProposal { based_on_check_id: string; explanation: string; patch: Record<string, unknown> | null; clarifications: Clarification[] }
export interface CycleAttempt {
  attempt: number; version: number; status: string;
  developer: { status: string; sql: string | null; stage_sql: Record<string, string> };
  report: VerificationReport | null; repair: RepairProposal | null;
  violated_contract_ids: string[];
  counterexamples: { check_id: string; contract_id: string | null; task_ids: string[];
    message: string; expected: unknown; observed: unknown }[];
  errors: AgentError[]
}
export interface OrchestrationResult {
  prior_branches?: OrchestrationResult[]
  status: RunStatus; requirements: RequirementsSpec | null;
  repair_outcome?: 'success' | 'partial' | 'unrepairable' | 'needs_clarification' | null;
  failure_kind?: 'model_error' | 'response_error' | 'pipeline_error' | null;
  architecture: { pipeline: PipelineSpec; decisions: { decision: string; rationale: string; requirement_ids: string[] }[] } | null;
  versions: { version: number; reason: string; specification: PipelineSpec }[];
  attempts: CycleAttempt[]; trace: TraceEvent[]; metrics: AgentMetric[];
  errors: AgentError[]
}
export interface ContractDecision {
  revision: string
  accept: boolean
}
export interface ContractReview {
  revision: string
  applicability: string
  rules: { kind: 'filter' | 'join' | 'formula' | 'group' | 'select' | 'distinct'; expression: string; requirement_ids: string[]; description?: string | null }[]
  gaps: string[]
  decision: ContractDecision | null
  binding_error: string | null
}
export type LlmMode = 'qwen' | 'deepseek' | 'hybrid'

export interface RunSummary {
  llm_mode?: LlmMode | null
  run_version?: number
  can_resume?: boolean
  remaining_budget?: { repairs: number; requests: number | null; tokens: number | null; seconds: number | null; cost_usd: string | null }

  pause?: RunPause | null
  contract_review?: ContractReview | null
  id: string; project_id: string; project_name: string | null; task_text: string;
  source_ids: string[]; mode: 'demo_fixture' | 'mock_uploaded' | 'llm'; demo_fault: string | null;
  status: RunStatus; phase: string; trace: TraceEvent[]; requirements: RequirementsSpec | null;
  verification_state?: 'verified' | 'check_failed' | 'inconclusive' | 'not_tested';
  errors: AgentError[];
  failure_kind?: 'model_error' | 'response_error' | 'pipeline_error' | null;
  attempt_count: number; version_count: number; check_count: number; violation_count: number;
  error: string | null; created_at: string; updated_at: string; max_repair_attempts: number;
  defer_verification?: boolean
}
export interface Capabilities {
  llm_modes?: Record<LlmMode, boolean>;
  provider: string; llm_available: boolean; demo_available: boolean;
  fallback_available?: boolean;
  real_available?: boolean; demo_text: string; stock_text?: string;
  max_upload_bytes: number; supported_operations: string[]
}
export interface DashboardData {
  projects: Project[]; recent_runs: RunSummary[];
  project_count: number; run_count: number; passed_count: number
}
