// 与后端 WorkbenchService.view() 返回结构对应的类型（只声明前端用到的字段）

export type ExecType = 'rule' | 'api' | 'agent' | 'human'
export type Confidence = 'high' | 'medium' | 'low'
export type Severity = 'blocking' | 'warning'
export type Owner = 'business' | 'dev'

export interface CanvasNode {
  id: string
  name: string
  execution_type: ExecType
  x: number | null
  y: number | null
  color: string | null
  step_key: string | null
  business_type: string | null
  class_id: string | null
  class_label: string | null
  kind: string | null
  role: string | null
  needs_review: boolean
  is_entry: boolean
  gaps: { blocking: number; warning: number }
  verification: VerificationStatus | 'none' | null
  reads: string[]
  writes: string[]
}

export interface CanvasEdge {
  id: string
  source: string
  target: string
  kind: 'decision' | 'outcome' | 'sequence'
  label: string | null
  condition: string | null
  is_default: boolean
  outcome: string | null
  gaps: { blocking: number; warning: number }
}

export interface Gap {
  gap_id: string
  code: string
  severity: Severity
  owner_role: Owner
  title: string
  message: string
  suggested_action: string
  node_id: string | null
  edge_id: string | null
  field: string | null
  ticket_id: string | null
  ticket_status: TicketStatus | null
}

export interface FieldMeta {
  provenance: string
  confidence: Confidence | null
  status: 'imported' | 'auto_draft' | 'ai_prefilled' | 'user_confirmed' | 'chat_applied'
  detail: string
  updated_at: string
  revision: number
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  created_at: string
  revision: number | null
  patch_labels: string[]
  proposed_ops: Record<string, unknown>[]
  proposed_labels: string[]
  ticket_ids: string[]
  intent: string | null
}

export type TicketStatus = 'open' | 'in_progress' | 'resolved'

export interface DevTicket {
  ticket_id: string
  session_id: string
  gap_id: string | null
  node_id: string | null
  title: string
  context: Record<string, any>
  status: TicketStatus
  assignee: string | null
  resolution_note: string
  verified: boolean
  spec_revision: number
  created_at: string
  updated_at: string
}

export type VerificationStatus = 'verified' | 'mock_verified' | 'failed' | 'invalidated'

export interface VerificationRecord {
  verification_id: string
  node_id: string
  capability_id: string
  operation_id: string
  status: VerificationStatus
  outcome: string | null
  status_code: number | null
  elapsed_ms: number
  request_summary: Record<string, any>
  response_summary: Record<string, any>
  note: string
  created_at: string
}

export interface PrefillProposal {
  proposal_id: string
  slot: string
  title: string
  summary: string
  node_id: string | null
  edge_id: string | null
  ops: Record<string, unknown>[]
  confidence: Confidence
  provenance: string[]
  reason: string
  conflict: boolean
  alternatives: { summary: string; provenance: string[]; confidence: Confidence }[]
  status: 'pending' | 'applied' | 'dismissed'
}

export interface SecretInfo {
  secret_ref: string
  configured: boolean
  source: string | null
  origins: string[]
  updated_at: string | null
  used_by?: string[]
  suggested_origins?: string[]
}

export interface OperationInfo {
  operation_id: string
  method: string
  path: string
  summary: string
  parameters: { name: string; in: string; required: boolean; type: string | null; description: string }[]
  responses: Record<string, string>
}

export interface CapabilityInfo {
  capability_id: string
  title: string
  url: string | null
  loaded_at: string | null
  operations: OperationInfo[]
}

// ---- Spec（只声明用到的字段）----
export interface StateField {
  name: string
  type: string
  description?: string
  enum?: unknown[]
}

export interface ApiConfig {
  capability: string
  operation_id: string
  path_params: Record<string, string>
  query_params: Record<string, string>
  result_field?: string | null
  timeout_s: number
}

export interface SpecNode {
  id: string
  name: string
  execution_type: ExecType
  needs_review?: boolean
  rule?: { assignments: { field: string; expr: string }[]; description: string }
  api?: ApiConfig
  agent?: { instruction: string; reads: string[]; writes: string[]; max_attempts: number }
  human?: { title: string; show_fields: string[]; decision_field: string }
}

