import { useEffect, useState } from 'react'
import { api } from '../api'
import { useWorkbench } from '../context'
import type { CenterTab } from '../types'
import { TYPE_META } from '../util'
import { PrefillReview } from './NodeInspector'
import { GapsPanel, SecretsPanel, TicketsPanel } from './SidePanels'

type DiffTab = 'baseline' | 'compiled' | 'yaml'
type DiffResp = Awaited<ReturnType<typeof api.diff>>

function DiffText({ text }: { text: string }) {
  if (!text) return <div className="empty small">没有差异 ✓</div>
  return (
    <pre className="diff">
      {text.split('\n').map((line, i) => (
        <div
          key={i}
          className={
            line.startsWith('+') && !line.startsWith('+++')
              ? 'add'
              : line.startsWith('-') && !line.startsWith('---')
                ? 'del'
                : line.startsWith('@@')
                  ? 'hunk'
                  : ''
          }
        >
          {line || ' '}
        </div>
      ))}
    </pre>
  )
}

function SpecInlinePanel() {
  const { view } = useWorkbench()
  const [tab, setTab] = useState<DiffTab>('baseline')
  const [data, setData] = useState<Partial<Record<'baseline' | 'compiled', DiffResp>>>({})
  const [error, setError] = useState<string | null>(null)
  const sid = view.session.session_id

  useEffect(() => {
    setData({})
  }, [sid, view.session.revision])

  useEffect(() => {
    const against = tab === 'compiled' ? 'compiled' : 'baseline'
    if (tab === 'compiled' && !view.session.compiled) return
    if (data[against]) return
    let cancelled = false
    setError(null)
    api
      .diff(sid, against)
      .then((d) => {
        if (!cancelled) setData((x) => ({ ...x, [against]: d }))
      })
      .catch((e: Error) => {
        if (!cancelled) setError(e.message)
      })
    return () => {
      cancelled = true
    }
  }, [tab, sid, data, view.session.compiled])

  const base = data.baseline
  const current = tab === 'compiled' ? data.compiled : base
  return (
    <div className="panel-body">
      <div className="seg">
        <button className={tab === 'baseline' ? 'on' : ''} onClick={() => setTab('baseline')}>
          对比导入基线
        </button>
        <button className={tab === 'compiled' ? 'on' : ''} disabled={!view.session.compiled} onClick={() => setTab('compiled')}>
          对比已发布版本
        </button>
        <button className={tab === 'yaml' ? 'on' : ''} onClick={() => setTab('yaml')}>
          完整 Spec YAML
        </button>
      </div>
      {error && <div className="hint-box bad">{error}</div>}
      {tab === 'yaml' && base && <pre className="yaml">{base.spec_yaml}</pre>}
      {tab === 'yaml' && !base && !error && <div className="empty small">加载中…</div>}
      {tab !== 'yaml' && current && (
        <>
          <div className="diff-summary">
            {[
              ['变更节点', current.changed_nodes],
              ['变更边', current.changed_edges],
              ['新增字段', current.added_fields],
              ['移除字段', current.removed_fields],
              ['其他', current.other_changes],
            ].map(([label, items]) =>
              (items as string[]).length ? (
                <div key={label as string}>
                  <span className="muted">{label as string}：</span>
                  {(items as string[]).join('、')}
                </div>
              ) : null,
            )}
          </div>
          <DiffText text={current.text_diff} />
        </>
      )}
      {!current && !error && tab !== 'yaml' && <div className="empty small">加载中…</div>}
    </div>
  )
}

