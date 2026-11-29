import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import { useWorkbench } from '../context'
import { ChatPanel } from './ChatPanel'

const POS_KEY = 'agentgenerator.assistant_pos_v2'
const PREF_KEY = 'agentgenerator.assistant_prefs'
const BUBBLE_SIZE = 54
const LONG_PRESS_MS = 180
const DRAG_MOVE_PX = 6

interface Pos {
  right: number
  bottom: number
}

interface Prefs {
  locked: boolean
  size: 'compact' | 'tall' // compact ≈ 1/3 屏高，tall ≈ 1/2 屏高
}

function defaultPos(): Pos {
  // 默认停靠在中间画布右下角（避开右侧审稿栏的保存按钮）
  return { right: window.innerWidth > 1100 ? 376 : 24, bottom: 24 }
}

const DEFAULT_PREFS: Prefs = { locked: false, size: 'compact' }

function clampBubble(right: number, bottom: number): Pos {
  const maxRight = Math.max(16, window.innerWidth - BUBBLE_SIZE - 16)
  const maxBottom = Math.max(16, window.innerHeight - BUBBLE_SIZE - 68)
  return {
    right: Math.round(Math.max(12, Math.min(maxRight, right))),
    bottom: Math.round(Math.max(12, Math.min(maxBottom, bottom))),
  }
}

function loadPos(): Pos {
  try {
    const raw = localStorage.getItem(POS_KEY)
    if (raw) {
      const p = JSON.parse(raw) as Partial<Pos>
      if (typeof p.right === 'number' && typeof p.bottom === 'number') return clampBubble(p.right, p.bottom)
    }
  } catch {
    /* ignore */
  }
  return clampBubble(defaultPos().right, defaultPos().bottom)
}

function loadPrefs(): Prefs {
  try {
    const raw = localStorage.getItem(PREF_KEY)
    if (raw) {
      const p = JSON.parse(raw) as Partial<Prefs>
      return { locked: Boolean(p.locked), size: p.size === 'tall' ? 'tall' : 'compact' }
    }
  } catch {
    /* ignore */
  }
  return DEFAULT_PREFS
}

