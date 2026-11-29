import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import { useWorkbench } from '../context'
import type { InterruptRequest, RunResult, TraceEvent } from '../types'
import { OUTCOME_LABEL, TYPE_META, newThreadId, short } from '../util'

const EXAMPLES = [
  '我的保单 CPIC-2025-001，2026 年 6 月 10 日因肺炎在北京协和医院住院，花了 25000 元，已经社保结算，能赔多少？',
  '帮我查一下理赔案件 CLM-2026-0001 现在到哪一步了？',
  '保单 CPIC-404-NONE，上个月住院花了 2 万，能理赔吗？',
]

interface Turn {
  id: string
  input: string
  result: RunResult | null
  decision?: string
  expired?: boolean
}

function Steps({ trace, names }: { trace: TraceEvent[]; names: Record<string, string> }) {
  const rows = trace.filter((e) => ['node_exit', 'node_interrupt', 'node_error', 'api_call', 'route_error'].includes(e.event))
  if (!rows.length) return null
  return (
    <details className="steps" open={false}>
      <summary>运行轨迹（{trace.filter((e) => e.event === 'node_enter').length} 个节点）</summary>
      <ol>
        {rows.map((e, i) => {
          if (e.event === 'api_call')
            return (
              <li key={i} className={`step api ${e.outcome === 'success' ? 'ok' : 'bad'}`}>
                ⇄ {e.operation_id} → HTTP {e.status_code ?? '—'}（{OUTCOME_LABEL[e.outcome ?? ''] ?? e.outcome}）{e.elapsed_ms}ms
              </li>
            )
          const type = (e.execution_type ?? 'rule') as keyof typeof TYPE_META
          const icon = e.event === 'node_interrupt' ? '⏸' : e.event.endsWith('error') ? '✕' : TYPE_META[type]?.icon ?? '•'
          return (
            <li key={i} className={`step ${e.event}`}>
              {icon} {names[e.node ?? e.from_node ?? ''] ?? e.node}
              {e.event === 'node_interrupt' && ' · 暂停等待人工确认'}
              {e.event.endsWith('error') && ` · ${short(String(e.error ?? ''), 80)}`}
              {typeof e.elapsed_ms === 'number' && e.event === 'node_exit' && <span className="muted"> {e.elapsed_ms}ms</span>}
            </li>
          )
        })}
      </ol>
    </details>
  )
}

