import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import { useWorkbench } from '../context'
import type { ChatMessage } from '../types'

const QUICK = ['现在还缺什么？', '把保单查询超时改成 10 秒', '确认节点 人工确认预审结论', '帮我给开发提个待办']

function Bubble({ m, applied, disabled, onApply }: { m: ChatMessage; applied: boolean; disabled: boolean; onApply: (m: ChatMessage) => void }) {
  return (
    <div className={`bubble ${m.role}`}>
      <div className="bubble-text">{m.content}</div>
      {m.patch_labels.length > 0 && (
        <div className="chips">
          {m.patch_labels.map((l, i) => (
            <span key={i} className="chip applied" title="已写入图纸">
              ✓ {l}
            </span>
          ))}
          {m.revision !== null && <span className="chip muted">→ v{m.revision}</span>}
        </div>
      )}
      {m.proposed_ops.length > 0 && (
        <div className="proposal-box">
          <div className="chips">
            {m.proposed_labels.map((l, i) => (
              <span key={i} className="chip proposed">
                ◌ {l}
              </span>
            ))}
          </div>
          {applied ? (
            <span className="chip applied">✓ 已应用</span>
          ) : (
            <button className="btn small primary" disabled={disabled} onClick={() => onApply(m)}>
              应用这些修改
            </button>
          )}
        </div>
      )}
      {m.ticket_ids.length > 0 && (
        <div className="chips">
          {m.ticket_ids.map((t) => (
            <span key={t} className="chip ticket">
              🎫 {t}
            </span>
          ))}
        </div>
      )}
    </div>
  )
}

export function ChatPanel() {
  const { view, selection, busy, act, patch } = useWorkbench()
  const [text, setText] = useState('')
  const [appliedIds, setAppliedIds] = useState<Record<string, boolean>>({})
  const listRef = useRef<HTMLDivElement>(null)
  const sid = view.session.session_id

  useEffect(() => {
    setAppliedIds({})
  }, [sid])

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: 'smooth' })
  }, [view.messages.length, sid])

  const send = async (message: string, clearInput = false) => {
    if (!message.trim() || busy) return
    const r = await act('chat', () =>
      api.chat(sid, {
        message,
        base_revision: view.session.revision,
        node_id: selection?.kind === 'node' ? selection.id : null,
      }),
    )
    if (r && clearInput) setText('')
  }

  const applyProposal = async (msg: ChatMessage) => {
    if (busy || appliedIds[msg.id]) return
    const ok = await patch(msg.proposed_ops, '已应用 AI 提议的修改', 'chat_ai')
    if (ok) setAppliedIds((prev) => ({ ...prev, [msg.id]: true }))
  }

  const selectedName = selection?.kind === 'node' ? view.canvas.nodes.find((n) => n.id === selection.id)?.name : null
  return (
    <div className="chat">
      <div className="chat-list" ref={listRef}>
        {view.messages.map((m) => (
          <Bubble key={m.id} m={m} applied={!!appliedIds[m.id]} disabled={!!busy} onApply={applyProposal} />
        ))}
        {busy === 'chat' && <div className="bubble assistant typing">思考中…</div>}
      </div>
      <div className="quick">
        {QUICK.map((q) => (
          <button key={q} className="quick-chip" onClick={() => send(q)} disabled={!!busy}>
            {q}
          </button>
        ))}
      </div>
      <form
        className="chat-input"
        onSubmit={(e) => {
          e.preventDefault()
          send(text, true)
        }}
      >
        {selectedName && <div className="chat-focus">当前选中：{selectedName}（可以直接说“把它改成规则节点”）</div>}
        <textarea
          value={text}
          rows={2}
          placeholder="用一句话修改图纸，例如“把保单查询超时改成 10 秒”。密钥请走右侧“安全凭证”，不要发在这里。"
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              send(text, true)
            }
          }}
        />
        <button className="btn primary" type="submit" disabled={!text.trim() || !!busy}>
          发送
        </button>
      </form>
    </div>
  )
}
