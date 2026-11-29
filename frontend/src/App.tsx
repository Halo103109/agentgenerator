import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ReactFlowProvider } from '@xyflow/react'
import { ApiError, api, setToken } from './api'
import { WorkbenchContext, useWorkbench, type Tone, type Workbench } from './context'
import type { CenterTab, RunResult, Selection, SessionSummary, SessionView } from './types'
import { EMPTY_HIGHLIGHT, traceHighlight } from './util'
import { TopBar } from './components/TopBar'
import { GuideStrip } from './components/GuideStrip'
import { LeftOutline } from './components/LeftOutline'
import { FlowCanvas } from './components/FlowCanvas'
import { NodeInspector } from './components/NodeInspector'
import { EdgeInspector } from './components/EdgeInspector'
import { CenterDrawer } from './components/CenterDrawer'
import { BottomRunDock } from './components/BottomRunDock'
import { FloatingAssistant } from './components/FloatingAssistant'

interface Toast {
  id: number
  text: string
  tone: Tone
}

const SIDEBAR_KEY = 'agentgenerator.sidebar_widths'
const DEFAULT_LEFT = 264
const DEFAULT_RIGHT = 360
const MIN_LEFT = 200
const MAX_LEFT = 480
const MIN_RIGHT = 280
const MAX_RIGHT = 620
const MIN_CENTER = 320

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v))
}

function loadSidebarWidths(): { left: number; right: number } {
  const narrow = typeof window !== 'undefined' && window.innerWidth < 1360
  const fallback = { left: narrow ? 236 : DEFAULT_LEFT, right: narrow ? 324 : DEFAULT_RIGHT }
  try {
    const raw = localStorage.getItem(SIDEBAR_KEY)
    if (!raw) return fallback
    const p = JSON.parse(raw) as Partial<{ left: number; right: number }>
    return {
      left: typeof p.left === 'number' ? clamp(Math.round(p.left), MIN_LEFT, MAX_LEFT) : fallback.left,
      right: typeof p.right === 'number' ? clamp(Math.round(p.right), MIN_RIGHT, MAX_RIGHT) : fallback.right,
    }
  } catch {
    return fallback
  }
}

function isView(x: unknown): x is SessionView {
  return !!x && typeof x === 'object' && 'canvas' in x && 'session' in x
}

