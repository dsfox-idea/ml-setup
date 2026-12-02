import type { BgTask, TaskStatus } from '../types'

export const QUIET_MS = 2 * 60_000
export const STALL_MS = 10 * 60_000
export const KEEP_FINISHED_MS = 30 * 60_000
export const MAX_TASKS = 30
export const MAX_READ_BYTES = 4 * 1024 * 1024

export type Health = 'running' | 'quiet' | 'stalled' | 'completed' | 'failed' | 'killed'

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

type TranscriptBlock = { type?: string; text?: string; name?: string }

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

  static lastLine(text: string): string | undefined {
    const lines = text.replace(OutputSummary.ANSI, '').split(/\r?\n|\r/)
    for (const raw of [...lines].reverse()) {
      const line = raw.trim()
      if (line === '') continue
      if (line.startsWith('{')) {
        const summary = OutputSummary.transcriptLine(line)
        if (summary !== undefined) return summary
        continue
      }
      return OutputSummary.oneLine(line)
    }
    return undefined
  }

  private static transcriptLine(line: string): string | undefined {
    let parsed: unknown
    try {
      parsed = JSON.parse(line)
    } catch {
      return undefined
    }
    const content = (parsed as { message?: { content?: unknown } }).message?.content
    if (typeof content === 'string') return OutputSummary.oneLine(content)
    if (!Array.isArray(content)) return undefined
    for (const block of [...(content as TranscriptBlock[])].reverse()) {
      if (block.type === 'tool_use' && block.name) return `→ ${block.name}`
      if (block.type === 'text' && block.text) return OutputSummary.oneLine(block.text)
      if (block.type === 'tool_result') return '← результат инструмента'
    }
    return undefined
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
    if (tool === 'Bash') {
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
    return { ...task, startedAt: now, status: 'running', lastChangeAt: now, lastSize: 0 }
  }
}

type FileFacts = { kind: string; size: number; mtimeMs: number }
type DirEntry = { name: string; kind: string; size: number; mtimeMs: number }
type AgentFacts = { id: string; status: string }

// Pure liveness decisions; the hooks do the file system calls these ask for.
export class TaskProbe {
  static agentStatus(task: BgTask, agents: readonly AgentFacts[], now: number): BgTask {
    const status = agents.find(agent => agent.id === task.id)?.status
    return status === 'completed' || status === 'failed' || status === 'killed'
      ? { ...task, status, endedAt: now }
      : task
  }

  // Undefined means the file did not change since the last probe.
  static fileChanged(task: BgTask, stat: FileFacts | undefined): BgTask | undefined {
    if (stat === undefined || stat.kind !== 'file') return undefined
    if (stat.size === task.lastSize && stat.mtimeMs <= task.lastChangeAt) return undefined
    const changed = { ...task, lastSize: stat.size, lastChangeAt: Math.max(task.lastChangeAt, stat.mtimeMs) }
    return stat.size > MAX_READ_BYTES ? { ...changed, lastLine: '(вывод больше 4 МБ)' } : changed
  }

  static needsRead(task: BgTask): boolean {
    return task.lastSize <= MAX_READ_BYTES
  }

  static withText(task: BgTask, content: string | undefined): BgTask {
    const line = content === undefined ? undefined : OutputSummary.lastLine(content)
    return line === undefined ? task : { ...task, lastLine: line }
  }

  static fromEntries(task: BgTask, entries: readonly DirEntry[]): BgTask {
    const files = entries.filter(entry => entry.kind === 'file')
    if (files.length === 0) return task
    const newest = files.reduce((best, entry) => (entry.mtimeMs > best.mtimeMs ? entry : best))
    const total = files.reduce((sum, entry) => sum + entry.size, 0)
    if (total === task.lastSize && newest.mtimeMs <= task.lastChangeAt) return task
    return {
      ...task,
      lastSize: total,
      lastChangeAt: Math.max(task.lastChangeAt, newest.mtimeMs),
      lastLine: `${files.length} файлов, свежий: ${newest.name}`,
    }
  }
}

export class TaskList {
  constructor(readonly tasks: readonly BgTask[]) {}

  static healthOf(task: BgTask, now: number): Health {
    if (task.status !== 'running') return task.status
    const silence = now - task.lastChangeAt
    if (silence >= STALL_MS) return 'stalled'
    if (silence >= QUIET_MS) return 'quiet'
    return 'running'
  }

  static formatDuration(ms: number): string {
    const seconds = Math.max(0, Math.floor(ms / 1000))
    if (seconds < 60) return `${seconds}с`
    const minutes = Math.floor(seconds / 60)
    if (minutes < 60) return `${minutes}м`
    return `${Math.floor(minutes / 60)}ч ${minutes % 60}м`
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

  // Probes run outside the state write, so a task finished meanwhile keeps its final status.
  mergeProbed(probed: readonly BgTask[], now: number): TaskList {
    const byId = new Map(probed.map(task => [task.id, task]))
    return new TaskList(
      this.tasks.map(task => {
        const fresh = byId.get(task.id)
        return fresh !== undefined && task.status === 'running' ? fresh : task
      }),
    ).pruned(now)
  }

  pruned(now: number): TaskList {
    return new TaskList(
      this.tasks
        .filter(task => task.status === 'running' || now - (task.endedAt ?? now) < KEEP_FINISHED_MS)
        .slice(-MAX_TASKS),
    )
  }

  newlyStalled(now: number): BgTask[] {
    return this.tasks.filter(task => TaskList.healthOf(task, now) === 'stalled' && !task.isAlerted)
  }

  markAlerted(ids: ReadonlySet<string>): TaskList {
    return new TaskList(this.tasks.map(task => (ids.has(task.id) ? { ...task, isAlerted: true } : task)))
  }

  find(id: string): BgTask | undefined {
    return this.tasks.find(task => task.id === id)
  }

  statusLine(now: number): string | undefined {
    const counts = { running: 0, quiet: 0, stalled: 0, failed: 0 }
    for (const task of this.tasks) {
      const health = TaskList.healthOf(task, now)
      if (health === 'running' || health === 'quiet' || health === 'stalled' || health === 'failed') {
        counts[health]++
      }
    }
    const parts = [
      counts.running ? `▶${counts.running}` : '',
      counts.quiet ? `…${counts.quiet}` : '',
      counts.stalled ? `⚠${counts.stalled}` : '',
      counts.failed ? `✗${counts.failed}` : '',
    ].filter(part => part !== '')
    return parts.length === 0 ? undefined : `фон ${parts.join(' ')}`
  }
}