function BotFieldsPanel() {
  const { view, busy, patch } = useWorkbench()
  const [botName, setBotName] = useState(view.spec.bot.name)
  const [displayName, setDisplayName] = useState(view.spec.bot.display_name ?? '')
  const [profile, setProfile] = useState(view.spec.bot.profile ?? '')
  const [boundaries, setBoundaries] = useState((view.spec.bot.boundaries ?? []).join('\n'))
  const [fieldName, setFieldName] = useState('')
  const [fieldType, setFieldType] = useState('str')
  const [fieldDesc, setFieldDesc] = useState('')

  useEffect(() => {
    setBotName(view.spec.bot.name)
    setDisplayName(view.spec.bot.display_name ?? '')
    setProfile(view.spec.bot.profile ?? '')
    setBoundaries((view.spec.bot.boundaries ?? []).join('\n'))
  }, [view.session.session_id, view.session.revision])

  const fields = view.spec.state_fields ?? []
  const saveBot = () => {
    if (!botName.trim() || busy) return
    const bList = boundaries
      .split('\n')
      .map((x) => x.trim())
      .filter(Boolean)
    patch(
      [{ op: 'update_bot_profile', name: botName.trim(), display_name: displayName.trim(), profile: profile.trim(), boundaries: bList }],
      'Bot 信息已更新',
    )
  }
  const addField = async () => {
    const name = fieldName.trim()
    if (!name || busy) return
    const ok = await patch(
      [{ op: 'upsert_state_field', state_field: { name, type: fieldType, description: fieldDesc.trim() || '人工声明字段' } }],
      `已声明字段 ${name}`,
    )
    if (ok) {
      setFieldName('')
      setFieldDesc('')
    }
  }

  return (
    <div className="panel-body">
      <section className="section">
        <div className="section-title">Bot 基本信息与边界</div>
        <div className="form">
          <div className="row2">
            <label className="field">
              <span className="field-label">Bot 英文标识</span>
              <input className="input mono" value={botName} onChange={(e) => setBotName(e.target.value)} />
            </label>
            <label className="field">
              <span className="field-label">显示名称</span>
              <input className="input" value={displayName} onChange={(e) => setDisplayName(e.target.value)} />
            </label>
          </div>
          <label className="field">
            <span className="field-label">职责说明</span>
            <textarea className="input" rows={2} value={profile} onChange={(e) => setProfile(e.target.value)} />
          </label>
          <label className="field">
            <span className="field-label">禁止事项 / 边界（每行一条）</span>
            <textarea className="input" rows={3} value={boundaries} onChange={(e) => setBoundaries(e.target.value)} />
          </label>
          <button className="btn primary" disabled={!!busy || !botName.trim()} onClick={saveBot}>
            保存 Bot 设置
          </button>
        </div>
      </section>

      <section className="section">
        <div className="section-title">状态字段目录（{fields.length} 个）</div>
        <div className="form">
          <div className="row2">
            <input className="input mono" value={fieldName} placeholder="新增字段名，如 in_coverage" onChange={(e) => setFieldName(e.target.value)} />
            <select className="input" value={fieldType} onChange={(e) => setFieldType(e.target.value)}>
              {['str', 'int', 'float', 'bool', 'date', 'dict', 'list', 'any'].map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          </div>
          <input className="input" value={fieldDesc} placeholder="字段说明（可选）" onChange={(e) => setFieldDesc(e.target.value)} />
          <button className="btn small primary" disabled={!!busy || !fieldName.trim()} onClick={addField}>
            ＋ 声明状态字段
          </button>
          <div className="field-catalog">
            {fields.map((f) => (
              <div key={f.name} className="fc-row">
                <code>{f.name}</code>
                <span className="chip muted">{f.type}</span>
                <span className="muted small truncate">{f.description || '—'}</span>
              </div>
            ))}
          </div>
        </div>
      </section>
    </div>
  )
}

function PrefillCenterPanel() {
  const { view, busy, runPrefill } = useWorkbench()
  const [url, setUrl] = useState(view.session.openapi_url ?? 'http://127.0.0.1:8900/openapi.json')
  useEffect(() => {
    setUrl(view.session.openapi_url ?? 'http://127.0.0.1:8900/openapi.json')
  }, [view.session.session_id, view.session.openapi_url])
  const pending = view.prefill.filter((p) => p.status === 'pending')
  return (
    <div className="panel-body">
      <div className="hint-box">
        填入业务系统的 OpenAPI 文档地址，AI 会结合接口契约与历史装配经验生成预填建议。高把握项默认折叠可一键确认，低把握与冲突项会标红供你逐条核对。
      </div>
      <div className="secret-row">
        <input
          className="input"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="OpenAPI 地址，如 http://127.0.0.1:8900/openapi.json"
        />
        <button className="btn ai" disabled={!!busy} onClick={() => runPrefill(url)}>
          {busy === 'prefill' ? '生成中…' : '✨ 生成预填'}
        </button>
      </div>
      {pending.length > 0 ? (
        <PrefillReview proposals={view.prefill} />
      ) : (
        <div className="empty small">
          {view.prefill.length ? '当前预填建议已全部处理 ✓' : '点击上方“生成预填”自动匹配接口、参数映射与提示词。'}
        </div>
      )}
    </div>
  )
}

export function CenterDrawer({ tab, onTab, onClose }: { tab: CenterTab; onTab: (t: CenterTab) => void; onClose: () => void }) {
  const { view } = useWorkbench()
  const openTickets = view.tickets.filter((t) => t.status !== 'resolved').length
  const unconfigured = view.secrets.filter((s) => !s.configured).length
  const pendingPrefill = view.prefill.filter((p) => p.status === 'pending').length
  const counts = Object.fromEntries(Object.keys(TYPE_META).map((t) => [t, view.canvas.nodes.filter((n) => n.execution_type === t).length]))

  useEffect(() => {
    const esc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', esc)
    return () => window.removeEventListener('keydown', esc)
  }, [onClose])

  return (
    <div className="drawer-mask" onClick={onClose}>
      <aside className="center-drawer" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-head">
          <div>
            <b>检查与管理中心</b>
            <span className="muted small"> · {view.session.title} · v{view.session.revision}</span>
          </div>
          <button className="icon-btn" onClick={onClose} title="关闭 (Esc)">
            ✕
          </button>
        </div>

        <div className="drawer-tabs">
          <button className={tab === 'gaps' ? 'on' : ''} onClick={() => onTab('gaps')}>
            缺口与统计
            {view.gap_summary.blocking > 0 ? (
              <span className="badge red">{view.gap_summary.blocking}</span>
            ) : view.gap_summary.warning > 0 ? (
              <span className="badge amber">{view.gap_summary.warning}</span>
            ) : null}
          </button>
          <button className={tab === 'prefill' ? 'on' : ''} onClick={() => onTab('prefill')}>
            AI 预填 {pendingPrefill > 0 && <span className="badge blue">{pendingPrefill}</span>}
          </button>
          <button className={tab === 'secrets' ? 'on' : ''} onClick={() => onTab('secrets')}>
            安全凭证 {unconfigured > 0 && <span className="badge amber">{unconfigured}</span>}
          </button>
          <button className={tab === 'tickets' ? 'on' : ''} onClick={() => onTab('tickets')}>
            开发待办 {openTickets > 0 && <span className="badge blue">{openTickets}</span>}
          </button>
          <button className={tab === 'bot' ? 'on' : ''} onClick={() => onTab('bot')}>
            Bot 与字段
          </button>
          <button className={tab === 'spec' ? 'on' : ''} onClick={() => onTab('spec')}>
            Spec · Diff
          </button>
        </div>

        <div className="drawer-body">
          {tab === 'gaps' && (
            <>
              <div className="stats-strip">
                <div className="stat-box">
                  <span className="muted small">流程规模</span>
                  <b>
                    {view.canvas.nodes.length} 节点 · {view.canvas.edges.length} 关系
                  </b>
                </div>
                <div className="stat-box">
                  <span className="muted small">节点构成</span>
                  <div className="ov-stats">
                    {Object.entries(counts).map(([t, n]) =>
                      n ? (
                        <span key={t} style={{ color: TYPE_META[t as keyof typeof TYPE_META].color }}>
                          {TYPE_META[t as keyof typeof TYPE_META].icon} {TYPE_META[t as keyof typeof TYPE_META].label} {n}
                        </span>
                      ) : null,
                    )}
                  </div>
                </div>
                <div className="stat-box">
                  <span className="muted small">已用状态字段</span>
                  <b>{(view.spec.state_fields ?? []).length} 个</b>
                </div>
              </div>
              <GapsPanel onJump={onClose} />
            </>
          )}
          {tab === 'prefill' && <PrefillCenterPanel />}
          {tab === 'secrets' && <SecretsPanel />}
          {tab === 'tickets' && <TicketsPanel />}
          {tab === 'bot' && <BotFieldsPanel />}
          {tab === 'spec' && <SpecInlinePanel />}
        </div>
      </aside>
    </div>
  )
}
