import type { CanvasEdge, CanvasNode, Confidence, ExecType, FieldMeta, RunResult, TraceEvent } from './types'

export const TYPE_META: Record<ExecType, { label: string; color: string; soft: string; icon: string; hint: string }> = {
  rule: { label: '规则', color: '#d97706', soft: '#fef3c7', icon: '⚖', hint: '确定性表达式判断，毫秒级、不调大模型' },
  api: { label: '接口', color: '#059669', soft: '#d1fae5', icon: '⇄', hint: '确定性调用业务接口，按成功 / 查无 / 报错分叉' },
  agent: { label: 'Agent', color: '#7c3aed', soft: '#ede9fe', icon: '✦', hint: '受控大模型：只能写声明过的字段，不能改流向' },
  human: { label: '人工', color: '#e11d48', soft: '#ffe4e6', icon: '✋', hint: '暂停等待负责人确认，确认绑定具体内容' },
}

export const OUTCOME_LABEL: Record<string, string> = {
  success: '成功',
  not_found: '查无此单',
  auth_error: '鉴权失败',
  client_error: '请求被拒',
  error: '接口报错',
}

export const CONF_LABEL: Record<Confidence, string> = { high: '高把握', medium: '中把握', low: '低把握' }

export const STATUS_LABEL: Record<string, string> = {
  imported: '上游导入',
  auto_draft: '自动草稿',
  ai_prefilled: 'AI 预填',
  user_confirmed: '人工确认',
  chat_applied: '对话修改',
}

export function edgeLabel(e: CanvasEdge): string {
  if (e.kind === 'outcome') return OUTCOME_LABEL[e.outcome ?? ''] ?? (e.label || '结果未识别')
  if (e.kind === 'decision') {
    if (e.is_default) return '兜底' + (e.label && !['否则', '其他', '其它'].includes(e.label) ? `·${e.label}` : '')
    if (e.label) return e.label
    return e.condition ? short(e.condition, 26) : '缺条件'
  }
  return e.label ?? ''
}

export function short(text: string | null | undefined, n = 40): string {
  if (!text) return ''
  return text.length > n ? text.slice(0, n - 1) + '…' : text
}

export function pct(rate: number): string {
  return `${(rate * 100).toFixed(rate > 0 && rate < 0.1 ? 1 : 0)}%`
}

/** 字段出处徽章：返回 { text, tone }，tone 用于配色 */
export function metaBadge(m: FieldMeta | undefined): { text: string; tone: 'ok' | 'ai' | 'warn' | 'muted' } | null {
  if (!m) return null
  if (m.status === 'user_confirmed') return { text: '人工确认', tone: 'ok' }
  if (m.status === 'auto_draft') return { text: '自动草稿', tone: 'warn' }
  if (m.status === 'ai_prefilled') return { text: `AI·${CONF_LABEL[m.confidence ?? 'low']}`, tone: m.confidence === 'low' ? 'warn' : 'ai' }
  return { text: STATUS_LABEL[m.status] ?? m.status, tone: 'muted' }
}

// ---------------------------------------------------------------------------
// 画布坐标：优先沿用上游 x/y（含负坐标，fitView 自动居中）；缺坐标时按层次自动排版
// ---------------------------------------------------------------------------
const SCALE_X = 1.25
const SCALE_Y = 1.2
const GAP_X = 270
const GAP_Y = 150

export function layoutNodes(nodes: CanvasNode[], edges: CanvasEdge[], entry: string): Record<string, { x: number; y: number }> {
  const pos: Record<string, { x: number; y: number }> = {}
  const missing = nodes.filter((n) => n.x === null || n.y === null)
  for (const n of nodes) if (n.x !== null && n.y !== null) pos[n.id] = { x: n.x * SCALE_X, y: n.y * SCALE_Y }
  if (!missing.length) return pos

  // 层次排版（BFS 分层；有坐标的节点保持不动，缺坐标的节点放到对应层）
  const level: Record<string, number> = {}
  const out: Record<string, string[]> = {}
  for (const e of edges) (out[e.source] ??= []).push(e.target)
  const start = nodes.find((n) => n.id === entry)?.id ?? nodes[0]?.id
  const queue: string[] = start ? [start] : []
  if (start) level[start] = 0
  while (queue.length) {
    const id = queue.shift()!
    for (const t of out[id] ?? []) {
      if (level[t] === undefined) {
        level[t] = level[id] + 1
        queue.push(t)
      }
    }
  }
  let maxLevel = Math.max(0, ...Object.values(level))
  for (const n of nodes) if (level[n.id] === undefined) level[n.id] = ++maxLevel
  const perLevel: Record<number, number> = {}
  const offsetY = Object.keys(pos).length ? Math.max(...Object.values(pos).map((p) => p.y)) + GAP_Y * 1.5 : 0
  for (const n of missing) {
    const l = level[n.id]
    const i = (perLevel[l] = (perLevel[l] ?? -1) + 1)
    pos[n.id] = { x: l * GAP_X, y: offsetY + i * GAP_Y }
  }
  return pos
}

// ---------------------------------------------------------------------------
// 运行轨迹 → 画布高亮
// ---------------------------------------------------------------------------
export interface Highlight {
  nodes: Set<string>
  edges: Set<string>
  paused: string | null
  errored: string | null
}

export const EMPTY_HIGHLIGHT: Highlight = { nodes: new Set(), edges: new Set(), paused: null, errored: null }

export function traceHighlight(runs: RunResult[], edges: CanvasEdge[]): Highlight {
  const nodes = new Set<string>()
  const hl = new Set<string>()
  let paused: string | null = null
  let errored: string | null = null
  const events: TraceEvent[] = runs.flatMap((r) => r.trace)
  let prev: string | null = null
  for (const ev of events) {
    if (ev.event === 'node_enter' && ev.node) {
      nodes.add(ev.node)
      if (prev) {
        const e = edges.find((x) => x.source === prev && x.target === ev.node)
        if (e && !hl.has(e.id)) {
          // 有多条同向边（如查无 / 报错都去答复节点）时，由 route 事件精确指定
          const same = edges.filter((x) => x.source === prev && x.target === ev.node)
          if (same.length === 1) hl.add(e.id)
        }
      }
      prev = ev.node
    }
    if (ev.event === 'route' && ev.from_node && ev.to) {
      if (ev.edge) hl.add(ev.edge)
      else if (ev.edge_kind === 'outcome') {
        const e = edges.find((x) => x.source === ev.from_node && x.target === ev.to && (x.outcome === ev.outcome || x.kind !== 'outcome'))
        if (e) hl.add(e.id)
      } else if (ev.condition === '<default>') {
        const e = edges.find((x) => x.source === ev.from_node && x.target === ev.to && x.is_default)
        if (e) hl.add(e.id)
      }
    }
    if (ev.event === 'node_interrupt' && ev.node) paused = ev.node
    if ((ev.event === 'node_error' || ev.event === 'route_error') && (ev.node || ev.from_node)) errored = (ev.node || ev.from_node) as string
  }
  const last = runs[runs.length - 1]
  if (last && last.status !== 'interrupted') paused = null
  return { nodes, edges: hl, paused, errored }
}

export function fmtTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  return isNaN(d.getTime()) ? iso : d.toLocaleString('zh-CN', { hour12: false })
}

export function newThreadId(): string {
  return 'wb-' + Math.random().toString(36).slice(2, 10)
}
