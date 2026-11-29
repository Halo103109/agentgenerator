import { useState } from 'react'
import { useWorkbench } from '../context'

const COLLAPSE_KEY = 'agentgenerator.guide_collapsed'

export function GuideStrip() {
  const { view, busy, openCenter, openRun, runPrefill, compileNow, focusFirstBlocking } = useWorkbench()
  const [collapsed, setCollapsed] = useState(() => localStorage.getItem(COLLAPSE_KEY) === '1')

  const toggle = () => {
    setCollapsed((c) => {
      const next = !c
      localStorage.setItem(COLLAPSE_KEY, next ? '1' : '0')
      return next
    })
  }

  const blockingGaps = view.gaps.filter((g) => g.severity === 'blocking')
  const hasApiUnbound = view.gaps.some((g) => g.code === 'api_binding_missing')
  const pendingPrefill = view.prefill.filter((p) => p.status === 'pending')
  const unconfiguredSecrets = view.secrets.filter((s) => !s.configured)
  const compiled = view.session.compiled
  const stale = Boolean(compiled && compiled.session_revision !== view.session.revision)

  const step1Done = true
  const step2Done = !hasApiUnbound && pendingPrefill.length === 0 && unconfiguredSecrets.length === 0
  const step3Done = blockingGaps.length === 0
  const step4Done = Boolean(compiled && !stale)

  const currentStep = !step2Done ? 2 : !step3Done ? 3 : !step4Done ? 4 : 5

  // 永远只给新手 1 句清晰提示 + 1 个明确动作
  let hint = ''
  let actionLabel = ''
  let onAction: (() => void) | null = null
  let secondaryLabel = ''
  let onSecondary: (() => void) | null = null

  if (pendingPrefill.length > 0) {
    hint = `AI 已生成 ${pendingPrefill.length} 条预填建议，核对后可一键采纳`
    actionLabel = '审阅预填建议'
    onAction = () => openCenter('prefill')
  } else if (hasApiUnbound) {
    const n = view.gaps.filter((g) => g.code === 'api_binding_missing').length
    hint = `还有 ${n} 个接口节点未绑定，点一下即可自动匹配接口与参数`
    actionLabel = busy === 'prefill' ? '预填中…' : '✨ 一键 AI 预填'
    onAction = () => runPrefill()
  } else if (unconfiguredSecrets.length > 0) {
    hint = `需录入安全凭证「${unconfiguredSecrets[0].secret_ref}」以便真实试调接口`
    actionLabel = '录入安全凭证'
    onAction = () => openCenter('secrets')
  } else if (blockingGaps.length > 0) {
    const first = blockingGaps[0]
    hint = `还剩 ${blockingGaps.length} 个阻断项：${first.title}`
    actionLabel = '定位去处理 →'
    onAction = focusFirstBlocking
  } else if (!compiled || stale) {
    hint = stale ? '图纸已更新，重新编译后试跑才会生效' : '所有阻断项已清零，可以编译生成可运行的智能体'
    actionLabel = busy === 'compile' ? '编译中…' : stale ? '🚀 重新编译' : '🚀 编译发布'
    onAction = compileNow
  } else {
    hint = `已发布 ${compiled.bot_name}（Spec v${compiled.spec_revision}），可立即试跑验证或导出图纸`
    actionLabel = '▶ 立即试跑'
    onAction = openRun
    secondaryLabel = '查看 Spec / Diff'
    onSecondary = () => openCenter('spec')
  }

  const steps = [
    { n: 1, label: '导入流程', done: step1Done },
    { n: 2, label: '预填与凭证', done: step2Done },
    { n: 3, label: '核对阻断项', done: step3Done },
    { n: 4, label: '编译与试跑', done: step4Done },
  ]

  if (collapsed) {
    return (
      <div className="guide-strip collapsed">
        <div className="guide-mini">
          {steps.map((st) => (
            <span key={st.n} className={`g-dot ${st.done ? 'done' : currentStep === st.n ? 'now' : ''}`} title={`${st.n}. ${st.label}`} />
          ))}
          <span className="muted small">{hint}</span>
        </div>
        <div className="guide-actions">
          {onAction && (
            <button className="btn small primary" disabled={!!busy} onClick={onAction}>
              {actionLabel}
            </button>
          )}
          <button className="icon-btn" onClick={toggle} title="展开新手指引条">
            ▾
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="guide-strip">
      <div className="guide-steps">
        {steps.map((st, idx) => (
          <div key={st.n} className="g-step-wrap">
            <span className={`g-step ${st.done ? 'done' : currentStep === st.n ? 'now' : ''}`}>
              <i>{st.done ? '✓' : st.n}</i>
              {st.label}
            </span>
            {idx < steps.length - 1 && <span className="g-sep">→</span>}
          </div>
        ))}
      </div>
      <div className="guide-next">
        <span className="guide-hint">{hint}</span>
        {onAction && (
          <button className="btn small primary" disabled={!!busy} onClick={onAction}>
            {actionLabel}
          </button>
        )}
        {secondaryLabel && onSecondary && (
          <button className="btn small ghost" onClick={onSecondary}>
            {secondaryLabel}
          </button>
        )}
        <button className="icon-btn" onClick={toggle} title="收起指引条">
          ▴
        </button>
      </div>
    </div>
  )
}
