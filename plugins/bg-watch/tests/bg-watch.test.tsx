import { expect, test } from 'claude-code/testing'

import type { BgTask } from '../types'
import {
  KEEP_FINISHED_MS,
  OutputSummary,
  QUIET_MS,
  STALL_MS,
  TaskLaunch,
  TaskList,
  TaskNotifications,
  TaskProbe,
} from '../hooks/logic'

const PANE = {
  plugin: 'bg-watch',
  component: 'Pane',
  requestId: 'bg-watch',
  props: {
    title: 'Фоновые задачи',
    isFocused: false,
    bodyColumns: 60,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 20 },
    view: {},
  },
} as const

const running = (overrides: Partial<BgTask> = {}): BgTask => ({
  id: 'b1',
  kind: 'shell',
  label: 'sleep',
  startedAt: 0,
  status: 'running',
  lastChangeAt: 0,
  lastSize: 0,
  ...overrides,
})

test('notifications: status words, several blocks, malformed ones skipped', async () => {
  const text = [
    '<task-notification><task-id>a</task-id><status>completed</status><summary>ok</summary></task-notification>',
    '<task-notification><task-id>b</task-id><status>failed</status></task-notification>',
    '<task-notification><task-id>c</task-id><status>killed</status></task-notification>',
    '<task-notification><task-id>d</task-id><status>weird</status></task-notification>',
    '<task-notification><status>completed</status></task-notification>',
  ].join('\n')
  const parsed = TaskNotifications.parse(text)
  expect(parsed.map(note => `${note.id}:${note.status}`)).toEqual([
    'a:completed',
    'b:failed',
    'c:killed',
    'd:undefined',
  ])
  expect(parsed[0]?.summary).toBe('ok')
  expect(TaskNotifications.parse('no notification here')).toEqual([])
})

test('output path is taken from the Bash model text', async () => {
  const text =
    'Command running in background with ID: b3t6. Output is being written to: /private/tmp/x/tasks/b3t6.output. You will be notified'
  expect(OutputSummary.outputPathFrom(text)).toBe('/private/tmp/x/tasks/b3t6.output')
  expect(OutputSummary.outputPathFrom('nothing')).toBe(undefined)
})

test('last line skips blanks, strips colors, summarizes transcript JSON', async () => {
  expect(OutputSummary.lastLine('first\n\u001b[32mgreen line\u001b[0m\n\n  \n')).toBe('green line')
  expect(OutputSummary.lastLine('')).toBe(undefined)
  const toolUse = JSON.stringify({ message: { content: [{ type: 'tool_use', name: 'Grep' }] } })
  expect(OutputSummary.lastLine(`x\n${toolUse}\n`)).toBe('→ Grep')
  const reply = JSON.stringify({ message: { content: [{ type: 'text', text: 'Found  it' }] } })
  expect(OutputSummary.lastLine(reply)).toBe('Found it')
  expect(OutputSummary.lastLine('a'.repeat(300))?.length).toBe(100)
})

test('health thresholds: exact boundaries count as the next level', async () => {
  const task = running({ lastChangeAt: 0 })
  expect(TaskList.healthOf(task, QUIET_MS - 1)).toBe('running')
  expect(TaskList.healthOf(task, QUIET_MS)).toBe('quiet')
  expect(TaskList.healthOf(task, STALL_MS)).toBe('stalled')
  expect(TaskList.healthOf({ ...task, status: 'failed' }, STALL_MS)).toBe('failed')
})

test('a finished task keeps its status against a late probe and is pruned later', async () => {
  const list = new TaskList([running()]).finish('b1', 'failed', 1000, 'exit 1')
  const merged = list.mergeProbed([running({ lastLine: 'late' })], 2000)
  expect(merged.tasks[0]?.status).toBe('failed')
  expect(list.finish('b1', 'completed', 3000).tasks[0]?.status).toBe('failed')
  expect(merged.pruned(1000 + KEEP_FINISHED_MS).tasks).toEqual([])
  expect(new TaskList([running()]).pruned(10 * KEEP_FINISHED_MS).tasks.length).toBe(1)
})

