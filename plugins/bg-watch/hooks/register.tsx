import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { BgTask } from '../types'
import { SHELL_TOOLS, TaskLaunch, TaskList, TaskNotifications } from './logic'
import { textsFor } from './texts'

const PANE = 'bg-watch'
const COMMAND = 'bg-tasks'
let texts = textsFor(undefined) // set by register from the plugin's option
const WATCHED_TOOLS = new Set([...SHELL_TOOLS, 'Agent', 'Workflow', 'Monitor', 'TaskStop'])

// Change a tag when the stored value's fields change: it declines what an earlier version stored.
// The tasks and the status line last written (the same text is not written again: a rewrite moves the line among the
// others), in one value so that one update decides them together.
const stateAtom = atom({ plugin: 'bg-watch', key: 'state' } as const, { tasks: [], shown: '' }, { shape: 'state-2' })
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
// the old finished tasks and writes the status line when its text changed.
const change = async ($: EngineInterface, edit: (list: TaskList, now: number) => TaskList) => {
  const now = await $.clock.now()
  let text: string | undefined
  let isNew = false
  await update($, stateAtom, state => {
    const list = edit(new TaskList(state.tasks), now).pruned(now)
    text = list.statusLine(texts)
    isNew = (text ?? '') !== state.shown
    return { tasks: list.tasks.slice(), shown: text ?? '' }
  })
  if (isNew) $.ui.status(text)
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
      await change($, (list, now) => list.finish(note.id, status, now, note.summary))
      $.ui.log(`bg-watch: notification ${note.id} -> ${status}${known ? '' : ' (not tracked)'}`, { to: 'debug' })
      if (status === 'failed' && known?.status === 'running') {
        $.ui.toast(`${texts.failed}${known.label}`)
        void $.ui.notify(`${texts.failedNotice}${known.label}`, { title: texts.title })
      }
    }
  } catch (error) {
    $.ui.log(`bg-watch: notification handling failed: ${String(error)}`, { to: 'debug' })
  }
  return next(e)
}

export const register: Register = (on, options) => {
  texts = textsFor(options?.language)
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: COMMAND, description: 'Show background tasks in a side pane' })

    if (new TaskList(await tasksOf($)).hasRunning()) void $.ui.open({ id: PANE, title: texts.title })
    return next(e)
  })

  on('command.run', { command: COMMAND }, async $ => {
    await $.ui.open({ id: PANE, title: texts.title })
    return { text: texts.opened }
  }).catch(($, e, next) => next(e))

  on('tool.call', async ($, e, next) => {
    const ran = await next(e)
    if (!WATCHED_TOOLS.has(e.tool) || ran.deny !== undefined || ran.isError) return ran
    try {
      const input = e as unknown as Loose
      const stoppedId = TaskLaunch.stoppedId(e.tool, input)
      if (stoppedId !== undefined) {
        await change($, (list, now) => list.finish(stoppedId, 'killed', now))
        return ran
      }
      const launch = TaskLaunch.from(e.tool, input, (ran.result ?? {}) as Loose, ran.text ?? '')
      if (launch === undefined) return ran
      void $.ui.open({ id: PANE, title: texts.title })
      $.ui.log(`bg-watch: tracking ${launch.kind} ${launch.id} at ${launch.outputPath ?? launch.watchDir ?? '(no path)'}`, {
        to: 'debug',
      })
      await change($, (list, now) => list.add(TaskLaunch.start(launch, now), now))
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
        {shown.length === 0 && <Text dimColor>{texts.empty}</Text>}
        {shown.map(task => {
          const elapsed = TaskList.formatDuration((task.endedAt ?? now) - task.startedAt, texts)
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
