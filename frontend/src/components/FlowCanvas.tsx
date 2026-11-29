import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Background,
  BackgroundVariant,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  applyNodeChanges,
  useReactFlow,
  type Connection,
  type Edge,
  type Node,
  type NodeChange,
  type NodeProps,
} from '@xyflow/react'
import { useWorkbench } from '../context'
import type { CanvasEdge, CanvasNode, ExecType } from '../types'
import { SCALE_X, SCALE_Y, TYPE_META, edgeLabel, layoutNodes, ontologyKeyFor, type Highlight } from '../util'
import { ONTOLOGY_DND_MIME } from './LeftOutline'

type WFData = {
  node: CanvasNode
  highlighted: boolean
  paused: boolean
  errored: boolean
  dimmed: boolean
}
type WFNode = Node<WFData, 'workflow'>

const VERIFY_MARK: Record<string, { text: string; cls: string; title: string }> = {
  verified: { text: '✓', cls: 'ok', title: '真实试调通过' },
  mock_verified: { text: '~', cls: 'mock', title: '仅模拟验证（发布前需真实试调）' },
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
      <Handle type="target" position={Position.Left} className="wf-handle" title="拖线连接到此节点" />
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
      <div className="wf-sub">
        {node.class_label || node.business_type || node.step_key || node.id}
      </div>
      {(node.gaps.blocking > 0 || node.gaps.warning > 0) && (
        <div className="wf-gaps">
          {node.gaps.blocking > 0 && <span className="gap-dot blocking" title={`${node.gaps.blocking} 个阻断项`}>{node.gaps.blocking}</span>}
          {node.gaps.warning > 0 && <span className="gap-dot warning" title={`${node.gaps.warning} 个提醒`}>{node.gaps.warning}</span>}
        </div>
      )}
      {paused && <div className="wf-paused">⏸ 等待人工确认</div>}
      <Handle type="source" position={Position.Right} className="wf-handle" title="从此处拖出新连线" />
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
  highlight: Highlight
  focusId: string | null
  onClearRuns: () => void
  hasRuns: boolean
}

