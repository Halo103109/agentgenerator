import { createContext, useContext } from 'react'
import type { Selection, SessionView } from './types'

export type Tone = 'info' | 'ok' | 'warn' | 'error'

export interface Workbench {
  view: SessionView
  selection: Selection
  busy: string | null
  /** 包装一次后端调用：统一忙碌态、错误提示、409 自动刷新；响应里带 session 时自动同步三栏 */
  act: <T>(label: string, fn: () => Promise<T>, success?: string | ((r: T) => string)) => Promise<T | null>
  /** 以当前版本号提交类型化补丁（右侧表单与对话共用同一通道） */
  patch: (ops: Record<string, unknown>[], success?: string, source?: 'user' | 'chat_ai') => Promise<boolean>
  select: (s: Selection) => void
  focusNode: (nodeId: string) => void
  toast: (text: string, tone?: Tone) => void
  setRightTab: (tab: RightTab) => void
}

export type RightTab = 'config' | 'gaps' | 'tickets' | 'secrets'

export const WorkbenchContext = createContext<Workbench | null>(null)

export function useWorkbench(): Workbench {
  const ctx = useContext(WorkbenchContext)
  if (!ctx) throw new Error('WorkbenchContext missing')
  return ctx
}
