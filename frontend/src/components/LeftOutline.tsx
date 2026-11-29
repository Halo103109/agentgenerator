import { useMemo, useState } from 'react'
import { useWorkbench } from '../context'
import type { CanvasEdge, CanvasNode, OntologyGroup } from '../types'
import { TYPE_META, buildOntologyGroups } from '../util'

export const ONTOLOGY_DND_MIME = 'application/x-agentgenerator-ontology'

type StepFilter = 'all' | 'blocking' | 'review'

/** 按流程入口 BFS + 坐标顺序排出一份平铺、直觉、好懂的步骤清单 */
function orderSteps(nodes: CanvasNode[], edges: CanvasEdge[], entry: string): CanvasNode[] {
  const byId = new Map(nodes.map((n) => [n.id, n]))
  const out = new Map<string, string[]>()
  for (const e of edges) {
    const arr = out.get(e.source) ?? []
    arr.push(e.target)
    out.set(e.source, arr)
  }
  const depth = new Map<string, number>()
  const start = byId.has(entry) ? entry : nodes[0]?.id
  if (start) {
    depth.set(start, 0)
    const queue = [start]
    while (queue.length) {
      const id = queue.shift()!
      const d = depth.get(id) ?? 0
      for (const next of out.get(id) ?? []) {
        if (!depth.has(next)) {
          depth.set(next, d + 1)
          queue.push(next)
        }
      }
    }
  }
  return [...nodes].sort((a, b) => {
    const da = depth.get(a.id) ?? 999
    const db = depth.get(b.id) ?? 999
    if (da !== db) return da - db
    const ax = a.x ?? 0
    const bx = b.x ?? 0
    if (ax !== bx) return ax - bx
    return (a.y ?? 0) - (b.y ?? 0)
  })
}

