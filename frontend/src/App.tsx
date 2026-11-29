import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ReactFlowProvider } from '@xyflow/react'
import { ApiError, api, setToken } from './api'
import { WorkbenchContext, useWorkbench, type RightTab, type Tone, type Workbench } from './context'
import type { RunResult, Selection, SessionSummary, SessionView } from './types'
import { EMPTY_HIGHLIGHT, TYPE_META, traceHighlight } from './util'
import { TopBar } from './components/TopBar'
import { FlowCanvas } from './components/FlowCanvas'
import { ChatPanel } from './components/ChatPanel'
import { RunPanel } from './components/RunPanel'
import { NodeInspector, PrefillReview } from './components/NodeInspector'
import { EdgeInspector } from './components/EdgeInspector'
import { GapsPanel, SecretsPanel, TicketsPanel } from './components/SidePanels'
import { SpecDrawer } from './components/SpecDrawer'

interface Toast {
  id: number
  text: string
  tone: Tone
}

function isView(x: unknown): x is SessionView {
  return !!x && typeof x === 'object' && 'canvas' in x && 'session' in x
}

function Overview() {
  const { view, busy, patch, setRightTab } = useWorkbench()
  const [botName, setBotName] = useState(view.spec.bot.name)
  const [displayName, setDisplayName] = useState(view.spec.bot.display_name ?? '')
  const [fieldName, setFieldName] = useState('')
  const [fieldType, setFieldType] = useState('str')
  useEffect(() => {
    setBotName(view.spec.bot.name)
    setDisplayName(view.spec.bot.display_name ?? '')
  }, [view.session.session_id, view.spec.bot.name, view.spec.bot.display_name])
  const pending = view.prefill.filter((p) => p.status === 'pending')
  const counts = Object.fromEntries(Object.keys(TYPE_META).map((t) => [t, view.canvas.nodes.filter((n) => n.execution_type === t).length]))
  const fields = view.spec.state_fields ?? []
  const botDirty = botName.trim() !== view.spec.bot.name || displayName.trim() !== (view.spec.bot.display_name ?? '')
  const saveBot = () => {
    if (!botName.trim() || busy) return
    patch([{ op: 'update_bot_profile', name: botName.trim(), display_name: displayName.trim() }], 'Bot 信息已更新')
  }
  const addField = async () => {
    const name = fieldName.trim()
    if (!name || busy) return
    const ok = await patch([{ op: 'upsert_state_field', state_field: { name, type: fieldType, description: '人工声明字段' } }], `已声明字段 ${name}`)
    if (ok) setFieldName('')
  }
  return (
    <div className="panel-body">
      <div className="overview-card">
        <div className="ov-title">{view.session.title}</div>
        {view.workflow.description && <div className="muted small">{view.workflow.description}</div>}
        <div className="ov-stats">
          <span>{view.canvas.nodes.length} 个节点</span>
          <span>{view.canvas.edges.length} 条边</span>
          {Object.entries(counts).map(([t, n]) =>
            n ? (
              <span key={t} style={{ color: TYPE_META[t as keyof typeof TYPE_META].color }}>
                {TYPE_META[t as keyof typeof TYPE_META].icon} {TYPE_META[t as keyof typeof TYPE_META].label} {n}
              </span>
            ) : null,
          )}
        </div>
        <div className="ov-bot">
          Bot：<code>{view.spec.bot.name}</code> {view.spec.bot.display_name && `· ${view.spec.bot.display_name}`}
        </div>
        {view.sample_info && <div className="hint-box soft">{view.sample_info.description}</div>}
      </div>
      <div className="hint-box">
        👆 点击画布上的任意节点或连线，在这里审阅与微调；红色数字是缺口，<b>✓</b> 表示接口已真实试调通过。
        {view.gap_summary.total > 0 && (
          <>
            {' '}
            <span className="link" onClick={() => setRightTab('gaps')}>查看全部 {view.gap_summary.total} 个缺口 →</span>
          </>
        )}
      </div>
      <details className="section">
        <summary className="section-title">⚙ Bot 标识与状态字段目录（{fields.length} 个字段）</summary>
        <div className="form">
          <div className="row2">
            <input className="input mono" value={botName} placeholder="Bot 英文标识（Python 标识符）" onChange={(e) => setBotName(e.target.value)} />
            <input className="input" value={displayName} placeholder="显示名称" onChange={(e) => setDisplayName(e.target.value)} />
          </div>
          {botDirty && (
            <button className="btn small primary" disabled={!!busy || !botName.trim()} onClick={saveBot}>
              保存 Bot 信息
            </button>
          )}
          <div className="row2">
            <input className="input mono" value={fieldName} placeholder="新增字段名，如 in_coverage" onChange={(e) => setFieldName(e.target.value)} />
            <select className="input" value={fieldType} onChange={(e) => setFieldType(e.target.value)}>
              {['str', 'int', 'float', 'bool', 'date', 'dict', 'list', 'any'].map((t) => (
                <option key={t} value={t}>{t}</option>
              ))}
            </select>
          </div>
          <button className="btn small ghost" disabled={!!busy || !fieldName.trim()} onClick={addField}>
            ＋ 声明状态字段
          </button>
          {fields.length > 0 && (
            <div className="chips">
              {fields.map((f) => (
                <span key={f.name} className="chip muted" title={f.description || ''}>
                  {f.name}:{f.type}
                </span>
              ))}
            </div>
          )}
        </div>
      </details>
      {pending.length > 0 ? (
        <PrefillReview proposals={view.prefill} />
      ) : (
        <div className="empty small">
          {view.prefill.length ? '预填建议都已处理 ✓' : '还没有 AI 预填建议：在顶部填好 OpenAPI 地址，点“一键 AI 预填”。'}
        </div>
      )}
    </div>
  )
}

