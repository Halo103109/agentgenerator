import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { api } from '../api'
import { useWorkbench } from '../context'
import type { ExecType, FieldMeta, Gap, PrefillProposal, SpecNode, TypePreview } from '../types'
import { CONF_LABEL, OUTCOME_LABEL, TYPE_META, fmtTime, metaBadge } from '../util'

// ---------------------------------------------------------------------------
// 小部件
// ---------------------------------------------------------------------------
export function MetaChip({ meta, labels }: { meta?: FieldMeta; labels?: Record<string, string> }) {
  const b = metaBadge(meta)
  if (!b || !meta) return null
  const prov = meta.provenance
    .split('+')
    .map((p) => labels?.[p] ?? p)
    .join(' + ')
  return (
    <span className={`meta-chip ${b.tone}`} title={`${prov}${meta.detail ? `：${meta.detail}` : ''}`}>
      {b.text}
    </span>
  )
}

function Field({ label, meta, children, hint }: { label: string; meta?: FieldMeta; children: ReactNode; hint?: string }) {
  const { view } = useWorkbench()
  return (
    <label className="field">
      <span className="field-label">
        {label}
        <MetaChip meta={meta} labels={view.provenance_labels} />
      </span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </label>
  )
}

function listToText(xs: string[] | undefined): string {
  return (xs ?? []).join(', ')
}
function textToList(s: string): string[] {
  return s
    .split(/[,，\s]+/)
    .map((x) => x.trim())
    .filter(Boolean)
}

export function GapList({ gaps }: { gaps: Gap[] }) {
  const { view, busy, act, patch } = useWorkbench()
  if (!gaps.length) return null
  return (
    <div className="gap-inline">
      {gaps.map((g) => (
        <div key={g.gap_id} className={`gap-row ${g.severity}`}>
          <div>
            <b>{g.severity === 'blocking' ? '⛔' : '⚠️'} {g.title}</b>
            <div className="gap-msg">{g.message}</div>
            {g.suggested_action && <div className="gap-act">→ {g.suggested_action}</div>}
          </div>
          {(g.code === 'field_undeclared' || g.code === 'expr_unknown_field') && g.field && (
            <button
              className="btn small primary"
              disabled={!!busy}
              onClick={() =>
                patch(
                  [{ op: 'upsert_state_field', state_field: { name: g.field, type: 'str', description: '从缺口一键声明' } }],
                  `已声明字段 ${g.field}`,
                )
              }
            >
              ＋ 声明字段 {g.field}
            </button>
          )}
          {g.owner_role === 'dev' &&
            (g.ticket_id && g.ticket_status !== 'resolved' ? (
              <span className="chip ticket">🎫 待办中</span>
            ) : (
              <button
                className="btn small ghost"
                disabled={!!busy}
                onClick={() =>
                  act('ticket', () => api.createTicket(view.session.session_id, { gap_id: g.gap_id }), '已转为开发待办（附节点上下文）')
                }
              >
                转开发待办
              </button>
            ))}
        </div>
      ))}
    </div>
  )
}

