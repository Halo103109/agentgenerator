import { useEffect, useState } from 'react'
import { api } from '../api'
import { useWorkbench } from '../context'
import type { DevTicket, Gap, TicketStatus } from '../types'
import { fmtTime, pct } from '../util'

// ---------------------------------------------------------------------------
// 缺口清单
// ---------------------------------------------------------------------------
export function GapsPanel({ onJump }: { onJump?: () => void } = {}) {
  const { view, busy, act, patch, focusNode, select } = useWorkbench()
  const [filter, setFilter] = useState<'all' | 'business' | 'dev'>('all')
  const gaps = view.gaps.filter((g) => filter === 'all' || g.owner_role === filter)
  const names = Object.fromEntries(view.canvas.nodes.map((n) => [n.id, n.name]))
  const corr = view.correction
  const open = (g: Gap) => {
    if (g.edge_id) {
      select({ kind: 'edge', id: g.edge_id })
      const e = view.canvas.edges.find((x) => x.id === g.edge_id)
      if (e) focusNode(e.source)
    } else if (g.node_id) {
      select({ kind: 'node', id: g.node_id })
      focusNode(g.node_id)
    }
    onJump?.()
  }
  return (
    <div className="panel-body">
      <div className={`corr-card ${corr.degraded ? 'bad' : ''}`}>
        <div className="corr-top">
          <span>上游纠错率</span>
          <b>{pct(corr.rate)}</b>
          <span className="muted">阈值 {pct(corr.threshold)}</span>
        </div>
        <div className="corr-bar"><span style={{ width: `${Math.min(100, (corr.rate / Math.max(corr.threshold, 0.01)) * 100)}%` }} /></div>
        <div className="corr-msg">{corr.message}</div>
      </div>
      <div className="seg">
        {(['all', 'business', 'dev'] as const).map((f) => (
          <button key={f} className={filter === f ? 'on' : ''} onClick={() => setFilter(f)}>
            {f === 'all' ? `全部 ${view.gaps.length}` : f === 'business' ? `业务 ${view.gap_summary.business}` : `开发 ${view.gap_summary.dev}`}
          </button>
        ))}
      </div>
      {!gaps.length && <div className="empty small">🎉 这里没有缺口</div>}
      {gaps.map((g) => (
        <div key={g.gap_id} className={`gap-card ${g.severity}`} onClick={() => open(g)}>
          <div className="gap-top">
            <span className={`sev ${g.severity}`}>{g.severity === 'blocking' ? '阻断' : '提醒'}</span>
            <span className={`owner ${g.owner_role}`}>{g.owner_role === 'business' ? '业务' : '开发'}</span>
            <b>{g.title}</b>
          </div>
          <div className="gap-msg">{g.message}</div>
          {g.suggested_action && <div className="gap-act">→ {g.suggested_action}</div>}
          <div className="gap-foot">
            <span className="muted">{g.node_id ? `📍 ${names[g.node_id] ?? g.node_id}` : ''}</span>
            {(g.code === 'field_undeclared' || g.code === 'expr_unknown_field') && g.field && (
              <button
                className="btn small primary"
                disabled={!!busy}
                onClick={(e) => {
                  e.stopPropagation()
                  patch(
                    [{ op: 'upsert_state_field', state_field: { name: g.field, type: 'str', description: '从缺口一键声明' } }],
                    `已声明字段 ${g.field}`,
                  )
                }}
              >
                ＋ 声明字段 {g.field}
              </button>
            )}
            {g.owner_role === 'dev' &&
              (g.ticket_id && g.ticket_status !== 'resolved' ? (
                <span className="chip ticket">🎫 {g.ticket_id} · {g.ticket_status === 'in_progress' ? '处理中' : '待处理'}</span>
              ) : (
                <button
                  className="btn small ghost"
                  disabled={!!busy}
                  onClick={(e) => {
                    e.stopPropagation()
                    act('ticket', () => api.createTicket(view.session.session_id, { gap_id: g.gap_id }), '已转为开发待办')
                  }}
                >
                  一键转开发待办
                </button>
              ))}
          </div>
        </div>
      ))}
    </div>
  )
}

// ---------------------------------------------------------------------------
// 开发待办
// ---------------------------------------------------------------------------
const TICKET_STATUS: Record<TicketStatus, string> = { open: '待处理', in_progress: '处理中', resolved: '已解决' }

