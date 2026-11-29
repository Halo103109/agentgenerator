import { useEffect, useRef, useState } from 'react'
import type { SessionSummary, SessionView } from '../types'
import { pct } from '../util'

interface Props {
  view: SessionView | null
  sessions: SessionSummary[]
  busy: string | null
  onSwitch: (sid: string) => void
  onSample: (key: string) => void
  onUpload: (json: unknown) => void
  onPrefill: (url: string) => void
  onCompile: () => void
  onOpenSpec: () => void
  onShowGaps: () => void
}

export function TopBar({ view, sessions, busy, onSwitch, onSample, onUpload, onPrefill, onCompile, onOpenSpec, onShowGaps }: Props) {
  const fileRef = useRef<HTMLInputElement>(null)
  const [url, setUrl] = useState('')
  useEffect(() => {
    setUrl(view?.session.openapi_url ?? 'http://127.0.0.1:8900/openapi.json')
  }, [view?.session.session_id, view?.session.openapi_url])

  const pickFile = async (file: File | undefined) => {
    if (!file) return
    try {
      onUpload(JSON.parse(await file.text()))
    } catch {
      alert('不是合法的 JSON 文件')
    }
    if (fileRef.current) fileRef.current.value = ''
  }

  const s = view?.gap_summary
  const corr = view?.correction
  const compiled = view?.session.compiled
  const stale = compiled && view && compiled.session_revision !== view.session.revision
  return (
    <header className="topbar">
      <div className="brand">
        <span className="brand-logo">◆</span>
        <div className="brand-text">
          <div className="brand-name">agentgenerator</div>
          <div className="brand-sub">装配工作台 · 看图审稿</div>
        </div>
      </div>

      <div className="tb-group">
        <select
          className="tb-select"
          value={view?.session.session_id ?? ''}
          disabled={!!busy}
          onChange={(e) => e.target.value && onSwitch(e.target.value)}
          title="切换会话"
        >
          {!view && <option value="">选择会话…</option>}
          {sessions.map((x) => (
            <option key={x.session_id} value={x.session_id}>
              {x.title} · v{x.revision}
            </option>
          ))}
        </select>
        <button className="btn ghost" disabled={!!busy} onClick={() => fileRef.current?.click()} title="导入上游原生流程图 JSON">
          ⤒ 导入
        </button>
        <input ref={fileRef} type="file" accept=".json,application/json" hidden onChange={(e) => pickFile(e.target.files?.[0])} />
        <button className="btn sample" onClick={() => onSample('cpic')} disabled={!!busy}>
          🏥 理赔试点
        </button>
        <button className="btn sample" onClick={() => onSample('water')} disabled={!!busy}>
          🌊 水情样例
        </button>
      </div>

      <div className="tb-group grow">
        <input
          className="tb-input"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="OpenAPI 文档地址，如 http://127.0.0.1:8900/openapi.json"
          disabled={!view}
        />
        <button className="btn ai" disabled={!view || !!busy} onClick={() => onPrefill(url)}>
          {busy === 'prefill' ? '预填中…' : '✨ AI 预填'}
        </button>
      </div>

      {view && s && corr && (
        <div className="tb-group pills">
          <button className={`pill ${s.blocking ? 'danger' : s.warning ? 'warn' : 'ok'}`} onClick={onShowGaps} title="查看缺口清单">
            <span className="pill-dot" />
            {s.blocking ? `${s.blocking} 阻断` : '无阻断'}
            {s.warning ? ` · ${s.warning} 提醒` : ''}
          </button>
          <span className={`pill ${corr.degraded ? 'danger' : 'muted'}`} title={corr.message}>
            纠错 {pct(corr.rate)}
          </span>
          <span className="pill muted tb-hide-sm" title="会话图纸版本号（乐观锁）">v{view.session.revision}</span>
          {compiled && (
            <span className={`pill ${stale ? 'warn' : 'ok'}`} title={stale ? '图纸已在编译后修改，重新编译后试跑才会生效' : '已发布'}>
              {stale ? '待重编译' : `已发布 v${compiled.spec_revision}`}
            </span>
          )}
        </div>
      )}

      <div className="tb-group">
        <button className="btn ghost" disabled={!view} onClick={onOpenSpec}>
          ⟨/⟩ Spec·Diff
        </button>
        <button className="btn primary" disabled={!view || !!busy} onClick={onCompile} title={s?.blocking ? '还有阻断缺口' : '编译并发布 LangGraph 代码包'}>
          {busy === 'compile' ? '编译中…' : '🚀 编译发布'}
        </button>
      </div>
    </header>
  )
}