// ---------------------------------------------------------------------------
// AI 预填审稿：高把握默认折叠，低把握 / 冲突标红
// ---------------------------------------------------------------------------
export function PrefillReview({ proposals }: { proposals: PrefillProposal[] }) {
  const { view, busy, act, toast } = useWorkbench()
  const [openHigh, setOpenHigh] = useState(false)
  const pending = proposals.filter((p) => p.status === 'pending')
  if (!pending.length) return null
  const sid = view.session.session_id
  const high = pending.filter((p) => p.confidence === 'high' && !p.conflict)
  const review = pending.filter((p) => !(p.confidence === 'high' && !p.conflict))
  const apply = async (ids: string[], okMsg: string) => {
    if (busy) return
    const r = await act('prefill-apply', () => api.applyPrefill(sid, { base_revision: view.session.revision, proposal_ids: ids }))
    if (!r) return
    if (r.failed.length === 0 && r.applied.length > 0) {
      toast(okMsg, 'ok')
    } else if (r.applied.length > 0 && r.failed.length > 0) {
      toast(`已应用 ${r.applied.length} 项，${r.failed.length} 项失败：${r.failed[0].error}`, 'warn')
    } else if (r.failed.length > 0) {
      toast(`未应用：${r.failed[0].error}`, 'error')
    } else {
      toast('没有可应用的预填项', 'info')
    }
  }
  const dismiss = (id: string) => {
    if (busy) return
    act('prefill-apply', () => api.applyPrefill(sid, { base_revision: view.session.revision, dismiss_ids: [id] }), '已忽略该建议')
  }
  const card = (p: PrefillProposal) => (
    <div key={p.proposal_id} className={`proposal ${p.conflict ? 'conflict' : p.confidence}`}>
      <div className="proposal-head">
        <span className={`conf ${p.conflict ? 'conflict' : p.confidence}`}>{p.conflict ? '冲突' : CONF_LABEL[p.confidence]}</span>
        <b>{p.title}</b>
      </div>
      <div className="proposal-sum">{p.summary}</div>
      <div className="proposal-why">
        出处：{p.provenance.map((x) => view.provenance_labels[x] ?? x).join(' + ')} · {p.reason}
      </div>
      <div className="proposal-actions">
        <button className="btn small ghost" disabled={!!busy} onClick={() => dismiss(p.proposal_id)}>
          忽略
        </button>
        <button className="btn small primary" disabled={!!busy} onClick={() => apply([p.proposal_id], '已采纳 AI 预填')}>
          采纳
        </button>
      </div>
    </div>
  )
  return (
    <section className="section ai-section">
      <div className="section-title">
        ✨ AI 预填建议
        <span className="muted">（{pending.length} 条待审）</span>
      </div>
      {high.length > 0 && (
        <div className="high-group">
          <button className="collapse" onClick={() => setOpenHigh(!openHigh)}>
            {openHigh ? '▾' : '▸'} 高把握 {high.length} 项（默认折叠）
          </button>
          <button className="btn small ok" disabled={!!busy} onClick={() => apply(high.map((p) => p.proposal_id), `已确认 ${high.length} 项高把握预填`)}>
            一键确认高把握项
          </button>
          {openHigh && <div className="proposal-list">{high.map(card)}</div>}
        </div>
      )}
      {review.length > 0 && <div className="proposal-list">{review.map(card)}</div>}
    </section>
  )
}

