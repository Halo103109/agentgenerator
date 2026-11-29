import { useState } from 'react'
import { useWorkbench } from '../context'
import { OUTCOME_LABEL } from '../util'
import { GapList, MetaChip, PrefillReview } from './NodeInspector'

const KIND_LABEL = { decision: '决策边（按业务条件分流）', outcome: '结果边（按接口结果分叉）', sequence: '顺序边（无条件）' }

export function EdgeInspector({ edgeId }: { edgeId: string }) {
  const { view, busy, patch, select } = useWorkbench()
  const edge = view.canvas.edges.find((e) => e.id === edgeId)
  const [kind, setKind] = useState(edge?.kind ?? 'decision')
  const [condition, setCondition] = useState(edge?.condition ?? '')
  const [isDefault, setIsDefault] = useState(edge?.is_default ?? false)
  const [outcome, setOutcome] = useState(edge?.outcome ?? '')
  if (!edge) return <div className="empty">边不存在</div>
  const names = Object.fromEntries(view.canvas.nodes.map((n) => [n.id, n.name]))
  const fields = (view.spec.state_fields ?? []).map((f) => f.name)
  const gaps = view.gaps.filter((g) => g.edge_id === edgeId)
  const proposals = view.prefill.filter((p) => p.edge_id === edgeId)
  const save = () => {
    const op: Record<string, unknown> = { op: 'update_edge', edge_id: edge.id }
    if (kind !== edge.kind) op.kind = kind
    if (kind === 'decision') {
      if (isDefault !== edge.is_default) op.is_default = isDefault
      if (!isDefault && condition.trim() !== (edge.condition ?? '')) op.condition = condition.trim() || null
    }
    if (kind === 'outcome' && outcome !== (edge.outcome ?? '')) op.outcome = outcome || null
    if (Object.keys(op).length === 2) return
    patch([op], '边已更新')
  }
  return (
    <div className="inspector">
      <div className="insp-head">
        <div className="insp-title">
          <span className="link" onClick={() => select({ kind: 'node', id: edge.source })}>{names[edge.source]}</span>
          <span className="arrow">→</span>
          <span className="link" onClick={() => select({ kind: 'node', id: edge.target })}>{names[edge.target]}</span>
        </div>
        <div className="insp-sub">
          <code>{edge.id}</code>
          {edge.label && <span>上游标签：「{edge.label}」</span>}
        </div>
      </div>
      <GapList gaps={gaps} />
      <PrefillReview proposals={proposals} />
      <section className="section">
        <div className="section-title">边配置</div>
        <div className="form">
          <label className="field">
            <span className="field-label">边类型</span>
            <select className="input" value={kind} onChange={(e) => setKind(e.target.value as typeof kind)}>
              {Object.entries(KIND_LABEL).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
            </select>
          </label>
          {kind === 'decision' && (
            <>
              <label className="check-line">
                <input type="checkbox" checked={isDefault} onChange={(e) => setIsDefault(e.target.checked)} />
                兜底边（其他条件都不满足时走这条）
              </label>
              {!isDefault && (
                <label className="field">
                  <span className="field-label">
                    分流条件（安全表达式）
                    <MetaChip meta={view.field_meta[`edges.${edge.id}.condition`]} labels={view.provenance_labels} />
                  </span>
                  <input className="input mono" list="edge-fields" value={condition} placeholder='如 intent == "precheck" and bool(policy_no)' onChange={(e) => setCondition(e.target.value)} />
                  <datalist id="edge-fields">{fields.map((f) => <option key={f} value={f} />)}</datalist>
                  <span className="field-hint">只能使用字段名、字面量与 == != &gt; &gt;= &lt; &lt;= and or not in；求值出错会中断运行（绝不滑进兜底边）。</span>
                </label>
              )}
            </>
          )}
          {kind === 'outcome' && (
            <label className="field">
              <span className="field-label">接口结果</span>
              <select className="input" value={outcome} onChange={(e) => setOutcome(e.target.value)}>
                <option value="">未选择</option>
                {Object.entries(OUTCOME_LABEL).map(([k, v]) => <option key={k} value={k}>{v}（{k}）</option>)}
              </select>
            </label>
          )}
          <div className="edge-actions">
            <button className="btn primary" disabled={!!busy} onClick={save}>保存连线</button>
            <button
              className="btn danger"
              disabled={!!busy}
              onClick={async () => {
                const ok = await patch([{ op: 'delete_edge', edge_id: edge.id }], '已删除连线')
                if (ok) select(null)
              }}
            >
              删除连线
            </button>
          </div>
        </div>
      </section>
    </div>
  )
}
