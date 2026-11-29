import { useRef, useState } from 'react'
import { useWorkbench } from '../context'
import type { RunResult } from '../types'
import { RunPanel } from './RunPanel'

interface Props {
  open: boolean
  onClose: () => void
  onRuns: (runs: RunResult[]) => void
}

export function BottomRunDock({ open, onClose, onRuns }: Props) {
  const { view } = useWorkbench()
  const [height, setHeight] = useState(320)
  const draggingRef = useRef<{ y: number; h: number } | null>(null)

  const startResize = (e: React.PointerEvent) => {
    e.preventDefault()
    draggingRef.current = { y: e.clientY, h: height }
    const onMove = (ev: PointerEvent) => {
      if (!draggingRef.current) return
      const next = draggingRef.current.h + (draggingRef.current.y - ev.clientY)
      setHeight(Math.max(200, Math.min(Math.round(window.innerHeight * 0.68), next)))
    }
    const onUp = () => {
      draggingRef.current = null
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
  }

  return (
    <section className={`run-dock ${open ? '' : 'hidden'}`} style={{ height }}>
      <div className="run-dock-handle" onPointerDown={startResize} title="上下拖动调节试跑面板高度">
        <span className="handle-bar" />
      </div>
      <div className="run-dock-head">
        <div className="run-dock-title">
          <span>▶ 在线试跑</span>
          {view.session.compiled ? (
            <span className="muted small">
              {view.session.compiled.bot_name} · Spec v{view.session.compiled.spec_revision}（上方画布同步高亮执行轨迹）
            </span>
          ) : (
            <span className="muted small">尚未编译发布</span>
          )}
        </div>
        <button className="icon-btn" onClick={onClose} title="收起试跑面板">
          ✕
        </button>
      </div>
      <div className="run-dock-body">
        <RunPanel onRuns={onRuns} />
      </div>
    </section>
  )
}
