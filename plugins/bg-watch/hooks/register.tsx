import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { BgTask } from '../types'
import { TaskLaunch, TaskList, TaskNotifications, TaskProbe } from './logic'

const PANE = 'bg-watch'
const TITLE = 'Фоновые задачи'
const COMMAND = 'bg-tasks'
const TICK_MS = 2000
// One snapshot per session, for Claude to read the same liveness the pane shows.
const SNAPSHOT_DIR = '/tmp/bg-watch'
const WATCHED_TOOLS = new Set(['Bash', 'Agent', 'Workflow', 'Monitor', 'TaskStop'])

// Change a tag when the stored value's fields change: it declines what an earlier version stored.
const tasksAtom = atom({ plugin: 'bg-watch', key: 'tasks' } as const, [], { shape: 'tasks-1' })
const nowAtom = atom({ plugin: 'bg-watch', key: 'now' } as const, 0, { shape: 'now-1' })

const ICONS = { running: '▶', quiet: '…', stalled: '⚠', completed: '✓', failed: '✗', killed: '■' } as const
const COLORS = {
  running: 'success',
  quiet: 'subtle',
  stalled: 'warning',
  completed: 'inactive',
  failed: 'error',
  killed: 'inactive',
} as const

type Loose = Record<string, unknown>

const contentText = (content: unknown): string => {
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  return content
    .map(block => {
      const value = (block as Loose).text ?? (block as Loose).content
      return typeof value === 'string' ? value : ''
    })
    .join('\n')
}