function TicketCard({ t }: { t: DevTicket }) {
  const { view, busy, act, select, focusNode } = useWorkbench()
  const [note, setNote] = useState(t.resolution_note)
  const [assignee, setAssignee] = useState(t.assignee ?? '')
  const [status, setStatus] = useState<TicketStatus>(t.status)
  useEffect(() => {
    setNote(t.resolution_note)
    setAssignee(t.assignee ?? '')
    setStatus(t.status)
  }, [t.ticket_id, t.resolution_note, t.assignee, t.status])
  const node = t.node_id ? view.canvas.nodes.find((n) => n.id === t.node_id) : null
  const dirty = note !== t.resolution_note || assignee !== (t.assignee ?? '') || status !== t.status
  return (
    <div className={`ticket-card ${t.status}`}>
      <div className="gap-top">
        <span className={`tstatus ${t.status}`}>{TICKET_STATUS[t.status]}</span>
        {t.verified && <span className="chip applied">✓ 已验证</span>}
        <b>{t.title}</b>
      </div>
      <div className="muted small">
        {t.ticket_id} · 绑定图纸 v{t.spec_revision} · {fmtTime(t.created_at)}
        {node && (
          <span className="link" onClick={() => { select({ kind: 'node', id: node.id }); focusNode(node.id) }}> · 📍 {node.name}</span>
        )}
      </div>
      {t.context.gap && <div className="gap-msg">{t.context.gap.message}</div>}
      <details>
        <summary>节点上下文 · 期望输入输出 · 样例</summary>
        <pre className="json">{JSON.stringify({ node: t.context.node, expected: t.context.expected, sample: t.context.sample }, null, 2)}</pre>
      </details>
      <div className="row2">
        <input className="input" placeholder="负责人" value={assignee} onChange={(e) => setAssignee(e.target.value)} />
        <select className="input" value={status} onChange={(e) => setStatus(e.target.value as TicketStatus)}>
          {Object.entries(TICKET_STATUS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select>
      </div>
      <textarea className="input" rows={2} placeholder="开发备注（补全了什么、怎么验证）" value={note} onChange={(e) => setNote(e.target.value)} />
      {dirty && (
        <button
          className="btn small primary"
          disabled={!!busy}
          onClick={() => act('ticket', () => api.updateTicket(view.session.session_id, t.ticket_id, { status, assignee, resolution_note: note }), '待办已更新')}
        >
          保存
        </button>
      )}
    </div>
  )
}

export function TicketsPanel() {
  const { view } = useWorkbench()
  const tickets = [...view.tickets].sort((a, b) => Number(a.status === 'resolved') - Number(b.status === 'resolved'))
  return (
    <div className="panel-body">
      <div className="hint-box">
        技术缺口转成的开发待办绑定图纸版本与节点上下文。开发补全绑定、真实试调通过后，待办会<b>自动标为已验证解决</b>。
      </div>
      {!tickets.length && <div className="empty small">还没有开发待办：在“缺口清单”里把技术缺口一键转过来，或在对话里说“帮我给开发提个待办”。</div>}
      {tickets.map((t) => <TicketCard key={t.ticket_id} t={t} />)}
    </div>
  )
}

// ---------------------------------------------------------------------------
// 安全凭证（密码框录入，保存后只显示“已配置”，绝不回显明文）
// ---------------------------------------------------------------------------
export function SecretsPanel() {
  const { view, busy, act } = useWorkbench()
  const [values, setValues] = useState<Record<string, string>>({})
  const [selectedOrigins, setSelectedOrigins] = useState<Record<string, string[]>>({})
  const toggleOrigin = (ref: string, origin: string, defaults: string[]) => {
    setSelectedOrigins((prev) => {
      const cur = prev[ref] ?? defaults
      return { ...prev, [ref]: cur.includes(origin) ? cur.filter((x) => x !== origin) : [...cur, origin] }
    })
  }
  const save = async (ref: string, candidates: string[]) => {
    const value = values[ref]
    if (!value?.trim() || busy) return
    const chosen = candidates.length > 1 ? selectedOrigins[ref] ?? candidates : undefined
    const r = await act(
      'secret',
      () => api.putSecret(ref, value, { session_id: view.session.session_id, origins: chosen }),
      `${ref} 已安全保存`,
    )
    if (r) {
      setValues((v) => ({ ...v, [ref]: '' }))
      await act('refresh', () => api.getSession(view.session.session_id))
    }
  }
  return (
    <div className="panel-body">
      <div className="hint-box">
        🔒 凭证只存放在服务端本地受控文件（权限 0600），接口永远只返回“已配置”，不会出现在聊天记录、Spec 或日志里。
        同一个凭证引用填一次，所有节点自动复用；每个凭证只会发往它绑定的服务地址。
      </div>
      {view.sample_info?.credential_hint && <div className="hint-box soft">💡 {view.sample_info.credential_hint}</div>}
      {!view.secrets.length && <div className="empty small">当前图纸没有需要凭证的接口能力。</div>}
      {view.secrets.map((s) => {
        const candidates = Array.from(new Set([...(s.origins ?? []), ...(s.suggested_origins ?? [])]))
        const picked = selectedOrigins[s.secret_ref] ?? (s.origins.length ? s.origins : candidates)
        const locked = s.source === 'deployment'
        return (
          <div key={s.secret_ref} className="secret-card">
            <div className="gap-top">
              <code className="ref">{s.secret_ref}</code>
              {s.configured ? <span className="chip applied">✓ 已配置</span> : <span className="chip warn">未配置</span>}
              {locked && <span className="chip muted">部署注入</span>}
            </div>
            <div className="muted small">
              只发往：{(s.origins.length ? s.origins : s.suggested_origins ?? []).join('、') || '—'}
              {s.updated_at && ` · 更新于 ${fmtTime(s.updated_at)}`}
            </div>
            {candidates.length > 1 && !locked && (
              <div className="checks">
                {candidates.map((o) => (
                  <label key={o} className={`check ${picked.includes(o) ? 'on' : ''}`}>
                    <input type="checkbox" checked={picked.includes(o)} onChange={() => toggleOrigin(s.secret_ref, o, candidates)} />
                    {o}
                  </label>
                ))}
              </div>
            )}
            <div className="secret-row">
              <input
                className="input"
                type="password"
                autoComplete="new-password"
                disabled={locked || !!busy}
                placeholder={locked ? '由部署环境注入（不可在界面覆盖）' : s.configured ? '已配置（输入新值可覆盖）' : '输入凭证值'}
                value={values[s.secret_ref] ?? ''}
                onChange={(e) => setValues({ ...values, [s.secret_ref]: e.target.value })}
              />
              <button
                className="btn primary"
                disabled={locked || !!busy || !values[s.secret_ref]?.trim() || (candidates.length > 1 && picked.length === 0)}
                onClick={() => save(s.secret_ref, candidates)}
              >
                保存
              </button>
            </div>
          </div>
        )
      })}
    </div>
  )
}