export function FlowCanvas({ highlight, focusId, onClearRuns, hasRuns }: Props) {
  const { view, selection, busy, select, patch, saveLayout, ontologyFilter, requestDeleteNode, toast } = useWorkbench()
  const { fitView, setCenter, getZoom, screenToFlowPosition } = useReactFlow()
  const wrapRef = useRef<HTMLDivElement>(null)
  const addMenuRef = useRef<HTMLDivElement>(null)
  const [addOpen, setAddOpen] = useState(false)
  const [dragOver, setDragOver] = useState(false)
  // 使用 ReactFlow v12 规范的节点状态 + applyNodeChanges：保留 measured / dragging，绝不让节点在拖拽时消失
  const [rfNodes, setRfNodes] = useState<WFNode[]>([])
  const inFlightOptIdsRef = useRef<Set<string>>(new Set())
  const pendingLayoutRef = useRef<Record<string, { x: number; y: number }>>({})
  const saveTimerRef = useRef<number | null>(null)
  const rfNodesRef = useRef<WFNode[]>([])
  rfNodesRef.current = rfNodes
  const lastFocusRef = useRef<string | null>(null)
  const resetSeqRef = useRef(0)

  const basePositions = useMemo(
    () => layoutNodes(view.canvas.nodes, view.canvas.edges, view.canvas.entry),
    [view.canvas.nodes, view.canvas.edges, view.canvas.entry],
  )
  const tracing = highlight.nodes.size > 0

  // 将后端 view.canvas.nodes 增量同步到 rfNodes，完整保留 ReactFlow 内部 measured、拖拽中坐标与尚未落盘的乐观节点
  useEffect(() => {
    setRfNodes((prev) => {
      const prevMap = new Map(prev.map((p) => [p.id, p]))
      const synced: WFNode[] = view.canvas.nodes.map((n) => {
        const old = prevMap.get(n.id)
        const ontDim = Boolean(ontologyFilter && ontologyKeyFor(n) !== ontologyFilter)
        const traceDim = tracing && !highlight.nodes.has(n.id)
        const data: WFData = {
          node: n,
          highlighted: highlight.nodes.has(n.id) || Boolean(ontologyFilter && ontologyKeyFor(n) === ontologyFilter),
          paused: highlight.paused === n.id,
          errored: highlight.errored === n.id,
          dimmed: traceDim || ontDim,
        }
        const selected = selection?.kind === 'node' && selection.id === n.id
        const pending = pendingLayoutRef.current[n.id]
        const position = old?.dragging
          ? old.position
          : pending
            ? { x: pending.x * SCALE_X, y: pending.y * SCALE_Y }
            : basePositions[n.id] ?? old?.position ?? { x: 0, y: 0 }
        if (old) {
          return { ...old, position, selected, data }
        }
        return { id: n.id, type: 'workflow' as const, position, selected, data }
      })
      for (const p of prev) {
        if (inFlightOptIdsRef.current.has(p.id)) synced.push(p)
      }
      return synced
    })
  }, [view.canvas.nodes, basePositions, selection, highlight, tracing, ontologyFilter])

  // 切换会话时重置挂起的布局保存定时器与乐观节点
  useEffect(() => {
    inFlightOptIdsRef.current.clear()
    pendingLayoutRef.current = {}
    if (saveTimerRef.current) {
      window.clearTimeout(saveTimerRef.current)
      saveTimerRef.current = null
    }
  }, [view.session.session_id])

  // 关闭“新增节点”下拉菜单
  useEffect(() => {
    if (!addOpen) return
    const close = (e: MouseEvent) => {
      if (addMenuRef.current && !addMenuRef.current.contains(e.target as globalThis.Node)) setAddOpen(false)
    }
    window.addEventListener('mousedown', close)
    return () => window.removeEventListener('mousedown', close)
  }, [addOpen])

  // 键盘 Delete/Backspace 删除选中的节点或连线（输入框聚焦时不触发）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Delete' && e.key !== 'Backspace') return
      const tag = (e.target as HTMLElement | null)?.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (e.target as HTMLElement | null)?.isContentEditable) return
      if (!selection || busy) return
      e.preventDefault()
      if (selection.kind === 'node') {
        requestDeleteNode(selection.id)
      } else {
        patch([{ op: 'delete_edge', edge_id: selection.id }], '已删除连线').then((ok) => {
          if (ok) select(null)
        })
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [selection, busy, requestDeleteNode, patch, select])

  const edges: Edge[] = useMemo(() => {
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
          strokeWidth: traced || selected ? 2.6 : 1.6,
          strokeDasharray: e.kind === 'outcome' && e.outcome !== 'success' ? '6 4' : undefined,
          opacity: tracing && !traced ? 0.35 : 1,
        },
        labelStyle: { fill: e.gaps.blocking ? '#b91c1c' : '#334155', fontSize: 12, fontWeight: e.gaps.blocking ? 600 : 500 },
        labelBgStyle: { fill: e.gaps.blocking ? '#fef2f2' : '#ffffff', fillOpacity: 0.95 },
        labelBgPadding: [6, 3] as [number, number],
        labelBgBorderRadius: 6,
        markerEnd: { type: MarkerType.ArrowClosed, color, width: 16, height: 16 },
      }
    })
  }, [view.canvas.edges, highlight, selection, tracing])

  // 切换会话时自动居中
  useEffect(() => {
    const t = window.setTimeout(() => fitView({ padding: 0.12, duration: 280 }), 80)
    return () => window.clearTimeout(t)
  }, [view.session.session_id, fitView])

  // 仅在显式触发 focusId 变化时居中定位一次（绝不在拖拽节点更新坐标时重新拉扯镜头）
  useEffect(() => {
    if (!focusId || focusId === lastFocusRef.current) return
    lastFocusRef.current = focusId
    const id = focusId.split('#')[0]
    const n = rfNodesRef.current.find((x) => x.id === id)
    if (n) setCenter(n.position.x + 88, n.position.y + 45, { zoom: Math.max(getZoom(), 0.95), duration: 320 })
  }, [focusId, setCenter, getZoom])

  // 交给 ReactFlow 原生 applyNodeChanges 处理位置与尺寸测量，60fps 丝滑且永不丢节点
  const onNodesChange = useCallback((changes: NodeChange<WFNode>[]) => {
    setRfNodes((nds) => applyNodeChanges(changes, nds))
  }, [])

  const onNodeDragStop = useCallback(
    (_: unknown, node: WFNode) => {
      if (node.id.startsWith('__opt_')) return
      const seqAtStop = resetSeqRef.current
      pendingLayoutRef.current[node.id] = {
        x: Math.round((node.position.x / SCALE_X) * 100) / 100,
        y: Math.round((node.position.y / SCALE_Y) * 100) / 100,
      }
      if (saveTimerRef.current) window.clearTimeout(saveTimerRef.current)
      saveTimerRef.current = window.setTimeout(() => {
        if (resetSeqRef.current !== seqAtStop) return
        const batch = { ...pendingLayoutRef.current }
        pendingLayoutRef.current = {}
        saveTimerRef.current = null
        if (Object.keys(batch).length) saveLayout(batch, false)
      }, 80)
    },
    [saveLayout],
  )

  const onConnect = useCallback(
    (conn: Connection) => {
      if (!conn.source || !conn.target || busy) return
      if (conn.source === conn.target) {
        toast('不允许节点连接到自身', 'warn')
        return
      }
      patch([{ op: 'add_edge', source: conn.source, target: conn.target }], '已新增连线')
    },
    [busy, patch, toast],
  )

  const onReconnect = useCallback(
    (oldEdge: Edge, newConn: Connection) => {
      if (!newConn.source || !newConn.target || busy) return
      if (newConn.source === newConn.target) {
        toast('不允许节点连接到自身', 'warn')
        return
      }
      patch(
        [{ op: 'update_edge', edge_id: oldEdge.id, source: newConn.source, target: newConn.target }],
        '已调整连线端点',
      )
    },
    [busy, patch, toast],
  )

  const addNodeAt = async (
    et: ExecType,
    pos: { x: number; y: number },
    extra?: { name?: string; class_id?: string | null; class_label?: string | null; color?: string | null },
  ) => {
    if (busy) return
    const label = TYPE_META[et].label
    const name = extra?.name || `新${label}节点`
    const tempId = `__opt_${Date.now()}`
    const tempCanvasNode: CanvasNode = {
      id: tempId,
      name,
      execution_type: et,
      x: pos.x / SCALE_X,
      y: pos.y / SCALE_Y,
      color: extra?.color ?? null,
      step_key: null,
      business_type: extra?.class_label ?? null,
      class_id: extra?.class_id ?? null,
      class_label: extra?.class_label ?? null,
      kind: null,
      role: null,
      needs_review: true,
      is_entry: false,
      gaps: { blocking: 0, warning: 0 },
      verification: null,
      reads: [],
      writes: [],
    }
    // 0ms 乐观渲染：直接写入 rfNodes 让 ReactFlow 首帧即可完成 measured，松手瞬间节点立刻出现在落点
    inFlightOptIdsRef.current.add(tempId)
    setRfNodes((prev) => [
      ...prev,
      {
        id: tempId,
        type: 'workflow',
        position: pos,
        selected: false,
        data: { node: tempCanvasNode, highlighted: true, paused: false, errored: false, dimmed: false },
      },
    ])
    await patch(
      [
        {
          op: 'add_node',
          name,
          execution_type: et,
          x: Math.round((pos.x / SCALE_X) * 100) / 100,
          y: Math.round((pos.y / SCALE_Y) * 100) / 100,
          ...(extra?.class_id ? { class_id: extra.class_id } : {}),
          ...(extra?.class_label ? { class_label: extra.class_label } : {}),
          ...(extra?.color ? { color: extra.color } : {}),
        },
      ],
      `已新增「${name}」`,
    )
    inFlightOptIdsRef.current.delete(tempId)
    setRfNodes((prev) => prev.filter((x) => x.id !== tempId))
  }

  const addNodeInCenter = (et: ExecType) => {
    setAddOpen(false)
    const rect = wrapRef.current?.getBoundingClientRect()
    const center = rect
      ? screenToFlowPosition({ x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 })
      : { x: 0, y: 0 }
    addNodeAt(et, { x: center.x - 88, y: center.y - 40 })
  }

  const onDragOver = (e: React.DragEvent) => {
    if (e.dataTransfer.types.includes(ONTOLOGY_DND_MIME)) {
      e.preventDefault()
      e.dataTransfer.dropEffect = 'copy'
      if (!dragOver) setDragOver(true)
    }
  }

  const onDragLeave = (e: React.DragEvent) => {
    if (e.currentTarget === e.target || !e.currentTarget.contains(e.relatedTarget as globalThis.Node | null)) {
      setDragOver(false)
    }
  }

  const onDrop = (e: React.DragEvent) => {
    setDragOver(false)
    const raw = e.dataTransfer.getData(ONTOLOGY_DND_MIME)
    if (!raw) return
    e.preventDefault()
    try {
      const payload = JSON.parse(raw) as {
        class_id?: string | null
        class_label?: string | null
        color?: string | null
        execution_type?: ExecType
      }
      const pos = screenToFlowPosition({ x: e.clientX, y: e.clientY })
      const et: ExecType = payload.execution_type ?? 'rule'
      const baseName = payload.class_label && payload.class_label !== '自定义 / 未绑定' ? `新${payload.class_label}` : `新${TYPE_META[et].label}节点`
      addNodeAt(et, { x: pos.x - 88, y: pos.y - 36 }, {
        name: baseName,
        class_id: payload.class_id,
        class_label: payload.class_label === '自定义 / 未绑定' ? null : payload.class_label,
        color: payload.color,
      })
    } catch {
      /* ignore malformed drag payload */
    }
  }

  const resetLayout = async () => {
    resetSeqRef.current += 1
    pendingLayoutRef.current = {}
    if (saveTimerRef.current) {
      window.clearTimeout(saveTimerRef.current)
      saveTimerRef.current = null
    }
    await saveLayout(undefined, true)
    window.setTimeout(() => fitView({ padding: 0.12, duration: 280 }), 60)
  }

  return (
    <div className={`canvas-wrap ${dragOver ? 'drop-active' : ''}`} ref={wrapRef} onDragOver={onDragOver} onDragLeave={onDragLeave} onDrop={onDrop}>
      <div className="canvas-toolbar">
        <div className="menu-anchor" ref={addMenuRef}>
          <button className="btn small ghost" disabled={!!busy} onClick={() => setAddOpen((o) => !o)}>
            ＋ 新增节点 ▾
          </button>
          {addOpen && (
            <div className="popover-menu compact">
              {(Object.keys(TYPE_META) as ExecType[]).map((t) => (
                <button key={t} className="pm-item" onClick={() => addNodeInCenter(t)}>
                  <span style={{ color: TYPE_META[t].color }}>{TYPE_META[t].icon}</span>
                  <span>新增{TYPE_META[t].label}节点</span>
                </button>
              ))}
            </div>
          )}
        </div>

        {view.session.has_custom_layout && (
          <button className="btn small ghost" disabled={!!busy} onClick={resetLayout} title="清除拖拽位置，恢复上游导入坐标">
            ↺ 还原上游排版
          </button>
        )}

        <button className="btn small ghost" onClick={() => fitView({ padding: 0.12, duration: 260 })} title="缩放适配全部节点">
          ⊡ 居中适应
        </button>

        <span className="canvas-hint muted small">拖拽节点调整排版 · 拖连接桩拉出新连线 · 拖左侧本体卡片可直接建节点</span>
      </div>

      <ReactFlow
        nodes={rfNodes}
        edges={edges}
        nodeTypes={nodeTypes}
        nodesDraggable
        nodesConnectable
        edgesReconnectable
        edgesFocusable
        elementsSelectable
        deleteKeyCode={null}
        fitView
        fitViewOptions={{ padding: 0.12 }}
        minZoom={0.2}
        maxZoom={2}
        proOptions={{ hideAttribution: true }}
        onNodesChange={onNodesChange}
        onNodeDragStop={onNodeDragStop}
        onConnect={onConnect}
        onReconnect={onReconnect}
        onNodeClick={(_, n) => {
          if (!n.id.startsWith('__opt_')) select({ kind: 'node', id: n.id })
        }}
        onEdgeClick={(_, e) => select({ kind: 'edge', id: e.id })}
        onPaneClick={() => select(null)}
      >
        <Background variant={BackgroundVariant.Dots} gap={18} size={1.2} color="#cbd5e1" />
        <Controls showInteractive={false} />
      </ReactFlow>

      <div className="legend">
        {Object.values(TYPE_META).map((m) => (
          <span key={m.label}>
            <i style={{ background: m.color }} />
            {m.label}
          </span>
        ))}
        <span><i className="line solid" />决策 / 成功</span>
        <span><i className="line dashed" />查无 / 报错</span>
        {hasRuns && (
          <span className="link" onClick={onClearRuns}>清除轨迹高亮</span>
        )}
      </div>
    </div>
  )
}