/** 未选中画布元素时：右侧保持极简，只给当前进展、下一步与管理中心入口（不铺满屏字段和缺口墙） */
function RightEmptyGuide() {
  const { view, busy, openCenter, openRun, runPrefill, compileNow, focusFirstBlocking } = useWorkbench()
  const blocking = view.gap_summary.blocking
  const warning = view.gap_summary.warning
  const pendingPrefill = view.prefill.filter((p) => p.status === 'pending').length
  const unconfigured = view.secrets.filter((s) => !s.configured).length
  const openTickets = view.tickets.filter((t) => t.status !== 'resolved').length
  const hasApiUnbound = view.gaps.some((g) => g.code === 'api_binding_missing')
  const compiled = view.session.compiled
  const stale = Boolean(compiled && compiled.session_revision !== view.session.revision)

  let nextTitle = '准备就绪'
  let nextDesc = '阻断项已全部完成，可以立即编译生成可运行的智能体。'
  let nextBtn = '🚀 编译发布'
  let nextAct: () => void = compileNow

  if (pendingPrefill > 0) {
    nextTitle = '审阅 AI 预填建议'
    nextDesc = `已有 ${pendingPrefill} 条预填建议待确认，高把握项支持一键采纳。`
    nextBtn = '打开预填审阅'
    nextAct = () => openCenter('prefill')
  } else if (hasApiUnbound) {
    nextTitle = '绑定业务接口'
    nextDesc = '点“一键 AI 预填”，自动读取 OpenAPI 并补全接口绑定与参数映射。'
    nextBtn = '✨ 一键 AI 预填'
    nextAct = () => runPrefill()
  } else if (unconfigured > 0) {
    nextTitle = '录入安全凭证'
    nextDesc = `还有 ${unconfigured} 个接口凭证未配置，录入后即可对接口做真实试调。`
    nextBtn = '去录入凭证'
    nextAct = () => openCenter('secrets')
  } else if (blocking > 0) {
    nextTitle = `处理 ${blocking} 个阻断项`
    nextDesc = '完成剩余阻断项后即可编译发布。点击下方按钮自动定位到第一项。'
    nextBtn = '定位下一个阻断项 →'
    nextAct = focusFirstBlocking
  } else if (compiled && !stale) {
    nextTitle = '智能体已发布'
    nextDesc = `当前已发布 ${compiled.bot_name}（Spec v${compiled.spec_revision}），可以在底部试跑或导出源码。`
    nextBtn = '▶ 打开在线试跑'
    nextAct = openRun
  }

  return (
    <div className="right-empty">
      <div className="next-card">
        <div className="next-eyebrow">下一步建议</div>
        <div className="next-title">{nextTitle}</div>
        <div className="next-desc">{nextDesc}</div>
        <button className="btn primary" disabled={!!busy} onClick={nextAct}>
          {nextBtn}
        </button>
      </div>

      <div className="right-tip">
        点击左侧大纲或画布上的任意<b>节点 / 连线</b>，即可在这里聚焦编辑它的配置与审核信息。
      </div>

      <div className="quick-links">
        <div className="ql-head">检查与管理中心（按需展开）</div>
        <div className="ql-grid">
          <button className="ql-card" onClick={() => openCenter('gaps')}>
            <span>缺口与统计</span>
            <b className={blocking ? 'text-bad' : warning ? 'text-warn' : 'text-ok'}>
              {blocking ? `${blocking} 阻断` : warning ? `${warning} 提醒` : '全部通过'}
            </b>
          </button>
          <button className="ql-card" onClick={() => openCenter('secrets')}>
            <span>安全凭证</span>
            <b className={unconfigured ? 'text-warn' : 'text-ok'}>{unconfigured ? `${unconfigured} 未配` : '已就绪'}</b>
          </button>
          <button className="ql-card" onClick={() => openCenter('tickets')}>
            <span>开发待办</span>
            <b>{openTickets ? `${openTickets} 进行中` : '暂无'}</b>
          </button>
          <button className="ql-card" onClick={() => openCenter('spec')}>
            <span>Spec · 字段</span>
            <b>v{view.session.revision}</b>
          </button>
        </div>
      </div>
    </div>
  )
}

function DeleteNodeModal({
  nodeId,
  onClose,
  onConfirmDelete,
}: {
  nodeId: string
  onClose: () => void
  onConfirmDelete: (nodeId: string, name: string, newEntry?: string) => void
}) {
  const { view, busy } = useWorkbench()
  const node = view.canvas.nodes.find((n) => n.id === nodeId)
  const others = view.canvas.nodes.filter((n) => n.id !== nodeId)
  const isEntry = view.canvas.entry === nodeId
  const incident = view.canvas.edges.filter((e) => e.source === nodeId || e.target === nodeId)
  const firstChild = view.canvas.edges.find((e) => e.source === nodeId && e.target !== nodeId)?.target
  const [newEntry, setNewEntry] = useState(firstChild && others.some((n) => n.id === firstChild) ? firstChild : others[0]?.id ?? '')

  if (!node) return null

  const confirm = () => {
    if (busy) return
    onClose()
    onConfirmDelete(nodeId, node.name, isEntry ? newEntry : undefined)
  }

  return (
    <div className="modal-mask" onClick={onClose}>
      <div className="modal compact-modal" onClick={(e) => e.stopPropagation()}>
        <h3>确认删除节点「{node.name}」？</h3>
        <div className="pv-block bad">
          {incident.length > 0 ? (
            <>将级联删除与该节点相连的 <b>{incident.length} 条连线</b>。</>
          ) : (
            <>该节点目前没有关联连线。</>
          )}
        </div>
        {isEntry && (
          <label className="field">
            <span className="field-label">该节点是当前流程入口，请指定新的入口节点：</span>
            <select className="input" value={newEntry} onChange={(e) => setNewEntry(e.target.value)}>
              {others.map((o) => (
                <option key={o.id} value={o.id}>
                  {o.name}（{o.step_key || o.id}）
                </option>
              ))}
            </select>
          </label>
        )}
        <div className="modal-actions">
          <button className="btn ghost" onClick={onClose}>
            取消
          </button>
          <button className="btn danger-solid" disabled={!!busy || (isEntry && !newEntry)} onClick={confirm}>
            确认删除
          </button>
        </div>
      </div>
    </div>
  )
}

