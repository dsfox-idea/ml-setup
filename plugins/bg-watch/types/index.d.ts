export type TaskKind = 'shell' | 'agent' | 'workflow' | 'monitor'
export type TaskStatus = 'running' | 'completed' | 'failed' | 'killed'

export type BgTask = {
  id: string
  kind: TaskKind
  label: string
  startedAt: number
  status: TaskStatus
  endedAt?: number
  outputPath?: string
  watchDir?: string
  lastChangeAt: number
  lastSize: number
  lastLine?: string
  summary?: string
  isAlerted?: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'bg-watch': { tasks: Shaped<BgTask[]>; now: Shaped<number> }
  }
}