// Task notifications reach a session by several routes, and a higher-tier plugin may send an
// event past this one, so every route is watched; finishing a task twice is a no-op.
const onNotice = async ($: EngineInterface, e: unknown, next: (e: unknown) => unknown) => {
  const loose = e as Loose
  const text =
    typeof loose.text === 'string' ? loose.text : contentText((loose.message as Loose | undefined)?.content)
  if (!text.includes(TaskNotifications.MARKER)) return next(e)
  try {
    const now = await $.clock.now()
    for (const note of TaskNotifications.parse(text)) {
      const status = note.status
      if (status === undefined) {
        $.ui.log(`bg-watch: notification ${note.id} has an unknown status word`, { to: 'debug' })
        continue
      }
      const known = new TaskList(await read($, tasksAtom)).find(note.id)
      await update($, tasksAtom, list => new TaskList(list).finish(note.id, status, now, note.summary).tasks.slice())
      $.ui.log(`bg-watch: notification ${note.id} -> ${status}${known ? '' : ' (not tracked)'}`, { to: 'debug' })
      if (status === 'failed' && known?.status === 'running') {
        $.ui.toast(`✗ Фоновая задача упала: ${known.label}`)
        void $.ui.notify(`Упала: ${known.label}`, { title: TITLE })
      }
    }
    const after = new TaskList(await read($, tasksAtom))
    $.ui.status(after.statusLine(now))
    await $.fs.write(`${SNAPSHOT_DIR}/${await $.session.id()}.json`, JSON.stringify({ at: now, via: 'notice', tasks: after.tasks }, null, 1))
  } catch (error) {
    $.ui.log(`bg-watch: notification handling failed: ${String(error)}`, { to: 'debug' })
  }
  return next(e)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: COMMAND, description: 'Show background tasks with liveness in a side pane' })

    $.clock.every(TICK_MS, async () => {
      try {
        const list = new TaskList(await read($, tasksAtom))
        if (!list.hasRunning()) return
        const now = await $.clock.now()
        const hasAgents = list.tasks.some(task => task.kind === 'agent' && task.status === 'running')
        const agents = hasAgents ? await $.agent.list().catch(() => []) : []

        const probed: BgTask[] = []
        for (const task of list.tasks) {
          if (task.status !== 'running') continue
          let fresh = TaskProbe.agentStatus(task, agents, now)
          if (task.outputPath) {
            const stat = await $.fs.stat(task.outputPath).catch(() => undefined)
            const changed = TaskProbe.fileChanged(fresh, stat)
            if (changed !== undefined) {
              fresh = changed
              if (TaskProbe.needsRead(changed)) {
                const content = await $.fs.read(task.outputPath).catch(error => {
                  $.ui.log(`bg-watch: read ${task.outputPath} failed: ${String(error)}`, { to: 'debug' })
                  return undefined
                })
                fresh = TaskProbe.withText(changed, content)
              }
            }
          } else if (task.watchDir) {
            const entries = await $.fs.list(task.watchDir).catch(() => [])
            fresh = TaskProbe.fromEntries(fresh, entries)
          }
          probed.push(fresh)
        }

        await update($, tasksAtom, current => new TaskList(current).mergeProbed(probed, now).tasks.slice())
        const merged = new TaskList(await read($, tasksAtom))
        const stalled = merged.newlyStalled(now)
        if (stalled.length > 0) {
          for (const task of stalled) {
            $.ui.toast(`⚠ Фоновая задача молчит 10+ мин: ${task.label}`)
            $.ui.log(`bg-watch: stalled ${task.id}`, { to: 'debug' })
          }
          const ids = new Set(stalled.map(task => task.id))
          await update($, tasksAtom, current => new TaskList(current).markAlerted(ids).tasks.slice())
        }
        await update($, nowAtom, () => now)
        $.ui.status(merged.statusLine(now))
        await $.fs.write(`${SNAPSHOT_DIR}/${await $.session.id()}.json`, JSON.stringify({ at: now, via: 'tick', tasks: merged.tasks }, null, 1))
      } catch (error) {
        $.ui.log(`bg-watch: tick failed: ${String(error)}`, { to: 'debug' })
      }
    })

    if (new TaskList(await read($, tasksAtom)).hasRunning()) void $.ui.open({ id: PANE, title: TITLE })
    return next(e)
  })

  on('command.run', { command: COMMAND }, async $ => {
    await $.ui.open({ id: PANE, title: TITLE })
    return { text: 'Панель фоновых задач открыта.' }
  }).catch(($, e, next) => next(e))

  on('tool.call', async ($, e, next) => {
    const ran = await next(e)
    if (!WATCHED_TOOLS.has(e.tool) || ran.deny !== undefined || ran.isError) return ran
    try {
      const input = e as unknown as Loose
      const now = await $.clock.now()
      const stoppedId = TaskLaunch.stoppedId(e.tool, input)
      if (stoppedId !== undefined) {
        await update($, tasksAtom, list => new TaskList(list).finish(stoppedId, 'killed', now).tasks.slice())
        $.ui.status(new TaskList(await read($, tasksAtom)).statusLine(now))
        return ran
      }
      const launch = TaskLaunch.from(e.tool, input, (ran.result ?? {}) as Loose, ran.text ?? '')
      if (launch === undefined) return ran
      const task = TaskLaunch.start(launch, now)
      await update($, tasksAtom, list => new TaskList(list).add(task, now).tasks.slice())
      await $.fs.write(`${SNAPSHOT_DIR}/${await $.session.id()}.json`, JSON.stringify({ at: now, via: 'launch', tasks: (await read($, tasksAtom)) }, null, 1))
      $.ui.log(`bg-watch: tracking ${task.kind} ${task.id} at ${task.outputPath ?? task.watchDir ?? '(no path)'}`, {
        to: 'debug',
      })
      $.ui.status(new TaskList(await read($, tasksAtom)).statusLine(now))
      void $.ui.open({ id: PANE, title: TITLE })
    } catch (error) {
      $.ui.log(`bg-watch: tool.call ${e.tool} failed: ${String(error)}`, { to: 'debug' })
    }
    return ran
  }).catch(($, e, next) => next(e))

  on('session.append', onNotice as never).catch(($, e, next) => next(e))
  on('session.receive', onNotice as never).catch(($, e, next) => next(e))
  on('prompt.submit', onNotice as never).catch(($, e, next) => next(e))

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const tasks = await read($, tasksAtom)
    const stored = await read($, nowAtom)
    const now = stored > 0 ? stored : await $.clock.now()
    const room = Math.max(1, Math.floor(((e.viewport?.rows ?? 24) - 2) / 2))
    const shown = [...tasks].reverse().slice(0, room)

    return (
      <Box flexDirection="column">
        {shown.length === 0 && <Text dimColor>Фоновых задач нет.</Text>}
        {shown.map(task => {
          const health = TaskList.healthOf(task, now)
          const elapsed = TaskList.formatDuration((task.endedAt ?? now) - task.startedAt)
          const pulse =
            task.status === 'running' ? `вывод ${TaskList.formatDuration(now - task.lastChangeAt)} назад` : task.status
          const detail = task.status === 'running' ? task.lastLine : (task.summary ?? task.lastLine)
          return (
            <Box flexDirection="column">
              <Text color={COLORS[health]} wrap="truncate-end">
                {`${ICONS[health]} ${task.label}`}
              </Text>
              <Text dimColor wrap="truncate-end">
                {`  ${task.kind} · ${elapsed} · ${pulse}${detail ? ` · ${detail}` : ''}`}
              </Text>
            </Box>
          )
        })}
      </Box>
    )
  })
}