export interface Capability {
  id: string
  title?: string
  base_url?: string
  auth?: string
  secret_ref?: string
  openapi_url?: string
  operations: { operation_id: string; method: string; path: string; summary?: string; path_params?: string[]; query_params?: string[] }[]
}

export interface Spec {
  revision: number
  bot: { name: string; display_name?: string; profile?: string; boundaries?: string[] }
  state_fields?: StateField[]
  graph: { entry: string; nodes: SpecNode[]; edges: { id: string; source: string; target: string }[] }
  capabilities?: Capability[]
}

export interface Upstream {
  node_uuid: string
  raw_label: string | null
  ins_name: string | null
  label_truncated: boolean
  business_type: string | null
  structural_role: { kind: string | null; role: string | null }
  ontology: { status: string; selected_object_id: string | null; class_id: string | null; class_label: string | null }
  accepted: boolean | null
  suggestion: { type: ExecType; confidence: Confidence; reason: string }
  review_reasons: string[]
  properties: Record<string, unknown>
  operation_hint: string | null
}

export interface SessionView {
  session: {
    session_id: string
    workflow_id: string
    title: string
    sample: string | null
    revision: number
    created_at: string
    updated_at: string
    openapi_url: string | null
    compiled: { bot_name: string; spec_revision: number; spec_hash: string; session_revision: number; compiled_at: string } | null
    has_history: boolean
    has_custom_layout?: boolean
  }
  spec: Spec
  canvas: { nodes: CanvasNode[]; edges: CanvasEdge[]; entry: string }
  upstream: Record<string, Upstream>
  workflow: { name: string | null; description: string | null; source_hash: string | null; diagnostics: unknown[] }
  gaps: Gap[]
  gap_summary: { total: number; blocking: number; warning: number; business: number; dev: number }
  correction: { rate: number; changed_nodes: string[]; changed_edges: string[]; total: number; threshold: number; degraded: boolean; message: string }
  field_meta: Record<string, FieldMeta>
  verifications: Record<string, { status: VerificationStatus | 'none'; current: boolean; record: VerificationRecord | null }>
  tickets: DevTicket[]
  messages: ChatMessage[]
  prefill: PrefillProposal[]
  secrets: SecretInfo[]
  capabilities: CapabilityInfo[]
  test_hints: Record<string, Record<string, string>>
  sample_info: { key: string; title: string; description: string; has_history: boolean; credential_hint: string } | null
  provenance_labels: Record<string, string>
}

export interface SessionSummary {
  session_id: string
  workflow_id: string
  title: string
  sample: string | null
  revision: number
  created_at: string
  updated_at: string
  bot_name: string | null
}

export interface TypePreview {
  node_id: string
  node_name: string
  from_type: ExecType
  to_type: ExecType
  cleared: string[]
  added: string[]
  inputs_before: string[]
  inputs_after: string[]
  outputs_before: string[]
  outputs_after: string[]
  affected_edges: { edge_id: string; target: string; before: string; after: string }[]
  downstream_readers: { node_id: string; node_name: string; fields: string[] }[]
  warnings: string[]
}

export interface TraceEvent {
  event: string
  node?: string
  execution_type?: string
  elapsed_ms?: number
  status_code?: number | null
  outcome?: string
  operation_id?: string
  from_node?: string
  to?: string
  edge?: string
  edge_kind?: string
  condition?: string
  error?: string
  [key: string]: unknown
}

export interface InterruptRequest {
  node_id: string
  title: string
  payload: Record<string, unknown>
  payload_hash: string
}

export interface RunResult {
  bot_name: string
  thread_id: string
  run_id: string
  status: 'completed' | 'interrupted'
  reply: string | null
  state: Record<string, unknown>
  interrupts: InterruptRequest[]
  trace: TraceEvent[]
  elapsed_ms: number
}

export type Selection = { kind: 'node'; id: string } | { kind: 'edge'; id: string } | null

export type CenterTab = 'gaps' | 'prefill' | 'secrets' | 'tickets' | 'bot' | 'spec'

export interface OntologyGroup {
  key: string
  classId: string | null
  label: string
  bound: boolean
  color: string
  defaultExecType: ExecType
  nodes: CanvasNode[]
}