export function LeftOutline() {
  const { view, selection, select, focusNode, ontologyFilter, setOntologyFilter } = useWorkbench()
  const [filter, setFilter] = useState<StepFilter>('all')
  const [query, setQuery] = useState('')

  const groups = useMemo(
    () => buildOntologyGroups(view.canvas.nodes, view.upstream),
    [view.canvas.nodes, view.upstream],
  )
  const orderedNodes = useMemo(
    () => orderSteps(view.canvas.nodes, view.canvas.edges, view.canvas.entry),
    [view.canvas.nodes, view.canvas.edges, view.canvas.entry],
  )
  const outMap = useMemo(() => {
    const map = new Map<string, CanvasEdge[]>()
    for (const e of view.canvas.edges) {
      const arr = map.get(e.source) ?? []
      arr.push(e)
      map.set(e.source, arr)
    }
    return map
  }, [view.canvas.edges])
  const nodeNames = useMemo(
    () => Object.fromEntries(view.canvas.nodes.map((n) => [n.id, n.name])),
    [view.canvas.nodes],
  )

  const selectedNodeId = selection?.kind === 'node' ? selection.id : null
  const blockingCount = view.canvas.nodes.filter((n) => n.gaps.blocking > 0).length
  const reviewCount = view.canvas.nodes.filter((n) => n.needs_review).length

  const visibleSteps = orderedNodes.filter((n) => {
    if (filter === 'blocking' && n.gaps.blocking === 0) return false
    if (filter === 'review' && !n.needs_review) return false
    if (query.trim()) {
      const q = query.trim().toLowerCase()
      return n.name.toLowerCase().includes(q) || (n.class_label ?? '').toLowerCase().includes(q) || (n.step_key ?? '').toLowerCase().includes(q)
    }
    return true
  })

  const pickNode = (id: string) => {
    select({ kind: 'node', id })
    focusNode(id)
  }

  const onDragOntology = (e: React.DragEvent, g: OntologyGroup) => {
    e.dataTransfer.effectAllowed = 'copy'
    e.dataTransfer.setData(
      ONTOLOGY_DND_MIME,
      JSON.stringify({
        class_id: g.classId,
        class_label: g.label,
        color: g.color,
        execution_type: g.defaultExecType,
      }),
    )
  }

  return (
    <aside className="left-outline">
      {/* 偏上部框：本体类型卡片（直接拖到画布添加该类型节点，点击筛选高亮） */}
      <section className="ontology-box">
        <div className="box-head">
          <div className="box-title">
            <span>本体类型</span>
            <span className="count-chip">{groups.length}</span>
          </div>
          {ontologyFilter ? (
            <button className="link-btn" onClick={() => setOntologyFilter(null)}>
              取消筛选
            </button>
          ) : (
            <span className="muted tiny">拖卡片到画布建节点</span>
          )}
        </div>

        <div className="ont-card-grid">
          {groups.map((g) => {
            const active = ontologyFilter === g.key
            const meta = TYPE_META[g.defaultExecType]
            return (
              <div
                key={g.key}
                className={`ont-card ${active ? 'active' : ''}`}
                style={{ ['--ont-accent' as string]: g.color }}
                draggable
                onDragStart={(e) => onDragOntology(e, g)}
                onClick={() => setOntologyFilter(active ? null : g.key)}
                title={`${g.label}（默认：${meta.label}节点）\n拖到画布新建该类型节点；单击高亮/筛选已有节点`}
              >
                <div className="ont-card-top">
                  <span className="ont-card-icon" style={{ color: meta.color, background: meta.soft }}>
                    {meta.icon}
                  </span>
                  <span className="ont-grip" aria-hidden="true">⋮⋮</span>
                </div>
                <div className="ont-card-name" title={g.label}>
                  {g.label}
                </div>
                <div className="ont-card-foot">
                  <span className={`ont-tag ${g.bound ? 'bound' : ''}`}>{g.bound ? '本体' : '自定义'}</span>
                  <span className="muted tiny">{g.nodes.length} 个</span>
                </div>
              </div>
            )
          })}
        </div>
      </section>

      {/* 下半部分：清晰直观的流程步骤清单（替代难懂的递归嵌套树） */}
      <section className="hierarchy-box">
        <div className="box-head">
          <div className="box-title">
            <span>流程步骤</span>
            <span className="count-chip">{view.canvas.nodes.length}</span>
          </div>
        </div>

        <div className="step-filters">
          <div className="step-pills">
            <button className={filter === 'all' ? 'on' : ''} onClick={() => setFilter('all')}>
              全部
            </button>
            <button className={filter === 'blocking' ? 'on' : ''} onClick={() => setFilter('blocking')}>
              阻断 {blockingCount > 0 && <i>{blockingCount}</i>}
            </button>
            <button className={filter === 'review' ? 'on' : ''} onClick={() => setFilter('review')}>
              待审 {reviewCount > 0 && <i>{reviewCount}</i>}
            </button>
          </div>
          <input
            className="step-search"
            value={query}
            placeholder="搜索步骤名…"
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>

        <div className="step-list">
          {!visibleSteps.length && <div className="empty small">没有符合条件的步骤</div>}
          {visibleSteps.map((n, idx) => {
            const meta = TYPE_META[n.execution_type]
            const outs = outMap.get(n.id) ?? []
            const nextHint =
              outs.length === 0
                ? '流程终点'
                : outs.length === 1
                  ? `→ ${nodeNames[outs[0].target] ?? outs[0].target}`
                  : `→ ${outs.length} 条分支`
            return (
              <button
                key={n.id}
                className={`step-card ${selectedNodeId === n.id ? 'selected' : ''}`}
                onClick={() => pickNode(n.id)}
              >
                <span className="step-num">{String(idx + 1).padStart(2, '0')}</span>
                <span className="step-body">
                  <span className="step-title-row">
                    <span style={{ color: meta.color }}>{meta.icon}</span>
                    <span className="step-name">{n.name}</span>
                    {n.is_entry && <span className="tree-tag entry">入口</span>}
                  </span>
                  <span className="step-sub">
                    <span>{meta.label}</span>
                    <span>·</span>
                    <span className="truncate">{nextHint}</span>
                  </span>
                </span>
                <span className="step-status">
                  {n.gaps.blocking > 0 ? (
                    <span className="step-badge bad" title={`${n.gaps.blocking} 个阻断项`}>
                      {n.gaps.blocking}
                    </span>
                  ) : n.execution_type === 'api' && n.verification === 'verified' ? (
                    <span className="step-badge ok" title="真实试调通过">
                      ✓
                    </span>
                  ) : n.needs_review ? (
                    <span className="step-badge warn" title="待审核">
                      审
                    </span>
                  ) : null}
                </span>
              </button>
            )
          })}
        </div>
      </section>
    </aside>
  )
}
