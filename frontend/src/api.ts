// 平台 REST API 客户端（同源；配置了 API_TOKEN 时从 localStorage 取令牌）
import type { RunResult, SessionSummary, SessionView, TypePreview, VerificationRecord } from './types'

const TOKEN_KEY = 'agentgenerator.api_token'

export class ApiError extends Error {
  status: number
  detail: unknown
  constructor(status: number, detail: unknown) {
    super(ApiError.describe(detail, status))
    this.status = status
    this.detail = detail
  }
  static describe(detail: unknown, status: number): string {
    if (typeof detail === 'string') return detail
    if (detail && typeof detail === 'object') {
      const d = detail as Record<string, unknown>
      if (typeof d.message === 'string') return d.message
      if (Array.isArray(detail)) return detail.map((x) => (x as { msg?: string }).msg ?? JSON.stringify(x)).join('；')
    }
    return `请求失败（HTTP ${status}）`
  }
}

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) ?? ''
}

export function setToken(token: string): void {
  if (token) localStorage.setItem(TOKEN_KEY, token)
  else localStorage.removeItem(TOKEN_KEY)
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {}
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const token = getToken()
  if (token) headers.Authorization = `Bearer ${token}`
  const resp = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) })
  const text = await resp.text()
  let data: unknown = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = text
  }
  if (!resp.ok) {
    const detail = data && typeof data === 'object' && 'detail' in (data as object) ? (data as { detail: unknown }).detail : data
    throw new ApiError(resp.status, detail)
  }
  return data as T
}

type WithSession<T = object> = T & { session: SessionView }

export const api = {
  health: () => request<{ status: string; llm_model: string; auth_required: boolean; builder_llm: boolean }>('GET', '/api/health'),
  samples: () => request<{ key: string; title: string; description: string }[]>('GET', '/api/samples'),
  listSessions: () => request<SessionSummary[]>('GET', '/api/sessions'),
  getSession: (sid: string) => request<SessionView>('GET', `/api/sessions/${sid}`),
  createSession: (body: { sample?: string; workflow?: unknown; workflow_id?: string; openapi_url?: string; title?: string }) =>
    request<SessionView>('POST', '/api/sessions', body),
  deleteSession: (sid: string) => request<{ deleted: string }>('DELETE', `/api/sessions/${sid}`),

  patch: (sid: string, base_revision: number, ops: unknown[], opts: { dry_run?: boolean; source?: 'user' | 'chat_ai' } = {}) =>
    request<WithSession<{ revision: number; labels: string[]; invalidated_nodes: string[] }>>('POST', `/api/sessions/${sid}/patches`, {
      base_revision,
      ops,
      ...opts,
    }),
  saveLayout: (
    sid: string,
    body: { positions?: Record<string, { x: number; y: number }>; reset?: boolean; include_session?: boolean },
  ) =>
    request<{ has_custom_layout: boolean; positions?: Record<string, { x: number; y: number }>; session?: SessionView }>(
      'PATCH',
      `/api/sessions/${sid}/layout`,
      body,
    ),
  typePreview: (sid: string, nodeId: string, to: string) =>
    request<TypePreview>('GET', `/api/sessions/${sid}/nodes/${nodeId}/type-preview?to=${encodeURIComponent(to)}`),

  prefill: (sid: string, body: { openapi_url?: string; use_llm?: boolean; apply_high_confidence?: boolean; base_revision?: number }) =>
    request<WithSession<{ loaded_capability: string | null; groups: Record<string, string[]>; applied: string[]; failed: { proposal_id: string; error: string }[]; llm_used: boolean }>>(
      'POST',
      `/api/sessions/${sid}/prefill`,
      body,
    ),
  applyPrefill: (sid: string, body: { base_revision: number; proposal_ids?: string[]; dismiss_ids?: string[]; min_confidence?: 'high' }) =>
    request<WithSession<{ applied: string[]; failed: { proposal_id: string; error: string }[] }>>('POST', `/api/sessions/${sid}/prefill/apply`, body),

  chat: (sid: string, body: { message: string; base_revision?: number; node_id?: string | null; mode?: 'apply' | 'preview' }) =>
    request<WithSession<{ applied: string[] }>>('POST', `/api/sessions/${sid}/chat`, body),

  testCall: (sid: string, nodeId: string, params: Record<string, string>) =>
    request<WithSession<{ verification: VerificationRecord }>>('POST', `/api/sessions/${sid}/nodes/${nodeId}/test-call`, { params }),

  createTicket: (sid: string, body: { gap_id?: string; node_id?: string; title?: string }) =>
    request<WithSession<{ created: boolean }>>('POST', `/api/sessions/${sid}/tickets`, body),
  updateTicket: (sid: string, tid: string, body: { status?: string; assignee?: string; resolution_note?: string }) =>
    request<WithSession>('PATCH', `/api/sessions/${sid}/tickets/${tid}`, body),

  putSecret: (ref: string, value: string, opts?: { session_id?: string; origins?: string[] }) =>
    request<{ secret_ref: string; configured: boolean; origins: string[] }>('PUT', `/api/secrets/${ref}`, {
      value,
      ...(opts?.session_id ? { session_id: opts.session_id } : {}),
      ...(opts?.origins?.length ? { origins: opts.origins } : {}),
    }),

  compile: (sid: string, opts?: { force?: boolean; message?: string; base_revision?: number }) =>
    request<WithSession<{ bot_name: string; revision: number; spec_hash: string }>>('POST', `/api/sessions/${sid}/compile`, opts ?? {}),
  diff: (sid: string, against: 'baseline' | 'compiled') =>
    request<{ text_diff: string; spec_yaml: string; changed_nodes: string[]; changed_edges: string[]; added_fields: string[]; removed_fields: string[]; other_changes: string[] }>(
      'GET',
      `/api/sessions/${sid}/diff?against=${against}`,
    ),

  run: (bot: string, user_input: string, thread_id: string) => request<RunResult>('POST', `/api/bots/${bot}/runs`, { user_input, thread_id }),
  resume: (bot: string, thread_id: string, value: { approved: boolean; payload_hash: string; comment?: string }) =>
    request<RunResult>('POST', `/api/bots/${bot}/runs/${thread_id}/resume`, { value }),
}
