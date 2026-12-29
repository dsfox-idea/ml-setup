import type { BgTask, TaskStatus } from '../types'
import type { Texts } from './texts'

export const KEEP_FINISHED_MS = 30 * 60_000
export const MAX_TASKS = 30
export const SHELL_TOOLS = ['Bash', 'PowerShell']

export type TaskNotification = { id: string; status: TaskStatus | undefined; summary?: string }

export class TaskNotifications {
  static readonly MARKER = '<task-notification>'

  static statusFromWord(word: string): TaskStatus | undefined {
    const lower = word.toLowerCase()
    if (['completed', 'succeeded', 'success'].includes(lower)) return 'completed'
    if (['failed', 'error', 'timeout'].includes(lower)) return 'failed'
    if (['killed', 'stopped', 'cancelled', 'canceled'].includes(lower)) return 'killed'
    return undefined
  }

  static parse(text: string): TaskNotification[] {
    const blocks = text.match(/<task-notification>[\s\S]*?<\/task-notification>/g) ?? []
    const found: TaskNotification[] = []
    for (const block of blocks) {
      const id = TaskNotifications.tag(block, 'task-id')
      const word = TaskNotifications.tag(block, 'status')
      if (id === undefined || word === undefined) continue
      found.push({
        id,
        status: TaskNotifications.statusFromWord(word),
        summary: TaskNotifications.tag(block, 'summary'),
      })
    }
    return found
  }

  private static tag(block: string, name: string): string | undefined {
    return block.match(new RegExp(`<${name}>([\\s\\S]*?)</${name}>`))?.[1]?.trim()
  }
}

export class OutputSummary {
  private static readonly ANSI = /\u001b\[[0-9;?]*[A-Za-z]/g
  private static readonly MAX_LINE = 100

  static outputPathFrom(text: string): string | undefined {
    return (
      text.match(/Output is being written to:\s*(\S+?\.output)\b/)?.[1] ??
      text.match(/(\/\S+?\/tasks\/\S+?\.output)\b/)?.[1]
    )
  }

  static oneLine(text: string): string {
    const flat = text.replace(OutputSummary.ANSI, '').replace(/\s+/g, ' ').trim()
    const limit = OutputSummary.MAX_LINE
    return flat.length > limit ? `${flat.slice(0, limit - 1)}…` : flat
  }
}

export type NewTask = {
  id: string
  kind: BgTask['kind']
  label: string
  outputPath?: string
  watchDir?: string
}

type Loose = Record<string, unknown>

const text = (value: unknown): string | undefined =>
  typeof value === 'string' && value !== '' ? value : undefined

// Reads a finished tool call and names the background task it started, if any.
export class TaskLaunch {
  static from(tool: string, input: Loose, result: Loose, modelText: string): NewTask | undefined {
    if (SHELL_TOOLS.includes(tool)) {
      const id = text(result.backgroundTaskId)
      if (id === undefined) return undefined
      return {
        id,
        kind: 'shell',
        label: OutputSummary.oneLine(text(input.description) ?? text(input.command) ?? id),
        outputPath: text(result.backgroundOutputPath) ?? OutputSummary.outputPathFrom(modelText),
      }
    }
    if (tool === 'Agent') {
      const id = text(result.agentId)
      if (result.status !== 'async_launched' || id === undefined) return undefined
      return {
        id,
        kind: 'agent',
        label: OutputSummary.oneLine(text(result.description) ?? id),
        outputPath: text(result.outputFile),
      }
    }
    if (tool === 'Workflow') {
      const id = text(result.taskId)
      if (id === undefined) return undefined
      return { id, kind: 'workflow', label: text(result.workflowName) ?? 'workflow', watchDir: text(result.transcriptDir) }
    }
    if (tool === 'Monitor') {
      const id = text(result.taskId)
      if (id === undefined) return undefined
      return {
        id,
        kind: 'monitor',
        label: OutputSummary.oneLine(text(input.description) ?? id),
        outputPath: OutputSummary.outputPathFrom(modelText),
      }
    }
    return undefined
  }

  static stoppedId(tool: string, input: Loose): string | undefined {
    return tool === 'TaskStop' ? (text(input.task_id) ?? text(input.shell_id)) : undefined
  }

  static start(task: NewTask, now: number): BgTask {
    return { ...task, startedAt: now, status: 'running' }
  }
}

export class TaskList {
  constructor(readonly tasks: readonly BgTask[]) {}

  static formatDuration(ms: number, texts: Texts): string {
    const seconds = Math.max(0, Math.floor(ms / 1000))
    if (seconds < 60) return `${seconds}${texts.seconds}`
    const minutes = Math.floor(seconds / 60)
    if (minutes < 60) return `${minutes}${texts.minutes}`
    return `${Math.floor(minutes / 60)}${texts.hours} ${minutes % 60}${texts.minutes}`
  }

  hasRunning(): boolean {
    return this.tasks.some(task => task.status === 'running')
  }

  add(task: BgTask, now: number): TaskList {
    const others = this.tasks.filter(existing => existing.id !== task.id)
    return new TaskList([...others, task]).pruned(now)
  }

  finish(id: string, status: TaskStatus, now: number, summary?: string): TaskList {
    return new TaskList(
      this.tasks.map(task =>
        task.id === id && task.status === 'running'
          ? { ...task, status, endedAt: now, summary: summary ?? task.summary }
          : task,
      ),
    )
  }

  pruned(now: number): TaskList {
    return new TaskList(
      this.tasks
        .filter(task => task.status === 'running' || now - (task.endedAt ?? now) < KEEP_FINISHED_MS)
        .slice(-MAX_TASKS),
    )
  }

  find(id: string): BgTask | undefined {
    return this.tasks.find(task => task.id === id)
  }

  /** The status bar: tasks under way and failed ones; nothing when there are none. */
  statusLine(texts: Texts): string | undefined {
    const running = this.tasks.filter(task => task.status === 'running').length
    const failed = this.tasks.filter(task => task.status === 'failed').length
    const parts = [running ? `▶${running}` : '', failed ? `✗${failed}` : ''].filter(part => part !== '')
    return parts.length === 0 ? undefined : `${texts.status} ${parts.join(' ')}`
  }
}
