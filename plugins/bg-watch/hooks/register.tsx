import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { BgTask } from '../types'
import { TaskLaunch, TaskList, TaskNotifications } from './logic'

const PANE = 'bg-watch'
const TITLE = 'Фоновые задачи'
const COMMAND = 'bg-tasks'
// One snapshot per session, for Claude to read the same tasks the pane shows.
const SNAPSHOT_DIR = '/tmp/bg-watch'
const WATCHED_TOOLS = new Set(['Bash', 'Agent', 'Workflow', 'Monitor', 'TaskStop'])

// Change a tag when the stored value's fields change: it declines what an earlier version stored.
// The tasks, the status line last written (the same text is not written again: a rewrite moves the line among the
// others) and a version that grows with each change, all in one value so that one update decides them together.
const stateAtom = atom({ plugin: 'bg-watch', key: 'state' } as const, { tasks: [], shown: '', version: 0 }, { shape: 'state-1' })
const tasksOf = async ($: EngineInterface) => (await read($, stateAtom)).tasks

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

// Tasks change only on their events (launch, stop, a notification): no timer polls their output. Each change prunes
// the old finished tasks, writes the status line when its text changed, and then the snapshot.
const change = async ($: EngineInterface, edit: (list: TaskList, now: number) => TaskList, via: string) => {
  const now = await $.clock.now()
  let text: string | undefined
  let isNew = false
  await update($, stateAtom, state => {
    const list = edit(new TaskList(state.tasks), now).pruned(now)
    text = list.statusLine()
    isNew = (text ?? '') !== state.shown
    return { tasks: list.tasks.slice(), shown: text ?? '', version: state.version + 1 }
  })
  if (isNew) $.ui.status(text)
  await writeSnapshot($, via)
}

// A later change may finish its write first: the writer that sees the state moved on writes again.
const writeSnapshot = async ($: EngineInterface, via: string) => {
  const path = `${SNAPSHOT_DIR}/${await $.session.id()}.json`
  for (let attempt = 0; attempt < 3; attempt++) {
    const state = await read($, stateAtom)
    await $.fs.write(path, JSON.stringify({ at: await $.clock.now(), via, tasks: state.tasks }, null, 1))
    if ((await read($, stateAtom)).version === state.version) return
  }
}

// Task notifications reach a session by several routes, and a higher-tier plugin may send an
// event past this one, so every route is watched; finishing a task twice is a no-op.
const onNotice = async ($: EngineInterface, e: unknown, next: (e: unknown) => unknown) => {
  const loose = e as Loose
  const text =
    typeof loose.text === 'string' ? loose.text : contentText((loose.message as Loose | undefined)?.content)
  if (!text.includes(TaskNotifications.MARKER)) return next(e)
  try {
    for (const note of TaskNotifications.parse(text)) {
      const status = note.status
      if (status === undefined) {
        $.ui.log(`bg-watch: notification ${note.id} has an unknown status word`, { to: 'debug' })
        continue
      }
      const known = new TaskList(await tasksOf($)).find(note.id)
      await change($, (list, now) => list.finish(note.id, status, now, note.summary), 'notice')
      $.ui.log(`bg-watch: notification ${note.id} -> ${status}${known ? '' : ' (not tracked)'}`, { to: 'debug' })
      if (status === 'failed' && known?.status === 'running') {
        $.ui.toast(`✗ Фоновая задача упала: ${known.label}`)
        void $.ui.notify(`Упала: ${known.label}`, { title: TITLE })
      }
    }
  } catch (error) {
    $.ui.log(`bg-watch: notification handling failed: ${String(error)}`, { to: 'debug' })
  }
  return next(e)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: COMMAND, description: 'Show background tasks in a side pane' })

    if (new TaskList(await tasksOf($)).hasRunning()) void $.ui.open({ id: PANE, title: TITLE })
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
      const stoppedId = TaskLaunch.stoppedId(e.tool, input)
      if (stoppedId !== undefined) {
        await change($, (list, now) => list.finish(stoppedId, 'killed', now), 'stop')
        return ran
      }
      const launch = TaskLaunch.from(e.tool, input, (ran.result ?? {}) as Loose, ran.text ?? '')
      if (launch === undefined) return ran
      void $.ui.open({ id: PANE, title: TITLE })
      $.ui.log(`bg-watch: tracking ${launch.kind} ${launch.id} at ${launch.outputPath ?? launch.watchDir ?? '(no path)'}`, {
        to: 'debug',
      })
      await change($, (list, now) => list.add(TaskLaunch.start(launch, now), now), 'launch')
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
    const tasks = await tasksOf($)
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