function Welcome({ onSample, onUpload, busy }: { onSample: (k: string) => void; onUpload: (json: unknown) => void; busy: boolean }) {
  const fileRef = useRef<HTMLInputElement>(null)
  const pickFile = async (file: File | undefined) => {
    if (!file) return
    try {
      onUpload(JSON.parse(await file.text()))
    } catch {
      alert('不是合法的 JSON 文件')
    }
    if (fileRef.current) fileRef.current.value = ''
  }
  return (
    <div className="welcome">
      <div className="welcome-card">
        <div className="brand-logo big">◆</div>
        <h1>agentgenerator 装配工作台</h1>
        <p>导入业务流程图 → AI 预填与审稿 → 一键生成可试跑、可导出独立源码的业务 Agent。</p>
        <div className="welcome-actions">
          <button className="sample-card" disabled={busy} onClick={() => onSample('cpic')}>
            <span className="sc-icon">🏥</span>
            <b>太平洋医疗险理赔试点</b>
            <span>完整体验 AI 预填、真实试调、人工确认与在线试跑</span>
          </button>
          <button className="sample-card" disabled={busy} onClick={() => onSample('water')}>
            <span className="sc-icon">🌊</span>
            <b>值班水情样例</b>
            <span>体验缺口检查与“一键转开发待办”</span>
          </button>
        </div>
        <button className="btn ghost" disabled={busy} onClick={() => fileRef.current?.click()}>
          ⤒ 导入自己的流程图 JSON
        </button>
        <input ref={fileRef} type="file" accept=".json,application/json" hidden onChange={(e) => pickFile(e.target.files?.[0])} />
      </div>
    </div>
  )
}