export function FloatingAssistant() {
  const { view, selection, busy, act } = useWorkbench()
  const [open, setOpen] = useState(false)
  const [pos, setPos] = useState<Pos>(loadPos)
  const [prefs, setPrefs] = useState<Prefs>(loadPrefs)
  const [armed, setArmed] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [ctxMenu, setCtxMenu] = useState<{ x: number; y: number } | null>(null)
  const [vp, setVp] = useState({ w: window.innerWidth, h: window.innerHeight })

  const dragRef = useRef<{
    pointerId: number
    startX: number
    startY: number
    startRight: number
    startBottom: number
    lastPos: Pos
    armed: boolean
    moved: boolean
    timer: number | null
  } | null>(null)
  const menuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const onResize = () => {
      setVp({ w: window.innerWidth, h: window.innerHeight })
      setPos((p) => clampBubble(p.right, p.bottom))
    }
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setCtxMenu(null)
        setOpen(false)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  useEffect(() => {
    if (!ctxMenu) return
    const close = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as globalThis.Node)) setCtxMenu(null)
    }
    window.addEventListener('mousedown', close)
    return () => window.removeEventListener('mousedown', close)
  }, [ctxMenu])

  const updatePrefs = (patch: Partial<Prefs>) => {
    setPrefs((prev) => {
      const next = { ...prev, ...patch }
      localStorage.setItem(PREF_KEY, JSON.stringify(next))
      return next
    })
  }

  const resetPos = () => {
    const d = defaultPos()
    const next = clampBubble(d.right, d.bottom)
    setPos(next)
    localStorage.setItem(POS_KEY, JSON.stringify(next))
    setCtxMenu(null)
  }

  const onPointerDown = (e: React.PointerEvent<HTMLButtonElement>) => {
    if (e.button !== 0) return
    e.preventDefault()
    setCtxMenu(null)
    e.currentTarget.setPointerCapture(e.pointerId)
    const timer = prefs.locked
      ? null
      : window.setTimeout(() => {
          if (dragRef.current) {
            dragRef.current.armed = true
            setArmed(true)
          }
        }, LONG_PRESS_MS)
    dragRef.current = {
      pointerId: e.pointerId,
      startX: e.clientX,
      startY: e.clientY,
      startRight: pos.right,
      startBottom: pos.bottom,
      lastPos: pos,
      armed: false,
      moved: false,
      timer,
    }
  }

  const onPointerMove = (e: React.PointerEvent<HTMLButtonElement>) => {
    const st = dragRef.current
    if (!st || st.pointerId !== e.pointerId || prefs.locked) return
    const dx = e.clientX - st.startX
    const dy = e.clientY - st.startY
    const dist = Math.hypot(dx, dy)
    // 长按就绪后移动，或按住左键直接拖动超过 6px，均丝滑进入拖拽态
    if (!st.moved && !st.armed && dist < DRAG_MOVE_PX) return
    if (dist < 2) return
    if (st.timer) {
      window.clearTimeout(st.timer)
      st.timer = null
    }
    st.armed = true
    st.moved = true
    setArmed(true)
    setDragging(true)
    const next = clampBubble(st.startRight - dx, st.startBottom - dy)
    st.lastPos = next
    setPos(next)
  }

  const finishPointer = (e: React.PointerEvent<HTMLButtonElement>) => {
    const st = dragRef.current
    if (!st || st.pointerId !== e.pointerId) return
    if (st.timer) window.clearTimeout(st.timer)
    if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId)
    const wasMoved = st.moved
    const finalPos = st.lastPos
    dragRef.current = null
    setArmed(false)
    setDragging(false)
    if (wasMoved) {
      localStorage.setItem(POS_KEY, JSON.stringify(finalPos))
    } else {
      setOpen((o) => !o)
    }
  }

  const onContextMenu = (e: React.MouseEvent) => {
    e.preventDefault()
    e.stopPropagation()
    const menuW = 204
    const menuH = 180
    const x = Math.max(12, Math.min(vp.w - menuW - 12, e.clientX - menuW + 12))
    const y = Math.max(12, Math.min(vp.h - menuH - 12, e.clientY - menuH))
    setCtxMenu({ x, y })
  }

  // 以气泡当前位置为右下角，向左上方展开（约 1/3 屏高，宽度比例协调，靠边时自动钳位防溢出）
  const dialogH = Math.round(
    prefs.size === 'compact'
      ? Math.max(270, Math.min(420, vp.h * 0.35))
      : Math.max(360, Math.min(560, vp.h * 0.5)),
  )
  const dialogW = Math.round(Math.min(400, Math.max(320, vp.w - 32)))
  const bubbleRightEdge = vp.w - pos.right
  const bubbleBottomEdge = vp.h - pos.bottom
  const rawLeft = bubbleRightEdge - dialogW
  const rawTop = bubbleBottomEdge - BUBBLE_SIZE - 10 - dialogH
  const dialogLeft = Math.max(12, Math.min(vp.w - dialogW - 12, rawLeft))
  const dialogTop = Math.max(58, Math.min(vp.h - dialogH - 12, rawTop))

  const quickAskNext = async () => {
    setCtxMenu(null)
    setOpen(true)
    if (busy) return
    await act('chat', () =>
      api.chat(view.session.session_id, {
        message: '现在还缺什么？',
        base_revision: view.session.revision,
        node_id: selection?.kind === 'node' ? selection.id : null,
      }),
    )
  }

  return (
    <>
      {open && (
        <div
          className="assistant-dialog"
          style={{ left: dialogLeft, top: dialogTop, width: dialogW, height: dialogH }}
        >
          <div className="assistant-head">
            <div className="assistant-title">
              <span className="assistant-dot">✦</span>
              <b>AI 建造助手</b>
              <span className="muted tiny">一句话改图纸 · 问缺口</span>
            </div>
            <div className="assistant-head-actions">
              <button
                className="icon-btn"
                title={prefs.size === 'compact' ? '切换为 1/2 舒适高度' : '切换为 1/3 紧凑高度'}
                onClick={() => updatePrefs({ size: prefs.size === 'compact' ? 'tall' : 'compact' })}
              >
                {prefs.size === 'compact' ? '⤢' : '⤡'}
              </button>
              <button className="icon-btn" onClick={() => setOpen(false)} title="折叠为气泡 (Esc)">
                ✕
              </button>
            </div>
          </div>
          <div className="assistant-body">
            <ChatPanel />
          </div>
        </div>
      )}

      <button
        type="button"
        className={`assistant-bubble ${open ? 'open' : ''} ${armed ? 'armed' : ''} ${dragging ? 'dragging' : ''}`}
        style={{ right: pos.right, bottom: pos.bottom }}
        title={
          prefs.locked
            ? 'AI 建造助手（单击展开/收起 · 位置已锁定 · 右键设置）'
            : 'AI 建造助手（单击展开/收起 · 按住左键拖拽 · 右键设置）'
        }
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={finishPointer}
        onPointerCancel={finishPointer}
        onContextMenu={onContextMenu}
      >
        <span className="bubble-glyph">{open ? '✕' : '✦'}</span>
        {!open && <span className="bubble-label">助手</span>}
        {prefs.locked && <span className="bubble-lock" title="已锁定位置">🔒</span>}
      </button>

      {ctxMenu && (
        <div className="popover-menu assistant-ctx" ref={menuRef} style={{ left: ctxMenu.x, top: ctxMenu.y }}>
          <div className="pm-section">AI 小助手设置</div>
          <button
            className="pm-item"
            onClick={() => {
              updatePrefs({ locked: !prefs.locked })
              setCtxMenu(null)
            }}
          >
            <span>{prefs.locked ? '🔓 解锁拖拽移动' : '🔒 锁定气泡位置'}</span>
          </button>
          <button
            className="pm-item"
            onClick={() => {
              updatePrefs({ size: prefs.size === 'compact' ? 'tall' : 'compact' })
              setCtxMenu(null)
            }}
          >
            <span>{prefs.size === 'compact' ? '↕ 展开高度：切到 1/2 舒适' : '↕ 展开高度：切到 1/3 紧凑'}</span>
          </button>
          <button className="pm-item" onClick={resetPos}>
            <span>↺ 恢复画布右下角</span>
          </button>
          <div className="pm-divider" />
          <button className="pm-item" onClick={quickAskNext}>
            <span>💬 快捷提问：现在还缺什么？</span>
          </button>
        </div>
      )}
    </>
  )
}