test('launch detection per tool, foreground calls ignored', async () => {
  expect(TaskLaunch.from('Bash', { command: 'ls' }, { stdout: 'x' }, '')).toBe(undefined)
  expect(TaskLaunch.from('Bash', { command: 'make', description: 'build' }, { backgroundTaskId: 'b9' }, '')?.label).toBe(
    'build',
  )
  expect(TaskLaunch.from('Agent', {}, { status: 'completed', agentId: 'a1' }, '')).toBe(undefined)
  expect(
    TaskLaunch.from('Agent', {}, { status: 'async_launched', agentId: 'a1', description: 'scan', outputFile: '/o' }, ''),
  ).toEqual({ id: 'a1', kind: 'agent', label: 'scan', outputPath: '/o' })
  expect(TaskLaunch.from('Workflow', {}, { taskId: 'w1', transcriptDir: '/d' }, '')?.watchDir).toBe('/d')
  expect(TaskLaunch.stoppedId('TaskStop', { task_id: 'b9' })).toBe('b9')
  expect(TaskLaunch.stoppedId('Bash', { task_id: 'b9' })).toBe(undefined)
})

test('file probe: unchanged file is no change, growth updates the pulse', async () => {
  const task = running({ lastChangeAt: 5000, lastSize: 10 })
  expect(TaskProbe.fileChanged(task, { kind: 'file', size: 10, mtimeMs: 4000 })).toBe(undefined)
  expect(TaskProbe.fileChanged(task, undefined)).toBe(undefined)
  const grown = TaskProbe.fileChanged(task, { kind: 'file', size: 20, mtimeMs: 9000 })
  expect(grown?.lastChangeAt).toBe(9000)
  expect(TaskProbe.agentStatus(task, [{ id: 'b1', status: 'completed' }], 7).status).toBe('completed')
  expect(TaskProbe.agentStatus(task, [{ id: 'b1', status: 'running' }], 7).status).toBe('running')
})

test('a background Bash call shows in the pane, a failure notification marks it', async ($, on) => {
  on('clock.now', () => ({ value: 1000 }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.status', () => ({ value: undefined }))
  on('ui.log', () => ({ value: undefined }))
  on('ui.toast', () => ({ value: undefined }))
  on('ui.notify', () => ({ value: { isSent: true, channel: 'terminal_bell' } }))
  on('session.id', () => ({ value: 'session-1' }))
  const snapshots: string[] = []
  on('fs.write', (_, e) => {
    snapshots.push(e.path)
    return { value: undefined }
  })
  on('tool.call', () => ({
    result: { stdout: '', stderr: '', interrupted: false, backgroundTaskId: 'b1' },
    text: 'Command running in background with ID: b1. Output is being written to: /tmp/t/tasks/b1.output.',
  }))

  await $.tool.call({ tool: 'Bash', command: 'sleep 999', description: 'Долгий сон' })

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Долгий сон/ }))?.text).toBe('▶ Долгий сон')
  await ui.unmount()

  await $.session.append({
    door: 'delivery',
    origin: { kind: 'task-notification' },
    uuid: 'u1',
    message: {
      type: 'user',
      content: [
        {
          type: 'text',
          text: '<task-notification><task-id>b1</task-id><status>failed</status><summary>exit code 1</summary></task-notification>',
        },
      ],
    },
  })

  const after = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await after.find({ type: 'Text', text: /Долгий сон/ }))?.text).toBe('✗ Долгий сон')
  expect((await after.find({ type: 'Text', text: /exit code 1/ }))?.text).toMatch(/failed/)
  await after.unmount()
  expect(snapshots).toEqual(['/tmp/bg-watch/session-1.json', '/tmp/bg-watch/session-1.json'])
})

test('an empty session shows the placeholder', async ($, on) => {
  on('clock.now', () => ({ value: 1000 }))
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text' }))?.text).toBe('Фоновых задач нет.')
  await ui.unmount()
})
