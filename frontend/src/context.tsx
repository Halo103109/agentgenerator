import { createContext, useContext } from 'react'
import type { CenterTab, Selection, SessionView } from './types'

export type Tone = 'info' | 'ok' | 'warn' | 'error'

export interface Workbench {
  view: SessionView
  selection: Selection
  busy: string | null
  /** 包装一次后端调用：统一忙碌态、错误提示、409 自动刷新；响应里带 session 时自动同步 */
  act: <T>(label: string, fn: () => Promise<T>, success?: string | ((r: T) => string)) => Promise<T | null>
  /** 以当前版本号提交类型化补丁（画布编辑、右侧表单与悬浮助手共用同一通道） */
  patch: (ops: Record<string, unknown>[], success?: string, source?: 'user' | 'chat_ai') => Promise<boolean>
  /** 静默保存或重置画布拖拽坐标（独立于 Spec revision） */
  saveLayout: (positions?: Record<string, { x: number; y: number }>, reset?: boolean) => Promise<void>
  select: (s: Selection) => void
  focusNode: (nodeId: string) => void
  toast: (text: string, tone?: Tone) => void
  openCenter: (tab?: CenterTab) => void
  closeCenter: () => void
  openRun: () => void
  ontologyFilter: string | null
  setOntologyFilter: (key: string | null) => void
  requestDeleteNode: (nodeId: string) => void
  runPrefill: (url?: string) => Promise<void>
  compileNow: () => Promise<void>
  focusFirstBlocking: () => void
}

export const WorkbenchContext = createContext<Workbench | null>(null)

export function useWorkbench(): Workbench {
  const ctx = useContext(WorkbenchContext)
  if (!ctx) throw new Error('WorkbenchContext missing')
  return ctx
}
