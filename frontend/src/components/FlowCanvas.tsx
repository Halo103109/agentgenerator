import { memo, useEffect, useMemo } from 'react'
import {
  Background,
  BackgroundVariant,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  useReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from '@xyflow/react'
import type { CanvasEdge, CanvasNode, Selection, SessionView } from '../types'
import { TYPE_META, edgeLabel, layoutNodes, type Highlight } from '../util'

type WFData = { node: CanvasNode; highlighted: boolean; paused: boolean; errored: boolean; dimmed: boolean }
type WFNode = Node<WFData, 'workflow'>

const VERIFY_MARK: Record<string, { text: string; cls: string; title: string }> = {
  verified: { text: '✓', cls: 'ok', title: '真实试调通过' },
  mock_verified: { text: '✓', cls: 'mock', title: '仅模拟验证' },
  failed: { text: '!', cls: 'bad', title: '试调未通过' },
  invalidated: { text: '↻', cls: 'stale', title: '契约 / 映射已变更，需重新试调' },
  none: { text: '?', cls: 'todo', title: '尚未试调' },
}

const WorkflowNode = memo(function WorkflowNode({ data, selected }: NodeProps<WFNode>) {
  const { node, highlighted, paused, errored, dimmed } = data
  const meta = TYPE_META[node.execution_type]
  const mark = node.execution_type === 'api' && node.verification ? VERIFY_MARK[node.verification] : null
  const cls = ['wf-node', selected && 'selected', highlighted && 'traced', paused && 'paused', errored && 'errored', dimmed && 'dimmed']
    .filter(Boolean)
    .join(' ')
  return (
    <div className={cls} style={{ ['--accent' as string]: node.color || meta.color }}>
      <Handle type="target" position={Position.Left} className="wf-handle" />
      <div className="wf-node-top">
        <span className="wf-type" style={{ color: meta.color, background: meta.soft }} title={meta.hint}>
          {meta.icon} {meta.label}
        </span>
        {node.is_entry && <span className="wf-tag entry">入口</span>}
        {node.needs_review && <span className="wf-tag review">待审</span>}
        <span className="wf-spacer" />
        {mark && (
          <span className={`wf-verify ${mark.cls}`} title={mark.title}>
            {mark.text}
          </span>
        )}
      </div>
      <div className="wf-name" title={node.name}>
        {node.name}
      </div>
      <div className="wf-sub">{node.step_key || node.id}{node.class_label ? ` · ${node.class_label}` : ''}</div>
      {(node.gaps.blocking > 0 || node.gaps.warning > 0) && (
        <div className="wf-gaps">
          {node.gaps.blocking > 0 && <span className="gap-dot blocking" title="阻断缺口">{node.gaps.blocking}</span>}
          {node.gaps.warning > 0 && <span className="gap-dot warning" title="提醒">{node.gaps.warning}</span>}
        </div>
      )}
      {paused && <div className="wf-paused">⏸ 等待人工确认</div>}
      <Handle type="source" position={Position.Right} className="wf-handle" />
    </div>
  )
})

const nodeTypes = { workflow: WorkflowNode }

function edgeColor(e: CanvasEdge): string {
  if (e.gaps.blocking) return '#dc2626'
  if (e.kind === 'outcome') return e.outcome === 'success' ? '#059669' : e.outcome ? '#f97316' : '#dc2626'
  if (e.kind === 'decision') return e.is_default ? '#94a3b8' : '#6366f1'
  return '#94a3b8'
}

interface Props {
  view: SessionView
  selection: Selection
  highlight: Highlight
  focusId: string | null
  onSelect: (s: Selection) => void
}

export function FlowCanvas({ view, selection, highlight, focusId, onSelect }: Props) {
  const { fitView, setCenter, getZoom } = useReactFlow()
  const positions = useMemo(
    () => layoutNodes(view.canvas.nodes, view.canvas.edges, view.canvas.entry),
    [view.canvas.nodes, view.canvas.edges, view.canvas.entry],
  )
  const tracing = highlight.nodes.size > 0

  const nodes: WFNode[] = useMemo(
    () =>
      view.canvas.nodes.map((n) => ({
        id: n.id,
        type: 'workflow' as const,
        position: positions[n.id] ?? { x: 0, y: 0 },
        selected: selection?.kind === 'node' && selection.id === n.id,
        data: {
          node: n,
          highlighted: highlight.nodes.has(n.id),
          paused: highlight.paused === n.id,
          errored: highlight.errored === n.id,
          dimmed: tracing && !highlight.nodes.has(n.id),
        },
      })),
    [view.canvas.nodes, positions, selection, highlight, tracing],
  )

  const edges: Edge[] = useMemo(() => {
    // 同一对节点之间的多条边（如接口的“查无 / 报错”都指向答复节点）错开走线，避免叠成一条线
    const seen: Record<string, number> = {}
    return view.canvas.edges.map((e) => {
        const pair = `${e.source}>${e.target}`
        const lane = (seen[pair] = (seen[pair] ?? -1) + 1)
        const traced = highlight.edges.has(e.id)
        const color = traced ? '#2563eb' : edgeColor(e)
        const selected = selection?.kind === 'edge' && selection.id === e.id
        return {
          id: e.id,
          source: e.source,
          target: e.target,
          type: 'smoothstep',
          pathOptions: { offset: 18 + lane * 16, borderRadius: 10 },
          label: edgeLabel(e),
          selected,
          animated: traced,
          style: {
            stroke: color,
            strokeWidth: traced || selected ? 2.6 : 1.5,
            strokeDasharray: e.kind === 'outcome' && e.outcome !== 'success' ? '6 4' : undefined,
            opacity: tracing && !traced ? 0.35 : 1,
          },
          labelStyle: { fill: e.gaps.blocking ? '#b91c1c' : '#334155', fontSize: 13, fontWeight: e.gaps.blocking ? 600 : 500 },
          labelBgStyle: { fill: e.gaps.blocking ? '#fef2f2' : '#ffffff', fillOpacity: 0.95 },
          labelBgPadding: [6, 3] as [number, number],
          labelBgBorderRadius: 6,
          markerEnd: { type: MarkerType.ArrowClosed, color, width: 16, height: 16 },
        }
      })
  }, [view.canvas.edges, highlight, selection, tracing])

  // 切换会话时自动居中（支持上游负坐标）
  useEffect(() => {
    const t = setTimeout(() => fitView({ padding: 0.06, duration: 300 }), 60)
    return () => clearTimeout(t)
  }, [view.session.session_id, fitView])

  // 从缺口清单点击时聚焦节点
  useEffect(() => {
    if (!focusId) return
    const p = positions[focusId.split('#')[0]]
    if (p) setCenter(p.x + 88, p.y + 45, { zoom: Math.max(getZoom(), 1), duration: 400 })
  }, [focusId, positions, setCenter, getZoom])

  return (
    <ReactFlow
      nodes={nodes}
      edges={edges}
      nodeTypes={nodeTypes}
      nodesDraggable={false}
      nodesConnectable={false}
      edgesFocusable={false}
      elementsSelectable
      fitView
      fitViewOptions={{ padding: 0.06 }}
      minZoom={0.2}
      maxZoom={2}
      proOptions={{ hideAttribution: true }}
      onNodeClick={(_, n) => onSelect({ kind: 'node', id: n.id })}
      onEdgeClick={(_, e) => onSelect({ kind: 'edge', id: e.id })}
      onPaneClick={() => onSelect(null)}
    >
      <Background variant={BackgroundVariant.Dots} gap={18} size={1.2} color="#cbd5e1" />
      <Controls showInteractive={false} />
    </ReactFlow>
  )
}