function Welcome({ onSample, busy }: { onSample: (k: string) => void; busy: boolean }) {
  return (
    <div className="welcome">
      <div className="welcome-card">
        <div className="brand-logo big">◆</div>
        <h1>agentgenerator 装配工作台</h1>
        <p>把上游业务流程图直接变成可试跑、可交付 LangGraph 源码的业务 Agent。<br />看图、点选微调、审 AI 预填——而不是从空白画布拖组件。</p>
        <div className="welcome-actions">
          <button className="sample-card" disabled={busy} onClick={() => onSample('cpic')}>
            <span className="sc-icon">🏥</span>
            <b>太平洋医疗险理赔试点</b>
            <span>保单查询 · 等待期 / 医院 / 免赔额预审 · 进度查询 · 人工确认</span>
          </button>
          <button className="sample-card" disabled={busy} onClick={() => onSample('water')}>
            <span className="sc-icon">🌊</span>
            <b>值班水情样例</b>
            <span>体验“技术缺口 → 一键转开发待办”</span>
          </button>
        </div>
        <p className="muted small">也可以点顶部“导入 JSON”上传上游原生流程图。</p>
      </div>
    </div>
  )
}

export default function App() {
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [view, setView] = useState<SessionView | null>(null)
  const [selection, setSelection] = useState<Selection>(null)
  const [leftTab, setLeftTab] = useState<'chat' | 'run'>('chat')
  const [rightTab, setRightTab] = useState<RightTab>('config')
  const [busy, setBusy] = useState<string | null>(null)
  const [toasts, setToasts] = useState<Toast[]>([])
  const [runs, setRuns] = useState<RunResult[]>([])
  const [focus, setFocus] = useState<{ id: string; n: number } | null>(null)
  const [specOpen, setSpecOpen] = useState(false)
  const viewRef = useRef<SessionView | null>(null)
  viewRef.current = view
  const inFlightRef = useRef(0)
  const reqSeqRef = useRef(0)
  const [authTick, setAuthTick] = useState(0)

  const toast = useCallback((text: string, tone: Tone = 'info') => {
    const id = Date.now() + Math.random()
    setToasts((t) => [...t.slice(-3), { id, text, tone }])
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), tone === 'error' ? 6000 : 3500)
  }, [])

  const act = useCallback(
    async <T,>(label: string, fn: () => Promise<T>, success?: string | ((r: T) => string)): Promise<T | null> => {
      const startedSid = viewRef.current?.session.session_id ?? null
      const seq = ++reqSeqRef.current
      inFlightRef.current += 1
      setBusy(label)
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
          // 防止慢请求（会话 A）在切换会话（会话 B）后回来覆写当前视图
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
        inFlightRef.current = Math.max(0, inFlightRef.current - 1)
        if (inFlightRef.current === 0) setBusy(null)
      }
    },
    [toast],
  )

  const patch = useCallback(
    async (ops: Record<string, unknown>[], success?: string, source: 'user' | 'chat_ai' = 'user') => {
      const v = viewRef.current
      if (!v) return false
      const r = await act('patch', () => api.patch(v.session.session_id, v.session.revision, ops, { source }), (x) =>
        [success ?? '已保存', x.invalidated_nodes.length ? `（${x.invalidated_nodes.length} 个接口的旧试调已自动失效，需重新试调）` : ''].join(''),
      )
      return !!r
    },
    [act],
  )

  const loadSession = useCallback(
    async (sid: string) => {
      const v = await act('load', () => api.getSession(sid))
      if (v) {
        setSelection(null)
        setRuns([])
        setRightTab('config')
      }
    },
    [act],
  )

  // 首次打开（或在首屏 401 填入 API_TOKEN 后）：恢复最近的会话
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

  // 选中的节点 / 边被删除或切换会话后自动清理
  useEffect(() => {
    if (!view || !selection) return
    const exists = selection.kind === 'node' ? view.canvas.nodes.some((n) => n.id === selection.id) : view.canvas.edges.some((e) => e.id === selection.id)
    if (!exists) setSelection(null)
  }, [view, selection])

  const createSample = async (key: string) => {
    const v = await act('create', () => api.createSession({ sample: key }), '已载入样例，先看看画布上的红点吧')
    if (v) {
      setSelection(null)
      setRuns([])
      setLeftTab('chat')
      setRightTab('config')
    }
  }

  const upload = async (json: unknown) => {
    const v = await act('create', () => api.createSession({ workflow: json }), '已导入流程图')
    if (v) {
      setSelection(null)
      setRuns([])
    }
  }

  const prefill = async (url: string) => {
    if (!view) return
    await act('prefill', () => api.prefill(view.session.session_id, { openapi_url: url.trim() || undefined, base_revision: view.session.revision }), (r) => {
      const g = r.groups
      const total = Object.values(g).reduce((n, x) => n + x.length, 0)
      return total
        ? `生成 ${total} 条预填建议：高把握 ${g.high.length}（可一键确认）、中 ${g.medium.length}、低 ${g.low.length}、冲突 ${g.conflict.length}${r.llm_used ? ' · 含大模型建议' : ''}`
        : '没有新的预填建议'
    })
    setSelection(null)
    setRightTab('config')
  }

  const compile = async () => {
    if (!view) return
    const r = await act(
      'compile',
      () => api.compile(view.session.session_id, { base_revision: view.session.revision }),
      (x) => `已编译发布 ${x.bot_name}（Spec v${x.revision}）`,
    )
    if (r) setLeftTab('run')
    else if (viewRef.current?.gap_summary.blocking) setRightTab('gaps')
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
        select: (s) => {
          setSelection(s)
          if (s) setRightTab('config')
        },
        focusNode: (id) => setFocus((f) => ({ id, n: (f?.n ?? 0) + 1 })),
        toast,
        setRightTab,
      }
    : null

  const openTickets = view?.tickets.filter((t) => t.status !== 'resolved').length ?? 0
  const unconfigured = view?.secrets.filter((s) => !s.configured).length ?? 0

  return (
    <div className="app">
      <TopBar
        view={view}
        sessions={sessions}
        busy={busy}
        onSwitch={loadSession}
        onSample={createSample}
        onUpload={upload}
        onPrefill={prefill}
        onCompile={compile}
        onOpenSpec={() => setSpecOpen(true)}
        onShowGaps={() => setRightTab('gaps')}
      />
      {view && ctx ? (
        <WorkbenchContext.Provider value={ctx}>
          <main className="main">
            <aside className="left">
              <div className="tabs">
                <button className={leftTab === 'chat' ? 'on' : ''} onClick={() => setLeftTab('chat')}>💬 建造对话</button>
                <button className={leftTab === 'run' ? 'on' : ''} onClick={() => setLeftTab('run')}>
                  ▶ 在线试跑{view.session.compiled ? '' : '（未发布）'}
                </button>
              </div>
              <div className={`tab-pane ${leftTab === 'chat' ? '' : 'hidden'}`}>
                <ChatPanel />
              </div>
              <div className={`tab-pane ${leftTab === 'run' ? '' : 'hidden'}`}>
                <RunPanel onRuns={onRuns} />
              </div>
            </aside>

            <section className="center">
              <ReactFlowProvider>
                <FlowCanvas view={view} selection={selection} highlight={highlight} focusId={focus ? `${focus.id}#${focus.n}` : null} onSelect={ctx.select} />
              </ReactFlowProvider>
              <div className="canvas-title">
                <b>{view.session.title}</b>
                <span className="muted"> · 上游坐标原样还原 · 只看图点选，不做拖拽编排</span>
              </div>
              <div className="legend">
                {Object.values(TYPE_META).map((m) => (
                  <span key={m.label}>
                    <i style={{ background: m.color }} />
                    {m.label}
                  </span>
                ))}
                <span><i className="line solid" />决策 / 成功</span>
                <span><i className="line dashed" />查无 / 报错</span>
                {runs.length > 0 && (
                  <span className="link" onClick={() => setRuns([])}>清除轨迹高亮</span>
                )}
              </div>
            </section>

            <aside className="right">
              <div className="tabs">
                <button className={rightTab === 'config' ? 'on' : ''} onClick={() => setRightTab('config')}>节点配置</button>
                <button className={rightTab === 'gaps' ? 'on' : ''} onClick={() => setRightTab('gaps')}>
                  缺口清单 {view.gap_summary.blocking > 0 ? <span className="badge red">{view.gap_summary.blocking}</span> : view.gap_summary.warning > 0 ? <span className="badge amber">{view.gap_summary.warning}</span> : null}
                </button>
                <button className={rightTab === 'tickets' ? 'on' : ''} onClick={() => setRightTab('tickets')}>
                  开发待办 {openTickets > 0 && <span className="badge blue">{openTickets}</span>}
                </button>
                <button className={rightTab === 'secrets' ? 'on' : ''} onClick={() => setRightTab('secrets')}>
                  安全凭证 {unconfigured > 0 && <span className="badge amber">{unconfigured}</span>}
                </button>
              </div>
              <div className="right-body">
                {rightTab === 'config' &&
                  (selection?.kind === 'node' ? (
                    <NodeInspector key={selection.id} nodeId={selection.id} />
                  ) : selection?.kind === 'edge' ? (
                    <EdgeInspector key={`${selection.id}:${view.session.revision}`} edgeId={selection.id} />
                  ) : (
                    <Overview />
                  ))}
                {rightTab === 'gaps' && <GapsPanel />}
                {rightTab === 'tickets' && <TicketsPanel />}
                {rightTab === 'secrets' && <SecretsPanel />}
              </div>
            </aside>
          </main>
        </WorkbenchContext.Provider>
      ) : (
        <Welcome onSample={createSample} busy={!!busy} />
      )}
      {specOpen && view && <SpecDrawer view={view} onClose={() => setSpecOpen(false)} />}
      <div className="toasts">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.tone}`}>{t.text}</div>
        ))}
      </div>
    </div>
  )
}
