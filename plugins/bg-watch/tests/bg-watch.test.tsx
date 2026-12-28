import { expect, test } from 'claude-code/testing'

import type { BgTask } from '../types'
import { KEEP_FINISHED_MS, OutputSummary, TaskLaunch, TaskList, TaskNotifications } from '../hooks/logic'
import { TEXTS } from '../hooks/texts'

const PANE = {
  plugin: 'bg-watch',
  component: 'Pane',
  requestId: 'bg-watch',
  props: {
    title: 'Background tasks',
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

test('a finished task keeps its status against a late notification and is pruned later', async () => {
  const list = new TaskList([running()]).finish('b1', 'failed', 1000, 'exit 1')
  expect(list.tasks[0]?.status).toBe('failed')
  expect(list.finish('b1', 'completed', 3000).tasks[0]?.status).toBe('failed')
  expect(list.pruned(1000 + KEEP_FINISHED_MS).tasks).toEqual([])
  expect(new TaskList([running()]).pruned(10 * KEEP_FINISHED_MS).tasks.length).toBe(1)
})

test('launch detection per tool, foreground calls ignored', async () => {
  expect(TaskLaunch.from('Bash', { command: 'ls' }, { stdout: 'x' }, '')).toBe(undefined)
  expect(TaskLaunch.from('Bash', { command: 'make', description: 'build' }, { backgroundTaskId: 'b9' }, '')?.label).toBe(
    'build',
  )
  expect(TaskLaunch.from('PowerShell', { command: 'make' }, { backgroundTaskId: 'p1' }, '')?.kind).toBe('shell')
  expect(TaskLaunch.from('Agent', {}, { status: 'completed', agentId: 'a1' }, '')).toBe(undefined)
  expect(
    TaskLaunch.from('Agent', {}, { status: 'async_launched', agentId: 'a1', description: 'scan', outputFile: '/o' }, ''),
  ).toEqual({ id: 'a1', kind: 'agent', label: 'scan', outputPath: '/o' })
  expect(TaskLaunch.from('Workflow', {}, { taskId: 'w1', transcriptDir: '/d' }, '')?.watchDir).toBe('/d')
  expect(TaskLaunch.stoppedId('TaskStop', { task_id: 'b9' })).toBe('b9')
  expect(TaskLaunch.stoppedId('Bash', { task_id: 'b9' })).toBe(undefined)
})

test('the status line: tasks under way and failed ones, nothing without them', async () => {
  expect(new TaskList([]).statusLine(TEXTS.en)).toBe(undefined)
  const list = new TaskList([running(), running({ id: 'b2' }), running({ id: 'b3', status: 'failed' }),
    running({ id: 'b4', status: 'completed' })])
  expect(list.statusLine(TEXTS.en)).toBe('bg ▶2 ✗1')
})

test('a background Bash call shows in the pane, a failure notification marks it; no timer polls it', async ($, on) => {
  on('clock.now', () => ({ value: 1000 }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  const statuses: (string | undefined)[] = []
  on('ui.status', (_, e) => {
    statuses.push((e as { text?: string }).text)
    return { value: undefined }
  })
  let timers = 0
  on('clock.every', () => {
    timers++
    return { value: undefined }
  })
  on('command.register', () => ({ value: { command: 'bg-tasks' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('ui.log', () => ({ value: undefined }))
  on('ui.toast', () => ({ value: undefined }))
  on('ui.notify', () => ({ value: { isSent: true, channel: 'terminal_bell' } }))
  let writes = 0
  on('fs.write', () => {
    writes++
    return { value: undefined }
  })
  on('tool.call', () => ({
    result: { stdout: '', stderr: '', interrupted: false, backgroundTaskId: 'b1' },
    text: 'Command running in background with ID: b1. Output is being written to: /tmp/t/tasks/b1.output.',
  }))

  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'Bash', command: 'sleep 999', description: 'long sleep' })
  await $.tool.call({ tool: 'Bash', command: 'sleep 999', description: 'long sleep' })
  expect(statuses).toEqual(['bg ▶1'])

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /long sleep/ }))?.text).toBe('▶ long sleep')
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
  expect((await after.find({ type: 'Text', text: /long sleep/ }))?.text).toBe('✗ long sleep')
  expect((await after.find({ type: 'Text', text: /exit code 1/ }))?.text).toMatch(/failed/)
  await after.unmount()
  expect(statuses).toEqual(['bg ▶1', 'bg ✗1'])
  expect(timers).toBe(0)
  expect(writes).toBe(0)
})

test('an empty session shows the placeholder', async ($, on) => {
  on('clock.now', () => ({ value: 1000 }))
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text' }))?.text).toBe('No background tasks.')
  await ui.unmount()
})

const events = (on: Parameters<Parameters<typeof test>[1]>[1], clock: { now: number }, isPlain = true) => {
  const seen = { statuses: [] as (string | undefined)[] }
  on('clock.now', () => ({ value: clock.now }))
  if (isPlain) {
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.toast', () => ({ value: undefined }))
    on('ui.notify', () => ({ value: { isSent: true, channel: 'terminal_bell' } }))
  }
  on('ui.status', (_, e) => {
    seen.statuses.push((e as { text?: string }).text)
    return { value: undefined }
  })
  on('ui.log', () => ({ value: undefined }))
  let id = 0
  on('tool.call', (_, e) => ({ result: (e as { tool: string }).tool !== 'TaskStop' ? { backgroundTaskId: `b${++id}` } : {} }))
  return seen
}

const shown = async ($: Parameters<Parameters<typeof test>[1]>[0]) => {
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const lines = (await ui.findAll({ type: 'Text', text: /^[▶✓✗■] / })).map(line => line.text)
  await ui.unmount()
  return lines
}

const notice = (id: string, status: string) => ({
  door: 'delivery',
  origin: { kind: 'task-notification' },
  uuid: `${id}-${status}`,
  message: { type: 'user', content: [{ type: 'text',
    text: `<task-notification><task-id>${id}</task-id><status>${status}</status></task-notification>` }] },
}) as never

test('a stop and a notification finish tasks of either shell; old finished tasks go with the next change', async ($, on) => {
  const clock = { now: 1000 }
  const seen = events(on, clock)
  await $.tool.call({ tool: 'Bash', command: 'sleep 1', description: 'one' })
  await $.tool.call({ tool: 'PowerShell', command: 'Start-Sleep 2', description: 'two' } as never)
  await $.tool.call({ tool: 'TaskStop', task_id: 'b1' } as never)
  expect(await shown($)).toEqual(['▶ two', '■ one'])
  clock.now += KEEP_FINISHED_MS + 1
  await $.session.append(notice('b2', 'completed'))
  expect(await shown($)).toEqual(['✓ two'])
  expect(seen.statuses.at(-1)).toBe(undefined)
})

test('launches at once: the status line counts both and is not written twice', async ($, on) => {
  const seen = events(on, { now: 1000 })
  await Promise.all([1, 2].map(() => $.tool.call({ tool: 'Bash', command: 'sleep 5', description: 'job' })))
  expect(seen.statuses).toEqual(['bg ▶1', 'bg ▶2'])
  await Promise.all([$.tool.call({ tool: 'TaskStop', task_id: 'b1' } as never), $.session.append(notice('b1', 'killed'))])
  expect(seen.statuses).toEqual(['bg ▶1', 'bg ▶2', 'bg ▶1'])
})

for (const [language, said] of [['ru', TEXTS.ru], ['en', TEXTS.en], ['de', TEXTS.en]] as const) {
  test(`every text in the language of the option: ${language}`, { options: { language } }, async ($, on) => {
    const clock = { now: 1000 }
    const seen = events(on, clock, false)
    const titles: unknown[] = []
    const alarms: unknown[] = []
    on('ui.open', (_, e) => {
      titles.push((e as { title?: string }).title)
      return { value: { isPlaced: true } }
    })
    on('ui.toast', (_, e) => {
      alarms.push(JSON.stringify(e).includes(said.failed))
      return { value: undefined }
    })
    on('ui.notify', (_, e) => {
      alarms.push(JSON.stringify(e).includes(said.failedNotice) && JSON.stringify(e).includes(said.title))
      return { value: { isSent: true, channel: 'terminal_bell' } }
    })
    const empty = await $.ui.mount({ ...PANE, surface: 'terminal' })
    expect((await empty.find({ type: 'Text' }))?.text).toBe(said.empty)
    await empty.unmount()
    expect(await $.command.run({ command: 'bg-tasks', args: '' } as never)).toEqual({ text: said.opened })
    await $.tool.call({ tool: 'Bash', command: 'sleep 1', description: 'one' })
    clock.now += 5000
    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    expect((await ui.find({ type: 'Text', text: /running/ }))?.text).toBe(`  shell · 5${said.seconds} · running`)
    await ui.unmount()
    await $.session.append(notice('b1', 'failed'))
    expect(titles).toEqual([said.title, said.title])
    expect(alarms).toEqual([true, true])
    expect(seen.statuses).toEqual([`${said.status} ▶1`, `${said.status} ✗1`])
    expect(TaskList.formatDuration(3_720_000, said)).toBe(`1${said.hours} 2${said.minutes}`)
  })
}