function ConfirmCard({ req, onDecide, disabled }: { req: InterruptRequest; onDecide: (approved: boolean, comment: string) => void; disabled: boolean }) {
  const [comment, setComment] = useState('')
  return (
    <div className="confirm-card">
      <div className="confirm-head">✋ 人工核对确认</div>
      <div className="confirm-title">{req.title}</div>
      <table className="kv">
        <tbody>
          {Object.entries(req.payload).map(([k, v]) => (
            <tr key={k}>
              <th>{k}</th>
              <td>{typeof v === 'object' ? JSON.stringify(v) : String(v ?? '—')}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="confirm-hash" title="确认结果与这份载荷的哈希绑定：内容变了必须重新确认">
        payload_hash：<code>{req.payload_hash.slice(0, 16)}…</code>
      </div>
      <input className="input" placeholder="审核意见（可选）" value={comment} onChange={(e) => setComment(e.target.value)} />
      <div className="confirm-actions">
        <button className="btn danger" disabled={disabled} onClick={() => onDecide(false, comment)}>
          拒绝
        </button>
        <button className="btn ok" disabled={disabled} onClick={() => onDecide(true, comment)}>
          同意并继续
        </button>
      </div>
    </div>
  )
}

export function RunPanel({ onRuns }: { onRuns: (runs: RunResult[]) => void }) {
  const { view, busy, act, focusNode } = useWorkbench()
  const compiled = view.session.compiled
  const [thread, setThread] = useState(newThreadId)
  const [turns, setTurns] = useState<Turn[]>([])
  const [text, setText] = useState('')
  const listRef = useRef<HTMLDivElement>(null)
  const threadRef = useRef(thread)
  threadRef.current = thread
  const names = Object.fromEntries(view.canvas.nodes.map((n) => [n.id, n.name]))

  useEffect(() => {
    const next = newThreadId()
    threadRef.current = next
    setTurns([])
    setThread(next)
  }, [view.session.session_id, compiled?.spec_hash])

  useEffect(() => {
    onRuns(turns.map((t) => t.result).filter((r): r is RunResult => !!r))
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: 'smooth' })
    const last = turns.length ? turns[turns.length - 1] : null
    const intr = last && !last.expired && last.result?.status === 'interrupted' ? last.result.interrupts[0] : null
    if (intr?.node_id) focusNode(intr.node_id)
  }, [turns, onRuns, focusNode])

  if (!compiled) {
    return (
      <div className="empty">
        <div className="empty-icon">🚀</div>
        <p>还没有编译发布。</p>
        <p className="muted">处理完阻断缺口后，点右上角“一键编译发布”，就可以在这里用真实问题试跑 Bot。</p>
      </div>
    )
  }
  const lastTurn = turns.length ? turns[turns.length - 1] : null
  const pending = lastTurn && !lastTurn.expired ? lastTurn.result : null
  const waiting = pending?.status === 'interrupted' ? pending.interrupts[0] : null

  const resetThread = () => {
    const next = newThreadId()
    threadRef.current = next
    setTurns([])
    setThread(next)
  }

  const run = async (input: string, clearInput = false) => {
    if (!input.trim() || waiting || busy) return
    const activeThread = threadRef.current
    const turnId = `t-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`
    setTurns((t) => [...t, { id: turnId, input, result: null }])
    const r = await act('run', () => api.run(compiled.bot_name, input, activeThread))
    if (threadRef.current !== activeThread) return
    if (r) {
      if (clearInput) setText('')
      setTurns((t) => t.map((x) => (x.id === turnId ? { ...x, result: r } : x)))
    } else {
      setTurns((t) => t.filter((x) => x.id !== turnId))
    }
  }

  const decide = async (approved: boolean, comment: string) => {
    if (!waiting || !lastTurn || busy) return
    const activeThread = threadRef.current
    const targetId = lastTurn.id
    const r = await act('run', () => api.resume(compiled.bot_name, activeThread, { approved, payload_hash: waiting.payload_hash, comment }))
    if (threadRef.current !== activeThread) return
    if (r) {
      setTurns((t) => [...t, { id: `r-${Date.now()}`, input: approved ? '✅ 同意' : '❌ 拒绝', result: r, decision: comment }])
    } else {
      // 若中断会话已因服务重启或代码包变更而失效（409），解除确认卡死状态，提示新建试跑会话
      setTurns((t) => t.map((x) => (x.id === targetId ? { ...x, expired: true } : x)))
    }
  }

  return (
    <div className="run">
      <div className="run-head">
        <span>
          Bot：<b>{compiled.bot_name}</b> · Spec v{compiled.spec_revision}
        </span>
        <button className="btn small ghost" onClick={resetThread}>
          新会话
        </button>
      </div>
      <div className="chat-list" ref={listRef}>
        {!turns.length && (
          <div className="run-examples">
            <div className="muted">试试这些真实问题（会调用接口；接待 / 答复节点需要已配置的大模型）：</div>
            {EXAMPLES.map((e) => (
              <button key={e} className="example" onClick={() => run(e)} disabled={!!busy}>
                {e}
              </button>
            ))}
          </div>
        )}
        {turns.map((t) => (
          <div key={t.id}>
            <div className="bubble user">{t.input}</div>
            {!t.result && <div className="bubble assistant typing">运行中…</div>}
            {t.result && (
              <div className="bubble assistant">
                <div className="bubble-text">
                  {t.expired
                    ? '该等待确认的试跑会话已失效（可能因重新编译或服务重启），请点击“新会话”重新发起。'
                    : t.result.status === 'interrupted'
                      ? '流程已暂停，等待人工核对确认。'
                      : t.result.reply || '（流程已结束，无答复）'}
                </div>
                <div className="chips">
                  <span className={`chip ${t.expired ? 'warn' : t.result.status === 'completed' ? 'applied' : 'proposed'}`}>
                    {t.expired ? '已失效' : t.result.status === 'completed' ? '已完成' : '待确认'}
                  </span>
                  <span className="chip muted">{Math.round(t.result.elapsed_ms)}ms</span>
                </div>
                <Steps trace={t.result.trace} names={names} />
              </div>
            )}
          </div>
        ))}
        {waiting && <ConfirmCard req={waiting} onDecide={decide} disabled={!!busy} />}
      </div>
      <form
        className="chat-input"
        onSubmit={(e) => {
          e.preventDefault()
          run(text, true)
        }}
      >
        <textarea
          rows={2}
          value={text}
          disabled={!!waiting}
          placeholder={waiting ? '请先在上方完成人工确认' : '输入一个真实的理赔问题…'}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              run(text, true)
            }
          }}
        />
        <button className="btn primary" type="submit" disabled={!text.trim() || !!busy || !!waiting}>
          运行
        </button>
      </form>
    </div>
  )
}
