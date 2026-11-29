import { useEffect, useRef, useState } from 'react'
import type { CenterTab, SessionSummary, SessionView } from '../types'

interface Props {
  view: SessionView | null
  sessions: SessionSummary[]
  busy: string | null
  runOpen: boolean
  onSwitch: (sid: string) => void
  onSample: (key: string) => void
  onUpload: (json: unknown) => void
  onOpenCenter: (tab?: CenterTab) => void
  onToggleRun: () => void
  onPrimaryAction: () => void
}

export function TopBar({
  view,
  sessions,
  busy,
  runOpen,
  onSwitch,
  onSample,
  onUpload,
  onOpenCenter,
  onToggleRun,
  onPrimaryAction,
}: Props) {
  const fileRef = useRef<HTMLInputElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const [menuOpen, setMenuOpen] = useState(false)

  useEffect(() => {
    if (!menuOpen) return
    const close = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false)
    }
    const esc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMenuOpen(false)
    }
    window.addEventListener('mousedown', close)
    window.addEventListener('keydown', esc)
    return () => {
      window.removeEventListener('mousedown', close)
      window.removeEventListener('keydown', esc)
    }
  }, [menuOpen])

  const pickFile = async (file: File | undefined) => {
    if (!file) return
    try {
      onUpload(JSON.parse(await file.text()))
      setMenuOpen(false)
    } catch {
      alert('不是合法的 JSON 文件')
    }
    if (fileRef.current) fileRef.current.value = ''
  }

  const s = view?.gap_summary
  const compiled = view?.session.compiled
  const stale = Boolean(compiled && view && compiled.session_revision !== view.session.revision)
  const hasPendingHigh = Boolean(view?.prefill.some((p) => p.status === 'pending' && p.confidence === 'high' && !p.conflict))
  const hasApiUnbound = Boolean(view?.gaps.some((g) => g.code === 'api_binding_missing'))
  const unconfiguredSecrets = view?.secrets.filter((x) => !x.configured).length ?? 0

  // 顶栏单一主按钮：随当前阶段自然切换，帮新手永远明确唯一首选动作
  let primaryLabel = '🚀 编译发布'
  let primaryCls = 'btn primary'
  if (busy === 'prefill') {
    primaryLabel = '预填中…'
    primaryCls = 'btn ai'
  } else if (busy === 'compile') {
    primaryLabel = '编译中…'
  } else if (view) {
    if (hasPendingHigh) {
      primaryLabel = '✨ 审阅预填'
      primaryCls = 'btn ai'
    } else if (hasApiUnbound) {
      primaryLabel = '✨ AI 预填'
      primaryCls = 'btn ai'
    } else if ((s?.blocking ?? 0) > 0) {
      primaryLabel = `处理阻断项 (${s?.blocking})`
    } else if (!compiled || stale) {
      primaryLabel = stale ? '🚀 重新编译' : '🚀 编译发布'
      primaryCls = 'btn ok'
    } else {
      primaryLabel = runOpen ? '▶ 试跑中' : '▶ 在线试跑'
      primaryCls = 'btn ok'
    }
  }

  return (
    <header className="topbar">
      <div className="tb-left">
        <div className="brand">
          <span className="brand-logo">◆</span>
          <span className="brand-name">agentgenerator</span>
        </div>

        <div className="menu-anchor" ref={menuRef}>
          <button
            className="btn ghost workflow-btn"
            disabled={!!busy}
            onClick={() => setMenuOpen((o) => !o)}
            title="切换流程、导入 JSON 或载入内置样例"
          >
            <span className="wf-btn-title">{view ? view.session.title : '选择或导入流程'}</span>
            {view && <span className="wf-btn-ver">v{view.session.revision}</span>}
            <span className="caret">▾</span>
          </button>
          <input ref={fileRef} type="file" accept=".json,application/json" hidden onChange={(e) => pickFile(e.target.files?.[0])} />

          {menuOpen && (
            <div className="popover-menu">
              <div className="pm-section">快速开始</div>
              <button className="pm-item" onClick={() => fileRef.current?.click()}>
                <span>⤒ 导入上游流程图 JSON</span>
              </button>
              <button
                className="pm-item"
                onClick={() => {
                  setMenuOpen(false)
                  onSample('cpic')
                }}
              >
                <span>🏥 载入理赔试点样例</span>
              </button>
              <button
                className="pm-item"
                onClick={() => {
                  setMenuOpen(false)
                  onSample('water')
                }}
              >
                <span>🌊 载入值班水情样例</span>
              </button>
              {sessions.length > 0 && (
                <>
                  <div className="pm-divider" />
                  <div className="pm-section">最近工作区（{sessions.length}）</div>
                  <div className="pm-scroll">
                    {sessions.map((x) => (
                      <button
                        key={x.session_id}
                        className={`pm-item ${x.session_id === view?.session.session_id ? 'active' : ''}`}
                        onClick={() => {
                          setMenuOpen(false)
                          if (x.session_id !== view?.session.session_id) onSwitch(x.session_id)
                        }}
                      >
                        <span className="pm-title">{x.title}</span>
                        <span className="muted small">v{x.revision}</span>
                      </button>
                    ))}
                  </div>
                </>
              )}
            </div>
          )}
        </div>

        {compiled && (
          <span
            className={`pill ${stale ? 'warn' : 'ok'}`}
            title={stale ? '图纸已在编译后修改，重新编译后试跑才会生效' : `已发布 ${compiled.bot_name} v${compiled.spec_revision}`}
          >
            {stale ? '待重编译' : `已发布 v${compiled.spec_revision}`}
          </span>
        )}
      </div>

      {view && s && (
        <div className="tb-right">
          <button
            className={`pill clickable ${s.blocking ? 'danger' : s.warning ? 'warn' : 'ok'}`}
            onClick={() => onOpenCenter('gaps')}
            title="打开检查与管理中心（查看全部缺口、统计、待办、凭证与 Spec）"
          >
            <span className="pill-dot" />
            {s.blocking ? `${s.blocking} 阻断` : '无阻断'}
            {s.warning ? ` · ${s.warning} 提醒` : ''}
          </button>

          <button
            className="btn ghost"
            onClick={() => onOpenCenter(unconfiguredSecrets > 0 ? 'secrets' : 'gaps')}
            title="打开检查与管理中心（缺口统计 / AI预填 / 凭证 / 待办 / 字段 / Spec）"
          >
            管理中心
            {unconfiguredSecrets > 0 && <span className="badge amber">{unconfiguredSecrets}</span>}
          </button>

          <button
            className={`btn ghost ${runOpen ? 'active-btn' : ''}`}
            disabled={!view}
            onClick={onToggleRun}
            title="展开或收起底部在线试跑面板"
          >
            ▶ 试跑
          </button>

          <button className={primaryCls} disabled={!view || !!busy} onClick={onPrimaryAction}>
            {primaryLabel}
          </button>
        </div>
      )}
    </header>
  )
}