export default function App() {
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [view, setView] = useState<SessionView | null>(null)
  const [selection, setSelection] = useState<Selection>(null)
  const [centerTab, setCenterTab] = useState<CenterTab | null>(null)
  const [runOpen, setRunOpen] = useState(false)
  const [ontologyFilter, setOntologyFilter] = useState<string | null>(null)
  const [deletingNodeId, setDeletingNodeId] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [toasts, setToasts] = useState<Toast[]>([])
  const [runs, setRuns] = useState<RunResult[]>([])
  const [focus, setFocus] = useState<{ id: string; n: number } | null>(null)
  const [authTick, setAuthTick] = useState(0)
  const [sidebars, setSidebars] = useState(loadSidebarWidths)
  const [resizingSide, setResizingSide] = useState<'left' | 'right' | null>(null)

  const viewRef = useRef<SessionView | null>(null)
  viewRef.current = view
  const sidebarsRef = useRef(sidebars)
  sidebarsRef.current = sidebars
  const inFlightRef = useRef(0)
  const reqSeqRef = useRef(0)

  useEffect(() => {
    const onWinResize = () => {
      const w = window.innerWidth
      setSidebars((cur) => {
        const maxLeft = Math.min(MAX_LEFT, Math.max(MIN_LEFT, w - cur.right - MIN_CENTER))
        const left = clamp(cur.left, MIN_LEFT, maxLeft)
        const maxRight = Math.min(MAX_RIGHT, Math.max(MIN_RIGHT, w - left - MIN_CENTER))
        const right = clamp(cur.right, MIN_RIGHT, maxRight)
        return left === cur.left && right === cur.right ? cur : { left, right }
      })
    }
    window.addEventListener('resize', onWinResize)
    return () => window.removeEventListener('resize', onWinResize)
  }, [])

  const startResizeSidebar = useCallback((side: 'left' | 'right', e: React.MouseEvent) => {
    if (e.button !== 0) return
    e.preventDefault()
    const startX = e.clientX
    const startLeft = sidebarsRef.current.left
    const startRight = sidebarsRef.current.right
    let latest = { left: startLeft, right: startRight }
    setResizingSide(side)
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    const onMove = (ev: MouseEvent) => {
      const dx = ev.clientX - startX
      const vw = window.innerWidth
      if (side === 'left') {
        const max = Math.min(MAX_LEFT, Math.max(MIN_LEFT, vw - startRight - MIN_CENTER))
        latest = { left: clamp(Math.round(startLeft + dx), MIN_LEFT, max), right: startRight }
      } else {
        const max = Math.min(MAX_RIGHT, Math.max(MIN_RIGHT, vw - startLeft - MIN_CENTER))
        latest = { left: startLeft, right: clamp(Math.round(startRight - dx), MIN_RIGHT, max) }
      }
      setSidebars(latest)
    }
    const onUp = () => {
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
      setResizingSide(null)
      try {
        localStorage.setItem(SIDEBAR_KEY, JSON.stringify(latest))
      } catch {
        /* ignore */
      }
    }
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
  }, [])

  const resetSidebarWidth = useCallback((side: 'left' | 'right') => {
    setSidebars((cur) => {
      const next = side === 'left' ? { ...cur, left: DEFAULT_LEFT } : { ...cur, right: DEFAULT_RIGHT }
      try {
        localStorage.setItem(SIDEBAR_KEY, JSON.stringify(next))
      } catch {
        /* ignore */
      }
      return next
    })
  }, [])

  const toast = useCallback((text: string, tone: Tone = 'info') => {
    const id = Date.now() + Math.random()
    setToasts((t) => [...t.slice(-3), { id, text, tone }])
    window.setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), tone === 'error' ? 6000 : 3500)
  }, [])

  const act = useCallback(
    async <T,>(label: string, fn: () => Promise<T>, success?: string | ((r: T) => string)): Promise<T | null> => {
      const startedSid = viewRef.current?.session.session_id ?? null
      const seq = ++reqSeqRef.current
      const silent = label === 'layout'
      if (!silent) {
        inFlightRef.current += 1
        setBusy(label)
      }
      try {
        const r = await fn()
        const isSwitch = label === 'load' || label === 'create'
        const incomingView = isView(r)
          ? r
          : r && typeof r === 'object' && 'session' in r && isView((r as { session: unknown }).session)
            ? (r as { session: SessionView }).session
            : null
        if (incomingView) {
          const curSid = viewRef.current?.session.session_id ?? null
          if (isSwitch ? seq === reqSeqRef.current : !curSid || curSid === startedSid || incomingView.session.session_id === curSid) {
            setView(incomingView)
          }
        }
        if (success) toast(typeof success === 'function' ? success(r) : success, 'ok')
        return r
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) {
          const t = window.prompt('该服务开启了 API_TOKEN 鉴权，请输入访问令牌：')
          if (t) {
            setToken(t.trim())
            toast('令牌已保存，正在重新加载…', 'info')
            if (!viewRef.current) setAuthTick((n) => n + 1)
          }
        } else if (e instanceof ApiError && e.status === 409) {
          const detail = e.detail && typeof e.detail === 'object' ? (e.detail as Record<string, unknown>) : null
          if (detail && 'modified_files' in detail && viewRef.current && label === 'compile') {
            const files = Array.isArray(detail.modified_files) ? detail.modified_files.join('、') : ''
            if (window.confirm(`生成代码中的受管文件被修改过（${files}），是否强制覆盖重新编译发布？`)) {
              const sid = viewRef.current.session.session_id
              const rev = viewRef.current.session.revision
              const forced = await act('compile', () => api.compile(sid, { force: true, base_revision: rev }), (x) => `已强制重新发布 ${x.bot_name}（Spec v${x.revision}）`)
              return forced as T | null
            }
            toast('已取消覆盖发布', 'warn')
          } else if (detail && 'current_revision' in detail && viewRef.current) {
            toast(`${e.message}（已自动刷新到最新版本）`, 'warn')
            try {
              const refreshed = await api.getSession(viewRef.current.session.session_id)
              if (viewRef.current?.session.session_id === refreshed.session.session_id) setView(refreshed)
            } catch {
              /* ignore */
            }
          } else {
            toast(e.message, 'error')
          }
        } else {
          toast(e instanceof Error ? e.message : String(e), 'error')
        }
        return null
      } finally {
        if (!silent) {
          inFlightRef.current = Math.max(0, inFlightRef.current - 1)
          if (inFlightRef.current === 0) setBusy(null)
        }
      }
    },
    [toast],
  )

  const patch = useCallback(
    async (ops: Record<string, unknown>[], success?: string, source: 'user' | 'chat_ai' = 'user') => {
      const v = viewRef.current
      if (!v) return false
      const r = await act('patch', () => api.patch(v.session.session_id, v.session.revision, ops, { source }), (x) =>
        [success ?? '已保存', x.invalidated_nodes.length ? `（${x.invalidated_nodes.length} 个接口旧试调已失效）` : ''].join(''),
      )
      return !!r
    },
    [act],
  )

  const saveLayout = useCallback(
    async (positions?: Record<string, { x: number; y: number }>, reset = false) => {
      const v = viewRef.current
      if (!v) return
      if (!reset && positions) {
        // 0ms 原地更新本地坐标，后台只做轻量布局持久化（不重算整份 73KB 视图）
        setView((cur) => {
          if (!cur || cur.session.session_id !== v.session.session_id) return cur
          return {
            ...cur,
            session: { ...cur.session, has_custom_layout: true },
            canvas: {
              ...cur.canvas,
              nodes: cur.canvas.nodes.map((n) => (positions[n.id] ? { ...n, x: positions[n.id].x, y: positions[n.id].y } : n)),
            },
          }
        })
        await act('layout', () => api.saveLayout(v.session.session_id, { positions, include_session: false }))
        return
      }
      await act(
        'layout',
        () => api.saveLayout(v.session.session_id, { reset: true, include_session: true }),
        '已还原上游排版',
      )
    },
    [act],
  )

  const confirmDeleteNode = useCallback(
    async (nodeId: string, name: string, newEntry?: string) => {
      const prev = viewRef.current
      if (!prev) return
      // 0ms 乐观移除节点与关联连线，后台提交后由服务端权威视图覆盖；失败则无损回滚
      setSelection(null)
      setView((cur) => {
        if (!cur || cur.session.session_id !== prev.session.session_id) return cur
        const keptEdges = cur.canvas.edges.filter((e) => e.source !== nodeId && e.target !== nodeId)
        const removedEdgeIds = new Set(cur.canvas.edges.filter((e) => e.source === nodeId || e.target === nodeId).map((e) => e.id))
        return {
          ...cur,
          canvas: {
            ...cur.canvas,
            entry: newEntry ?? cur.canvas.entry,
            nodes: cur.canvas.nodes.filter((n) => n.id !== nodeId).map((n) => (newEntry ? { ...n, is_entry: n.id === newEntry } : n)),
            edges: keptEdges,
          },
          gaps: cur.gaps.filter((g) => g.node_id !== nodeId && (!g.edge_id || !removedEdgeIds.has(g.edge_id))),
        }
      })
      const op: Record<string, unknown> = { op: 'delete_node', node_id: nodeId }
      if (newEntry) op.new_entry = newEntry
      const ok = await patch([op], `已删除节点「${name}」`)
      if (!ok) {
        setView((cur) =>
          cur && cur.session.session_id === prev.session.session_id && cur.session.revision === prev.session.revision
            ? prev
            : cur,
        )
      }
    },
    [patch],
  )

  const loadSession = useCallback(
    async (sid: string) => {
      const v = await act('load', () => api.getSession(sid))
      if (v) {
        setSelection(null)
        setOntologyFilter(null)
        setRuns([])
        setCenterTab(null)
      }
    },
    [act],
  )

  useEffect(() => {
    act('load', () => api.listSessions()).then((list) => {
      if (list) {
        setSessions(list)
        if (list.length) loadSession(list[0].session_id)
      }
    })
  }, [act, loadSession, authTick])

  useEffect(() => {
    if (!view) return
    api.listSessions().then(setSessions).catch(() => undefined)
  }, [view?.session.session_id, view?.session.revision, view?.session.compiled?.spec_hash])

  useEffect(() => {
    if (!view || !selection) return
    const exists = selection.kind === 'node' ? view.canvas.nodes.some((n) => n.id === selection.id) : view.canvas.edges.some((e) => e.id === selection.id)
    if (!exists) setSelection(null)
  }, [view, selection])

  const createSample = async (key: string) => {
    const v = await act('create', () => api.createSession({ sample: key }), '已载入样例，跟着顶部指引推进吧')
    if (v) {
      setSelection(null)
      setOntologyFilter(null)
      setRuns([])
      setRunOpen(false)
      setCenterTab(null)
    }
  }

  const upload = async (json: unknown) => {
    const v = await act('create', () => api.createSession({ workflow: json }), '已导入流程图')
    if (v) {
      setSelection(null)
      setOntologyFilter(null)
      setRuns([])
      setRunOpen(false)
      setCenterTab(null)
    }
  }

  const runPrefill = useCallback(
    async (url?: string) => {
      const v = viewRef.current
      if (!v) return
      const targetUrl = (url ?? v.session.openapi_url ?? 'http://127.0.0.1:8900/openapi.json').trim()
      const res = await act(
        'prefill',
        () => api.prefill(v.session.session_id, { openapi_url: targetUrl || undefined, base_revision: v.session.revision }),
        (r) => {
          const total = Object.values(r.groups).reduce((n, x) => n + x.length, 0)
          return total ? `已生成 ${total} 条预填建议（高把握 ${r.groups.high.length} 条可一键确认）` : '没有新的预填建议'
        },
      )
      if (res && Object.values(res.groups).some((x) => x.length > 0)) {
        setCenterTab('prefill')
      }
    },
    [act],
  )

  const compileNow = useCallback(async () => {
    const v = viewRef.current
    if (!v) return
    const r = await act(
      'compile',
      () => api.compile(v.session.session_id, { base_revision: v.session.revision }),
      (x) => `已编译发布 ${x.bot_name}（Spec v${x.revision}）`,
    )
    if (r) {
      setRunOpen(true)
    } else if (viewRef.current?.gap_summary.blocking) {
      setCenterTab('gaps')
    }
  }, [act])

  const focusNode = useCallback((id: string) => setFocus((f) => ({ id, n: (f?.n ?? 0) + 1 })), [])

  const focusFirstBlocking = useCallback(() => {
    const v = viewRef.current
    if (!v) return
    const g = v.gaps.find((x) => x.severity === 'blocking')
    if (!g) {
      setCenterTab('gaps')
      return
    }
    if (g.edge_id) {
      setSelection({ kind: 'edge', id: g.edge_id })
      const edge = v.canvas.edges.find((e) => e.id === g.edge_id)
      if (edge) focusNode(edge.source)
    } else if (g.node_id) {
      setSelection({ kind: 'node', id: g.node_id })
      focusNode(g.node_id)
    } else {
      setCenterTab('gaps')
    }
  }, [focusNode])

  const handlePrimaryAction = () => {
    if (!view) return
    const hasPendingHigh = view.prefill.some((p) => p.status === 'pending' && p.confidence === 'high' && !p.conflict)
    const hasApiUnbound = view.gaps.some((g) => g.code === 'api_binding_missing')
    const compiled = view.session.compiled
    const stale = Boolean(compiled && compiled.session_revision !== view.session.revision)
    if (hasPendingHigh) setCenterTab('prefill')
    else if (hasApiUnbound) runPrefill()
    else if (view.gap_summary.blocking > 0) focusFirstBlocking()
    else if (!compiled || stale) compileNow()
    else setRunOpen((o) => !o)
  }

  const onRuns = useCallback((r: RunResult[]) => setRuns(r), [])
  const highlight = useMemo(() => (view && runs.length ? traceHighlight(runs, view.canvas.edges) : EMPTY_HIGHLIGHT), [runs, view])

  const ctx: Workbench | null = view
    ? {
        view,
        selection,
        busy,
        act,
        patch,
        saveLayout,
        select: (s) => setSelection(s),
        focusNode,
        toast,
        openCenter: (tab = 'gaps') => setCenterTab(tab),
        closeCenter: () => setCenterTab(null),
        openRun: () => setRunOpen(true),
        ontologyFilter,
        setOntologyFilter,
        requestDeleteNode: (nodeId) => setDeletingNodeId(nodeId),
        runPrefill,
        compileNow,
        focusFirstBlocking,
      }
    : null

  return (
    <div className="app">
      <TopBar
        view={view}
        sessions={sessions}
        busy={busy}
        runOpen={runOpen}
        onSwitch={loadSession}
        onSample={createSample}
        onUpload={upload}
        onOpenCenter={(tab = 'gaps') => setCenterTab(tab)}
        onToggleRun={() => setRunOpen((o) => !o)}
        onPrimaryAction={handlePrimaryAction}
      />

      {view && ctx ? (
        <WorkbenchContext.Provider value={ctx}>
          <GuideStrip />

          <main
            className="main-v2"
            style={{ gridTemplateColumns: `${sidebars.left}px 6px minmax(${MIN_CENTER}px, 1fr) 6px ${sidebars.right}px` }}
          >
            <LeftOutline />

            <div
              className={`col-resizer ${resizingSide === 'left' ? 'active' : ''}`}
              onMouseDown={(e) => startResizeSidebar('left', e)}
              onDoubleClick={() => resetSidebarWidth('left')}
              title="左右拖动调整左侧栏宽度，双击恢复默认"
              role="separator"
              aria-orientation="vertical"
            />

            <section className="center-col">
              <div className="canvas-stage">
                <ReactFlowProvider>
                  <FlowCanvas
                    highlight={highlight}
                    focusId={focus ? `${focus.id}#${focus.n}` : null}
                    onClearRuns={() => setRuns([])}
                    hasRuns={runs.length > 0}
                  />
                </ReactFlowProvider>
              </div>
              <BottomRunDock open={runOpen} onClose={() => setRunOpen(false)} onRuns={onRuns} />
            </section>

            <div
              className={`col-resizer ${resizingSide === 'right' ? 'active' : ''}`}
              onMouseDown={(e) => startResizeSidebar('right', e)}
              onDoubleClick={() => resetSidebarWidth('right')}
              title="左右拖动调整右侧栏宽度，双击恢复默认"
              role="separator"
              aria-orientation="vertical"
            />

            <aside className="right-v2">
              <div className="right-head">
                <b>
                  {selection?.kind === 'node'
                    ? '节点配置与审核'
                    : selection?.kind === 'edge'
                      ? '关系 / 分支配置'
                      : '当前工作指引'}
                </b>
                {selection && (
                  <button className="icon-btn" onClick={() => setSelection(null)} title="取消选中">
                    ✕
                  </button>
                )}
              </div>
              <div className="right-body">
                {selection?.kind === 'node' ? (
                  <NodeInspector key={selection.id} nodeId={selection.id} />
                ) : selection?.kind === 'edge' ? (
                  <EdgeInspector key={`${selection.id}:${view.session.revision}`} edgeId={selection.id} />
                ) : (
                  <RightEmptyGuide />
                )}
              </div>
            </aside>
          </main>

          {centerTab && <CenterDrawer tab={centerTab} onTab={setCenterTab} onClose={() => setCenterTab(null)} />}
          {deletingNodeId && (
            <DeleteNodeModal nodeId={deletingNodeId} onClose={() => setDeletingNodeId(null)} onConfirmDelete={confirmDeleteNode} />
          )}
          <FloatingAssistant />
        </WorkbenchContext.Provider>
      ) : (
        <Welcome onSample={createSample} onUpload={upload} busy={!!busy} />
      )}

      <div className="toasts">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.tone}`}>
            {t.text}
          </div>
        ))}
      </div>
    </div>
  )
}
