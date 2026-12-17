import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { BgTask } from '../types'
import { TaskLaunch, TaskList, TaskNotifications } from './logic'

const PANE = 'bg-watch'
const TITLE = 'Фоновые задачи'
const COMMAND = 'bg-tasks'
// One snapshot per session, for Claude to read the same liveness the pane shows.
const SNAPSHOT_DIR = '/tmp/bg-watch'
const WATCHED_TOOLS = new Set(['Bash', 'Agent', 'Workflow', 'Monitor', 'TaskStop'])

// Change a tag when the stored value's fields change: it declines what an earlier version stored.
const tasksAtom = atom({ plugin: 'bg-watch', key: 'tasks' } as const, [], { shape: 'tasks-2' })
// The status line last written: the same text is not written again (a rewrite moves the line among the others).
const shownAtom = atom({ plugin: 'bg-watch', key: 'shown' } as const, '', { shape: 'shown-1' })

const ICONS = { running: '▶', completed: '✓', failed: '✗', killed: '■' } as const
const COLORS = { running: 'success', completed: 'inactive', failed: 'error', killed: 'inactive' } as const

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

// Tasks change only on their events (launch, stop, a notification): no timer polls their output.
const showStatus = async ($: EngineInterface) => {
  const text = new TaskList(await read($, tasksAtom)).statusLine()
  if ((text ?? '') === (await read($, shownAtom))) return
  await update($, shownAtom, () => text ?? '')
  $.ui.status(text)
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
    await showStatus($)
    await $.fs.write(`${SNAPSHOT_DIR}/${await $.session.id()}.json`, JSON.stringify({ at: now, via: 'notice', tasks: after.tasks }, null, 1))
  } catch (error) {
    $.ui.log(`bg-watch: notification handling failed: ${String(error)}`, { to: 'debug' })
  }
  return next(e)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: COMMAND, description: 'Show background tasks with liveness in a side pane' })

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
        await showStatus($)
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
      await showStatus($)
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
    const now = await $.clock.now()
    const room = Math.max(1, Math.floor(((e.viewport?.rows ?? 24) - 2) / 2))
    const shown = [...tasks].reverse().slice(0, room)

    return (
      <Box flexDirection="column">
        {shown.length === 0 && <Text dimColor>Фоновых задач нет.</Text>}
        {shown.map(task => {
          const elapsed = TaskList.formatDuration((task.endedAt ?? now) - task.startedAt)
          return (
            <Box flexDirection="column">
              <Text color={COLORS[task.status]} wrap="truncate-end">
                {`${ICONS[task.status]} ${task.label}`}
              </Text>
              <Text dimColor wrap="truncate-end">
                {`  ${task.kind} · ${elapsed} · ${task.status}${task.summary ? ` · ${task.summary}` : ''}`}
              </Text>
            </Box>
          )
        })}
      </Box>
    )
  })
}
