import { useEffect, useState } from 'react'
import { api } from '../api'
import type { SessionView } from '../types'

type Tab = 'yaml' | 'baseline' | 'compiled'
type DiffResp = Awaited<ReturnType<typeof api.diff>>

function DiffText({ text }: { text: string }) {
  if (!text) return <div className="empty small">没有差异 ✓</div>
  return (
    <pre className="diff">
      {text.split('\n').map((line, i) => (
        <div key={i} className={line.startsWith('+') && !line.startsWith('+++') ? 'add' : line.startsWith('-') && !line.startsWith('---') ? 'del' : line.startsWith('@@') ? 'hunk' : ''}>
          {line || ' '}
        </div>
      ))}
    </pre>
  )
}

export function SpecDrawer({ view, onClose }: { view: SessionView; onClose: () => void }) {
  const [tab, setTab] = useState<Tab>('baseline')
  const [data, setData] = useState<Partial<Record<Tab, DiffResp>>>({})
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
    <div className="drawer-mask" onClick={onClose}>
      <aside className="drawer" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-head">
          <b>施工图纸 Spec · v{view.session.revision}</b>
          <div className="seg">
            <button className={tab === 'baseline' ? 'on' : ''} onClick={() => setTab('baseline')}>对比导入基线</button>
            <button className={tab === 'compiled' ? 'on' : ''} disabled={!view.session.compiled} onClick={() => setTab('compiled')}>对比已发布版本</button>
            <button className={tab === 'yaml' ? 'on' : ''} onClick={() => setTab('yaml')}>完整 YAML</button>
          </div>
          <button className="icon-btn" onClick={onClose}>✕</button>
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
      </aside>
    </div>
  )
}