// ---------------------------------------------------------------------------
// 类型切换（先看影响预览）
// ---------------------------------------------------------------------------
function TypeSwitch({ node }: { node: SpecNode }) {
  const { view, busy, act, patch } = useWorkbench()
  const [preview, setPreview] = useState<TypePreview | null>(null)
  const ask = async (to: ExecType) => {
    if (to === node.execution_type || busy) return
    const p = await act('preview', () => api.typePreview(view.session.session_id, node.id, to))
    if (p) setPreview(p)
  }
  const confirm = async () => {
    if (!preview || busy) return
    const ok = await patch([{ op: 'set_node_execution_type', node_id: node.id, execution_type: preview.to_type }],
      `已切换为${TYPE_META[preview.to_type].label}节点`)
    if (ok) setPreview(null)
  }
  return (
    <>
      <div className="type-switch">
        {(Object.keys(TYPE_META) as ExecType[]).map((t) => (
          <button
            key={t}
            disabled={!!busy}
            className={`type-btn ${t === node.execution_type ? 'active' : ''}`}
            style={t === node.execution_type ? { background: TYPE_META[t].soft, color: TYPE_META[t].color, borderColor: TYPE_META[t].color } : undefined}
            title={TYPE_META[t].hint}
            onClick={() => ask(t)}
          >
            {TYPE_META[t].icon} {TYPE_META[t].label}
          </button>
        ))}
      </div>
      {preview && (
        <div className="modal-mask" onClick={() => setPreview(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <h3>
              切换「{preview.node_name}」：{TYPE_META[preview.from_type].label} → {TYPE_META[preview.to_type].label}
            </h3>
            {preview.cleared.length > 0 && (
              <div className="pv-block bad">
                <b>将清空</b>
                <ul>{preview.cleared.map((x, i) => <li key={i}>{x}</li>)}</ul>
              </div>
            )}
            {preview.added.length > 0 && (
              <div className="pv-block good">
                <b>将新增（默认草稿，需审核）</b>
                <ul>{preview.added.map((x, i) => <li key={i}>{x}</li>)}</ul>
              </div>
            )}
            <div className="pv-io">
              <div>入参：{preview.inputs_before.join('、') || '—'} → <b>{preview.inputs_after.join('、') || '—'}</b></div>
              <div>出参：{preview.outputs_before.join('、') || '—'} → <b>{preview.outputs_after.join('、') || '—'}</b></div>
            </div>
            {preview.affected_edges.length > 0 && (
              <div className="pv-block">
                <b>受影响的出边</b>
                <ul>{preview.affected_edges.map((e) => <li key={e.edge_id}>→ {e.target}：{e.before} ⇒ {e.after}</li>)}</ul>
              </div>
            )}
            {preview.downstream_readers.length > 0 && (
              <div className="pv-block warn">
                <b>下游读取受影响</b>
                <ul>{preview.downstream_readers.map((d) => <li key={d.node_id}>{d.node_name}：{d.fields.join('、')}</li>)}</ul>
              </div>
            )}
            {preview.warnings.map((w, i) => <div key={i} className="pv-warning">⚠️ {w}</div>)}
            <div className="modal-actions">
              <button className="btn ghost" onClick={() => setPreview(null)}>取消</button>
              <button className="btn primary" disabled={!!busy} onClick={confirm}>确认切换</button>
            </div>
          </div>
        </div>
      )}
    </>
  )
}

// ---------------------------------------------------------------------------
// 四类节点配置表单
// ---------------------------------------------------------------------------
function ApiForm({ node }: { node: SpecNode }) {
  const { view, busy, patch } = useWorkbench()
  const caps = view.spec.capabilities ?? []
  const meta = (k: string) => view.field_meta[`nodes.${node.id}.api.${k}`]
  const [cap, setCap] = useState(node.api?.capability ?? caps[0]?.id ?? '')
  const [opId, setOpId] = useState(node.api?.operation_id ?? '')
  const [mapping, setMapping] = useState<Record<string, string>>({ ...node.api?.path_params, ...node.api?.query_params })
  const [result, setResult] = useState(node.api?.result_field ?? '')
  const [timeout, setTimeoutS] = useState(String(node.api?.timeout_s ?? 10))
  const capability = caps.find((c) => c.id === cap)
  const op = capability?.operations.find((o) => o.operation_id === opId)
  const docOp = view.capabilities.find((c) => c.capability_id === cap)?.operations.find((o) => o.operation_id === opId)
  const required = new Set([...(op?.path_params ?? []), ...(docOp?.parameters.filter((p) => p.required).map((p) => p.name) ?? [])])
  const params = [...(op?.path_params ?? []), ...(op?.query_params ?? [])]
  const fields = (view.spec.state_fields ?? []).map((f) => f.name)

  if (!caps.length) {
    return <div className="hint-box">还没有接口能力：在顶部填 OpenAPI 地址并点“一键 AI 预填”，或把这个缺口转开发待办。</div>
  }
  const save = () => {
    const pp: Record<string, string> = {}
    const qp: Record<string, string> = {}
    for (const p of op?.path_params ?? []) if (mapping[p]?.trim()) pp[p] = mapping[p].trim()
    for (const p of op?.query_params ?? []) if (mapping[p]?.trim()) qp[p] = mapping[p].trim()
    patch(
      [{ op: 'update_node_config', node_id: node.id, api: { capability: cap, operation_id: opId, path_params: pp, query_params: qp, result_field: result.trim() || null, timeout_s: Number(timeout) || 10 } }],
      '接口配置已保存',
    )
  }
  return (
    <div className="form">
      <Field label="接口能力" meta={meta('capability')}>
        <select className="input" value={cap} onChange={(e) => { setCap(e.target.value); setOpId('') }}>
          {caps.map((c) => <option key={c.id} value={c.id}>{c.id}{c.title ? ` · ${c.title}` : ''}</option>)}
        </select>
      </Field>
      <Field label="接口操作（operationId）" meta={meta('operation_id')}>
        <select className="input" value={opId} onChange={(e) => setOpId(e.target.value)}>
          <option value="">选择操作…</option>
          {capability?.operations.map((o) => (
            <option key={o.operation_id} value={o.operation_id}>
              {o.operation_id} · {o.method} {o.path}
            </option>
          ))}
        </select>
      </Field>
      {params.length > 0 && (
        <Field label="参数映射（接口参数 ← State 字段 / 表达式）" meta={meta('path_params') ?? meta('query_params')}>
          <div className="mapping">
            {params.map((p) => (
              <div key={p} className={`map-row ${required.has(p) && !mapping[p] ? 'missing' : ''}`}>
                <code>{p}{required.has(p) ? ' *' : ''}</code>
                <span>←</span>
                <input className="input" list="state-fields" value={mapping[p] ?? ''} placeholder={required.has(p) ? '必填' : '可选'} onChange={(e) => setMapping({ ...mapping, [p]: e.target.value })} />
              </div>
            ))}
          </div>
          <datalist id="state-fields">{fields.map((f) => <option key={f} value={f} />)}</datalist>
        </Field>
      )}
      <div className="row2">
        <Field label="结果写入字段" meta={meta('result_field')}>
          <input className="input" value={result} onChange={(e) => setResult(e.target.value)} placeholder="如 policy" />
        </Field>
        <Field label="超时（秒）" meta={meta('timeout_s')}>
          <input className="input" type="number" min={0.1} max={300} step={0.5} value={timeout} onChange={(e) => setTimeoutS(e.target.value)} />
        </Field>
      </div>
      <button className="btn primary" disabled={!cap || !opId || !!busy} onClick={save}>保存接口配置</button>
    </div>
  )
}

function RuleForm({ node }: { node: SpecNode }) {
  const { view, busy, patch } = useWorkbench()
  const [desc, setDesc] = useState(node.rule?.description ?? '')
  const [rows, setRows] = useState(node.rule?.assignments ?? [])
  const decisions = view.canvas.edges.filter((e) => e.source === node.id && e.kind === 'decision')
  return (
    <div className="form">
      <Field label="规则说明" meta={view.field_meta[`nodes.${node.id}.rule.description`]}>
        <textarea className="input" rows={2} value={desc} onChange={(e) => setDesc(e.target.value)} />
      </Field>
      <Field label="赋值规则（按顺序求值，不调大模型）" meta={view.field_meta[`nodes.${node.id}.rule.assignments`]}>
        <div className="assign-list">
          {rows.map((r, i) => (
            <div key={i} className="assign-row">
              <input className="input field-name" value={r.field} placeholder="字段" onChange={(e) => setRows(rows.map((x, j) => (j === i ? { ...x, field: e.target.value } : x)))} />
              <span>=</span>
              <input className="input mono" value={r.expr} placeholder='安全表达式，如 policy["status"] == "有效"' onChange={(e) => setRows(rows.map((x, j) => (j === i ? { ...x, expr: e.target.value } : x)))} />
              <button className="icon-btn" title="删除" onClick={() => setRows(rows.filter((_, j) => j !== i))}>✕</button>
            </div>
          ))}
          <button className="btn small ghost" onClick={() => setRows([...rows, { field: '', expr: '' }])}>＋ 添加规则</button>
        </div>
      </Field>
      {decisions.length > 0 && (
        <div className="hint-box">该节点有 {decisions.length} 条决策出边：分流条件请点击画布上的边编辑。</div>
      )}
      <button
        className="btn primary"
        disabled={!!busy}
        onClick={() => patch([{ op: 'update_node_config', node_id: node.id, rule: { description: desc, assignments: rows.filter((r) => r.field.trim() && r.expr.trim()) } }], '规则已保存')}
      >
        保存规则
      </button>
    </div>
  )
}

function AgentForm({ node }: { node: SpecNode }) {
  const { view, busy, patch } = useWorkbench()
  const a = node.agent
  const [instruction, setInstruction] = useState(a?.instruction ?? '')
  const [reads, setReads] = useState(listToText(a?.reads))
  const [writes, setWrites] = useState(listToText(a?.writes ?? ['reply']))
  const [attempts, setAttempts] = useState(String(a?.max_attempts ?? 2))
  const m = (k: string) => view.field_meta[`nodes.${node.id}.agent.${k}`]
  return (
    <div className="form">
      <Field label="提示词（当前步骤指令）" meta={m('instruction')} hint="Agent 只能写下方声明的字段，无法改变流程走向。">
        <textarea className="input" rows={8} value={instruction} onChange={(e) => setInstruction(e.target.value)} />
      </Field>
      <div className="row2">
        <Field label="读取字段" meta={m('reads')}>
          <input className="input" value={reads} onChange={(e) => setReads(e.target.value)} placeholder="逗号分隔" />
        </Field>
        <Field label="可写字段" meta={m('writes')}>
          <input className="input" value={writes} onChange={(e) => setWrites(e.target.value)} placeholder="如 reply" />
        </Field>
      </div>
      <Field label="最大尝试次数（字段校验失败时带错误重试）" meta={m('max_attempts')}>
        <input className="input" type="number" min={1} max={5} value={attempts} onChange={(e) => setAttempts(e.target.value)} />
      </Field>
      <button
        className="btn primary"
        disabled={!instruction.trim() || !!busy}
        onClick={() =>
          patch([{ op: 'update_node_config', node_id: node.id, agent: { instruction, reads: textToList(reads), writes: textToList(writes), max_attempts: Number(attempts) || 2 } }], 'Agent 配置已保存')
        }
      >
        保存 Agent 配置
      </button>
    </div>
  )
}

function HumanForm({ node }: { node: SpecNode }) {
  const { view, busy, patch } = useWorkbench()
  const h = node.human
  const [title, setTitle] = useState(h?.title ?? `请确认：${node.name}`)
  const [shown, setShown] = useState<string[]>(h?.show_fields ?? [])
  const [decision, setDecision] = useState(h?.decision_field ?? 'human_approved')

  // 仅收集本节点真正相关的字段：1) 已选展示字段 2) 沿图直连上游节点产出的字段；其他全局字段折叠收起，不再把所有 25 个字段混摊在一起
  const { fieldMap, directUpstream, otherUpstream, otherFields } = useMemo(() => {
    const fMap = new Map((view.spec.state_fields ?? []).map((f) => [f.name, f]))
    const byId = new Map(view.canvas.nodes.map((n) => [n.id, n]))
    const parents = new Map<string, string[]>()
    for (const e of view.canvas.edges) {
      const arr = parents.get(e.target) ?? []
      arr.push(e.source)
      parents.set(e.target, arr)
    }
    const direct = new Set<string>()
    for (const pid of parents.get(node.id) ?? []) {
      const pn = byId.get(pid)
      for (const w of pn?.writes ?? []) if (w && w !== decision) direct.add(w)
    }
    // 沿上游祖先路径收集可达的上游字段（排除无关分支与下游节点）
    const ancestorWrites = new Set<string>()
    const visited = new Set<string>([node.id])
    const stack = [...(parents.get(node.id) ?? [])]
    while (stack.length) {
      const cur = stack.pop()!
      if (visited.has(cur)) continue
      visited.add(cur)
      const cn = byId.get(cur)
      for (const w of cn?.writes ?? []) if (w && w !== decision && !direct.has(w)) ancestorWrites.add(w)
      for (const pp of parents.get(cur) ?? []) if (!visited.has(pp)) stack.push(pp)
    }
    const allDeclared = (view.spec.state_fields ?? []).map((f) => f.name).filter((f) => f !== decision)
    const others = allDeclared.filter((f) => !direct.has(f) && !ancestorWrites.has(f))
    return {
      fieldMap: fMap,
      directUpstream: Array.from(direct),
      otherUpstream: Array.from(ancestorWrites),
      otherFields: others,
    }
  }, [view.spec.state_fields, view.canvas.nodes, view.canvas.edges, node.id, decision])

  const toggle = (f: string) => setShown((prev) => (prev.includes(f) ? prev.filter((x) => x !== f) : [...prev, f]))
  const fieldHint = (name: string) => {
    const f = fieldMap.get(name)
    return f?.description ? `${name}（${f.type}）：${f.description}` : name
  }
  const m = (k: string) => view.field_meta[`nodes.${node.id}.human.${k}`]
  const suggestedDirect = directUpstream.filter((f) => !shown.includes(f))
  const moreUpstream = otherUpstream.filter((f) => !shown.includes(f))
  const moreGlobal = otherFields.filter((f) => !shown.includes(f))
  const moreCount = moreUpstream.length + moreGlobal.length

  return (
    <div className="form">
      <Field label="确认标题" meta={m('title')}>
        <input className="input" value={title} onChange={(e) => setTitle(e.target.value)} />
      </Field>

      <Field
        label={`展示给审核人的字段（已选 ${shown.length} 项）`}
        meta={m('show_fields')}
        hint="只展示审核人需要核对的核心属性；确认结果绑定这些字段的内容哈希。"
      >
        <div className="selected-chips">
          {shown.map((f) => (
            <span key={f} className="sel-chip" title={fieldHint(f)}>
              <span>{f}</span>
              <button type="button" className="sel-chip-x" onClick={() => toggle(f)} title="移除该展示字段">
                ✕
              </button>
            </span>
          ))}
          {!shown.length && <span className="muted small">暂未选择展示字段，从下方点选添加</span>}
        </div>

        {suggestedDirect.length > 0 && (
          <div className="field-picker-group">
            <span className="muted tiny">上一步产出字段（点击添加）：</span>
            <div className="checks">
              {suggestedDirect.map((f) => (
                <button key={f} type="button" className="check add-pill" title={fieldHint(f)} onClick={() => toggle(f)}>
                  ＋ {f}
                </button>
              ))}
            </div>
          </div>
        )}

        {moreCount > 0 && (
          <details className="more-fields">
            <summary>＋ 从更多上游 / 流程字段中选用（{moreCount}）</summary>
            {moreUpstream.length > 0 && (
              <div className="field-picker-group">
                <span className="muted tiny">本路径更早步骤产出：</span>
                <div className="checks">
                  {moreUpstream.map((f) => (
                    <button key={f} type="button" className="check add-pill" title={fieldHint(f)} onClick={() => toggle(f)}>
                      ＋ {f}
                    </button>
                  ))}
                </div>
              </div>
            )}
            {moreGlobal.length > 0 && (
              <div className="field-picker-group">
                <span className="muted tiny">其他分支 / 流程字段：</span>
                <div className="checks">
                  {moreGlobal.map((f) => (
                    <button key={f} type="button" className="check add-pill muted-pill" title={fieldHint(f)} onClick={() => toggle(f)}>
                      ＋ {f}
                    </button>
                  ))}
                </div>
              </div>
            )}
          </details>
        )}
      </Field>

      <Field label="确认结果写入字段" meta={m('decision_field')}>
        <input className="input" value={decision} onChange={(e) => setDecision(e.target.value)} />
      </Field>
      <button className="btn primary" disabled={!!busy} onClick={() => patch([{ op: 'update_node_config', node_id: node.id, human: { title, show_fields: shown, decision_field: decision } }], '人工确认配置已保存')}>
        保存人工确认配置
      </button>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 真实试调卡片
// ---------------------------------------------------------------------------
function TestCallCard({ node }: { node: SpecNode }) {
  const { view, act, busy, toast } = useWorkbench()
  const apiCfg = node.api
  const cap = view.spec.capabilities?.find((c) => c.id === apiCfg?.capability)
  const op = cap?.operations.find((o) => o.operation_id === apiCfg?.operation_id)
  const hints = (apiCfg && view.test_hints[apiCfg.operation_id]) || {}
  const params = useMemo(() => [...(op?.path_params ?? []), ...(op?.query_params ?? [])], [op])
  const paramSig = params.join(',')
  const [values, setValues] = useState<Record<string, string>>({})
  useEffect(() => {
    setValues(Object.fromEntries(params.map((p) => [p, hints[p] ?? ''])))
  }, [node.id, apiCfg?.operation_id, paramSig])
  const state = view.verifications[node.id]
  const rec = state?.record
  if (!apiCfg || !op) return null
  const statusText: Record<string, string> = { verified: '试调通过', mock_verified: '模拟验证', failed: '未通过', invalidated: '已失效，需重新试调', none: '尚未试调' }
  const runTest = async () => {
    const r = await act('test-call', () =>
      api.testCall(view.session.session_id, node.id, Object.fromEntries(Object.entries(values).filter(([, v]) => v.trim()))),
    )
    if (!r) return
    if (r.verification.status === 'verified') toast('试调通过 ✓', 'ok')
    else if (r.verification.status === 'mock_verified') toast('模拟验证通过（发布前仍需真实试调）', 'warn')
    else toast(`试调未通过：${r.verification.note}`, 'error')
  }
  return (
    <section className="section test-card">
      <div className="section-title">
        🧪 真实试调
        <span className={`v-status ${state?.status ?? 'none'}`}>{statusText[state?.status ?? 'none']}</span>
      </div>
      <div className="muted small">
        {op.method} {cap?.base_url}{op.path} · 只读接口 · 走出站白名单与凭证 origin 绑定
      </div>
      <div className="mapping">
        {params.map((p) => (
          <div key={p} className="map-row">
            <code>{p}</code>
            <input className="input" value={values[p] ?? ''} placeholder={`测试值（映射自 ${apiCfg.path_params[p] ?? apiCfg.query_params[p] ?? '—'}）`} onChange={(e) => setValues({ ...values, [p]: e.target.value })} />
          </div>
        ))}
      </div>
      <button className="btn ok" disabled={!!busy} onClick={runTest}>
        {busy === 'test-call' ? '调用中…' : '立即试调'}
      </button>
      {rec && (
        <div className={`result ${rec.status}`}>
          <div className="result-head">
            <span className="code">HTTP {rec.status_code ?? '—'}</span>
            <span>{OUTCOME_LABEL[rec.outcome ?? ''] ?? rec.outcome}</span>
            <span className="muted">{rec.elapsed_ms}ms · {fmtTime(rec.created_at)}</span>
          </div>
          {rec.note && <div className="result-note">{rec.note}</div>}
          <pre className="json">{JSON.stringify(rec.response_summary.body ?? rec.response_summary.body_preview ?? rec.response_summary.error ?? null, null, 2)}</pre>
        </div>
      )}
    </section>
  )
}

// ---------------------------------------------------------------------------
export function NodeInspector({ nodeId }: { nodeId: string }) {
  const { view, busy, patch, requestDeleteNode } = useWorkbench()
  const node = view.spec.graph.nodes.find((n) => n.id === nodeId)
  const canvas = view.canvas.nodes.find((n) => n.id === nodeId)
  const up = view.upstream[nodeId]
  const [name, setName] = useState(node?.name ?? '')
  useEffect(() => setName(node?.name ?? ''), [node?.name, nodeId])
  if (!node || !canvas) return <div className="empty">节点不存在</div>
  const gaps = view.gaps.filter((g) => g.node_id === nodeId && !g.edge_id)
  const proposals = view.prefill.filter((p) => p.node_id === nodeId && !p.edge_id)
  const formKey = `${nodeId}:${view.session.revision}`
  const meta = TYPE_META[node.execution_type]
  return (
    <div className="inspector">
      <div className="insp-head" style={{ borderColor: meta.color }}>
        <div className="insp-title">
          <input className="name-input" value={name} onChange={(e) => setName(e.target.value)} />
          {name.trim() && name !== node.name && (
            <button className="btn small primary" disabled={!!busy} onClick={() => patch([{ op: 'update_node_config', node_id: node.id, name: name.trim() }], '已改名')}>
              保存名称
            </button>
          )}
          <MetaChip meta={view.field_meta[`nodes.${nodeId}.name`]} labels={view.provenance_labels} />
        </div>
        <div className="insp-sub">
          <code>{node.id}</code>
          {canvas.step_key && <span>step_key：{canvas.step_key}</span>}
          {canvas.is_entry ? (
            <span className="wf-tag entry">入口</span>
          ) : (
            <button className="btn small ghost" disabled={!!busy} onClick={() => patch([{ op: 'set_entry', node_id: node.id }], `已将「${node.name}」设为流程入口`)}>
              设为入口
            </button>
          )}
          {node.needs_review ? (
            <button className="btn small ok" disabled={!!busy} onClick={() => patch([{ op: 'update_node_config', node_id: node.id, reviewed: true }], '已标记为已审核')}>
              ✓ 标记已审核
            </button>
          ) : (
            <span className="chip applied">已审核</span>
          )}
          <span className="wf-spacer" />
          <button
            className="btn small danger"
            disabled={!!busy || view.canvas.nodes.length <= 1}
            title={view.canvas.nodes.length <= 1 ? '至少保留 1 个节点' : '删除该节点（级联清理连线）'}
            onClick={() => requestDeleteNode(node.id)}
          >
            删除
          </button>
        </div>
      </div>

      <section className="section">
        <div className="section-title">
          执行类型 <MetaChip meta={view.field_meta[`nodes.${nodeId}.execution_type`]} labels={view.provenance_labels} />
        </div>
        <TypeSwitch node={node} />
        <div className="muted small">{meta.hint}</div>
      </section>

      <GapList gaps={gaps} />
      <PrefillReview proposals={proposals} />

      <section className="section">
        <div className="section-title">{meta.icon} {meta.label}节点配置</div>
        {node.execution_type === 'api' && <ApiForm key={formKey} node={node} />}
        {node.execution_type === 'rule' && <RuleForm key={formKey} node={node} />}
        {node.execution_type === 'agent' && <AgentForm key={formKey} node={node} />}
        {node.execution_type === 'human' && <HumanForm key={formKey} node={node} />}
      </section>

      {node.execution_type === 'api' && <TestCallCard node={node} />}

      {up && (
        <details className="section upstream">
          <summary className="section-title">📜 上游原文出处与本体</summary>
          <table className="kv">
            <tbody>
              <tr><th>原始 label</th><td>{up.raw_label ?? '—'}{up.label_truncated && <span className="chip warn">疑似截断</span>}</td></tr>
              <tr><th>业务类型</th><td>{up.business_type ?? '—'}</td></tr>
              <tr><th>结构角色</th><td>kind={up.structural_role.kind ?? '—'} · role={up.structural_role.role ?? '—'}</td></tr>
              <tr><th>本体</th><td>{up.ontology.status}{up.ontology.class_label ? ` · ${up.ontology.class_label}` : ''}</td></tr>
              <tr><th>classId</th><td className="mono">{up.ontology.class_id ?? '—'}</td></tr>
              <tr><th>初判</th><td>{TYPE_META[up.suggestion.type].label}（{CONF_LABEL[up.suggestion.confidence]}）：{up.suggestion.reason}</td></tr>
              <tr><th>accepted</th><td>{String(up.accepted)}</td></tr>
              {Object.entries(up.properties).map(([k, v]) => (
                <tr key={k}><th>{k}</th><td>{typeof v === 'object' ? JSON.stringify(v) : String(v)}</td></tr>
              ))}
            </tbody>
          </table>
          {up.review_reasons.length > 0 && <ul className="reasons">{up.review_reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>}
        </details>
      )}
    </div>
  )
}
