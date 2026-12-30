import { expect, mock, test } from 'claude-code/testing'

import { Nudge, REMIND_AFTER, ShellWords, StatemProbe, TaskPlan, elapsed, restart, timerColor } from '../hooks/logic'
import { TEXTS } from '../hooks/texts'

const TOOL = 'mcp__task-pane__task_plan'
// The time cell of the step under way: <1m, 12m, 1h 05m.
const TIME = /^ {2}(<1|\d+)/
const PANE = {
  plugin: 'task-pane',
  component: 'Pane',
  requestId: 'task-pane',
  props: {
    title: 'Plan',
    isFocused: false,
    bodyColumns: 60,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 20 },
    view: {},
  },
} as const

const STEPS = [
  { title: 'Write the mod', status: 'done' },
  { title: 'Test it', status: 'in_progress' },
  { title: 'Publish', status: 'pending' },
  { title: 'Ask for access', status: 'blocked', note: 'waiting for the owner' },
]

const engine = (on: Parameters<Parameters<typeof test>[1]>[1], opened?: () => void, statuses?: (string | undefined)[]) => {
  on('command.register', () => ({ value: { command: 'task-pane' } }))
  on('tool.register', () => ({ value: { tool: TOOL } }))
  on('ui.open', () => {
    opened?.()
    return { value: { isPlaced: true } }
  })
  on('ui.status', (_, e) => {
    statuses?.push((e as { text?: string }).text)
    return { value: undefined }
  })
  on('ui.log', () => ({ value: undefined }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  return mock.clock(on, { now: 0 })
}

test('task_plan input: titles, statuses and one step in progress', async () => {
  expect('plan' in TaskPlan.parse({ steps: STEPS })).toBe(true)
  expect(TaskPlan.parse({ steps: [{ title: ' ', status: 'pending' }] })).toEqual({ error: 'step 1 has no title' })
  expect('error' in TaskPlan.parse({ steps: [{ title: 'a', status: 'started' }] })).toBe(true)
  expect('error' in TaskPlan.parse({ steps: 'a' })).toBe(true)
  const twice = TaskPlan.parse({ steps: [{ title: 'a', status: 'in_progress' }, { title: 'b', status: 'in_progress' }] })
  expect(twice).toEqual({ error: 'at most one step can be in_progress' })
  const plan = (TaskPlan.parse({ steps: STEPS }) as { plan: TaskPlan }).plan
  expect(plan.progress).toBe('1/4')
  expect(plan.statusLine()).toBe('▶ Test it · 1/4')
  expect(new TaskPlan([]).statusLine()).toBe(undefined)
})

test('shell words: quotes, comments, here-documents, assignments and paths', async () => {
  expect(ShellWords.commands("A=1 /usr/bin/git -C x commit -m 'a; b' && echo \"c|d\" # git push")).toEqual([
    ['git', '-C', 'x', 'commit', '-m', 'a; b'],
    ['echo', 'c|d'],
  ])
  expect(ShellWords.commands("cat > f <<'EOF'\ngit push\nEOF\nls")).toEqual([['cat', '>', 'f', '<<EOF'], ['ls']])
  expect(Nudge.commits('rg "git commit" README.md')).toBe(false)
  expect(Nudge.commits('git -c commit.gpgsign=false commit -m x')).toBe(true)
  expect(Nudge.commits('git push')).toBe(false)
  expect(Nudge.milestone('cd repo && gh -R o/r pr merge 5 --squash')).toBe(true)
  expect(Nudge.milestone('gh pr view 5')).toBe(false)
  expect(Nudge.milestone('cat x.json # statem goto a --run-id r')).toBe(false)
  expect(Nudge.commits("cat <<END-TEXT\ngit commit\nEND-TEXT")).toBe(false)
  expect(Nudge.commits('if git commit -m done; then echo ok; fi')).toBe(true)
  expect(Nudge.commits('env GIT_TERMINAL_PROMPT=0 git commit -m x')).toBe(true)
  expect(Nudge.commits('command git commit -m x')).toBe(true)
  // PowerShell: the program with .exe or a Windows path, the result kept in a variable, a script block.
  expect(Nudge.commits('git.exe commit -m x')).toBe(true)
  expect(Nudge.commits("& 'C:\\Program Files\\Git\\cmd\\git.exe' commit -m x")).toBe(true)
  expect(Nudge.commits('$out = git commit -m x')).toBe(true)
  expect(Nudge.milestone('$r.Url=gh pr create --fill')).toBe(true)
  expect(Nudge.milestone('& "C:\\Program Files\\GitHub CLI\\gh.exe" pr create --fill')).toBe(true)
  expect(Nudge.commits('if ($?) { git commit -m x }')).toBe(true)
  expect(Nudge.commits('if ($?) {git commit -m x}')).toBe(true)
  for (const line of ['if ($d) { a } else { git commit -m x }', 'if ($d) {a} else{git commit -m x}',
    'try { git commit -m x } catch { b }', 'try { a } catch { git commit -m x }', 'try { a } finally { git commit -m x }',
    'do { git commit -m x } while ($d)', 'if a; then { git commit -m x; }; fi']) {
    expect([line, Nudge.commits(line)]).toEqual([line, true])
  }
  expect(Nudge.milestone('if ($d) { a } else { gh pr create --fill }')).toBe(true)
  expect(StatemProbe.from('if ($d) { a } else { statem goto done --run-id r }', '{"current": "done"}')).toEqual({ runId: 'r', node: 'done' })
  expect(ShellWords.commands('echo else {a,b} try { git commit }')).toEqual([['echo', 'else', '{a,b}', 'try', '{', 'git', 'commit', '}']])
  expect(ShellWords.commands('echo "a \\"b\\"" ${x} {a,b}')).toEqual([['echo', 'a "b"', '${x}', '{a,b}']])
  expect(Nudge.commits("$out = 'git commit'")).toBe(false)
  expect(Nudge.commits('git \\\n  commit')).toBe(true)
  // A commit or a push is no milestone; a StateM step and a PR publication are.
  expect(Nudge.milestone('git commit -m x')).toBe(false)
  expect(Nudge.milestone('git push')).toBe(false)
  expect(Nudge.milestone('python3 ~/.claude/hooks/review_evidence.py publish --tests "make test"')).toBe(true)
  expect(Nudge.milestone('python3 C:\\Users\\a\\.claude\\hooks\\review_evidence.py merge 5')).toBe(true)
  expect(Nudge.milestone('python3 ~/.claude/hooks/review_evidence.py test -- make test')).toBe(false)
  // Work is a file edit or a commit.
  expect(Nudge.worked('Edit')).toBe(true)
  expect(Nudge.worked('Read')).toBe(false)
  expect(Nudge.worked('Bash', 'git commit -qm x')).toBe(true)
  expect(Nudge.worked('Bash', 'rg x')).toBe(false)
  expect(Nudge.worked('Bash', 'git commit -m x', true, '[main (root-commit) abc1234] x')).toBe(true)
  expect(Nudge.worked('Bash', 'git commit -m x', true, '[main abc123] x')).toBe(true)
  expect(Nudge.worked('Bash', 'git commit -m x', true, '[detached HEAD abc1234] x')).toBe(true)
  expect(Nudge.worked('Bash', 'make lint', true, '[main abc1234] x')).toBe(false)
})

test('a title is cut by characters, never inside one', async () => {
  const title = `${'a'.repeat(119)}😀b`
  const plan = (TaskPlan.parse({ steps: [{ title, status: 'pending' }] }) as { plan: TaskPlan }).plan
  expect(plan.steps[0]!.title).toBe(`${'a'.repeat(119)}😀`)
})

test('the StateM node comes from the command and what it printed', async () => {
  const json = '{\n  "current": "verify",\n  "run_id": "task-pane"\n}'
  expect(StatemProbe.from('statem goto verify --run-id task-pane --yes --json', json)).toEqual({ runId: 'task-pane', node: 'verify' })
  expect(StatemProbe.from('statem goto execute --run-id r1 --yes --json | jq -r .current', 'execute\n')).toEqual({
    runId: 'r1',
    node: 'execute',
  })
  expect(StatemProbe.from('statem goto x --run-id "build one" --json', '{"current": "x", "run_id": "build-one"}')).toEqual({
    runId: 'build-one',
    node: 'x',
  })
  expect(StatemProbe.from('statem cur --run-id r --json | jq -r .current', 'review.code\n')).toEqual({ runId: 'r', node: 'review.code' })
  expect(StatemProbe.from('cat f.json # statem cur --run-id old', json)).toBe(undefined)
  const twice = '{"current": "plan", "run_id": "r"}\n{"current": "verify", "run_id": "r"}'
  expect(StatemProbe.from('statem cur --run-id r --json && statem goto verify --run-id r --json', twice)?.node).toBe('verify')
  expect(StatemProbe.from('statem start s.yaml --run-id r --json', '{"current": "\\u043f\\u0440\\u043e", "run_id": "r"}')?.node).toBe('про')
  expect(StatemProbe.from('statem cur --run-id r --json | jq -r .current', 'проверка\n')?.node).toBe('проверка')
  expect(StatemProbe.from('statem cur --run-id missing --json | jq -r .current', 'null\n')).toBe(undefined)
  expect(StatemProbe.from('echo statem', json)).toBe(undefined)
  expect(StatemProbe.from('if ($ok) {statem goto verify --json}', json)).toEqual({ runId: 'task-pane', node: 'verify' })
  expect(StatemProbe.from('$run = statem goto verify --json; $run', json)).toEqual({ runId: 'task-pane', node: 'verify' })
  // Without --run-id the run is the one StateM printed.
  expect(StatemProbe.from('statem cur --json', json)).toEqual({ runId: 'task-pane', node: 'verify' })
  expect(StatemProbe.from('statem cur --json', '{"current": "verify"}')).toBe(undefined)
})

test('reminders: after a milestone, after many calls with work, after plan mode; none without open steps', async () => {
  const plan = (TaskPlan.parse({ steps: STEPS }) as { plan: TaskPlan }).plan
  const fresh = Nudge.initial()
  expect(Nudge.due(fresh, plan, 'ls')).toBe(undefined)
  expect(Nudge.due(fresh, plan, 'git commit -qm x')).toBe(undefined)
  expect(Nudge.due(fresh, plan, 'statem goto build --run-id r')).toMatch(/in progress: "Test it"; next: "Publish"/)
  expect(Nudge.due(fresh, plan, 'gh pr create --fill')).toMatch(/call task_plan/)
  // Many calls without an edit or a commit since the last update: reading and waiting need no new list.
  expect(Nudge.due({ ...fresh, sinceUpdate: REMIND_AFTER }, plan)).toBe(undefined)
  expect(Nudge.due({ ...fresh, sinceUpdate: REMIND_AFTER, worked: true }, plan)).toMatch(/15 tool calls/)
  expect(Nudge.due({ ...fresh, sinceUpdate: REMIND_AFTER }, new TaskPlan([]))).toBe(undefined)
  expect(Nudge.due({ ...fresh, planExited: true }, new TaskPlan([]))).toMatch(/approved plan/)
  // Words in a here-document or in quotes are text, not commands.
  expect(Nudge.due(fresh, plan, "cat > req.md <<'EOF'\n- after git commit and statem goto\nEOF\nls")).toBe(undefined)
  expect(Nudge.due(fresh, plan, 'echo "run git push later"')).toBe(undefined)
  expect(Nudge.due(fresh, plan, "cat > m <<'EOF'\ntext\nEOF\nstatem goto build")).toMatch(/just ran/)
  const finished = new TaskPlan([{ title: 'a', status: 'done' }])
  expect(Nudge.due({ ...fresh, sinceUpdate: 99 }, finished, 'git push')).toBe(undefined)
})

test('the pane shows the steps left, the run, and a reminder reaches Claude', async ($, on) => {
  engine(on)
  const results: { context?: readonly string[] }[] = []
  on('tool.call', (_, e) => ({
    result: { stdout: '', stderr: '', interrupted: false },
    text: String((e as { command?: string }).command).startsWith('statem') ? '{"current": "review"}' : 'ok',
  }))

  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const stored = await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  expect(String((stored as { result?: unknown }).result)).toMatch(/Stored, 1\/4 done/)

  await $.tool.call({ tool: 'Bash', command: 'statem goto review --run-id task-pane --yes --json' } as never)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /statem/ }))?.text).toBe('◆ statem task-pane: review')
  expect((await ui.find({ type: 'Text', text: /Test it/ }))?.text).toBe('▶ Test it')
  expect((await ui.find({ type: 'Text', text: TIME }))?.text).toBe('  <1m')
  expect((await ui.find({ type: 'Text', text: /Ask for access/ }))?.text).toBe('⏸ Ask for access')
  expect((await ui.find({ type: 'Text', text: /owner/ }))?.text).toBe('  waiting for the owner')
  expect((await ui.find({ type: 'Text', text: /^✓ \d/ }))?.text).toBe('✓ 1/4')
  const finished = (await ui.find({ type: 'Text', text: /Write the mod/ })) as { text?: string; props?: Record<string, unknown> }
  expect(finished.text).toBe('✓ Write the mod')
  expect(finished.props?.dimColor).toBe(true)
  expect(finished.props?.strikethrough).toBe(true)
  expect((await ui.find({ type: 'Text', text: /Test it/ }) as { props?: Record<string, unknown> }).props?.strikethrough).toBe(false)
  await ui.unmount()

  const reminded = () => results.filter(result => (result.context ?? []).some(text => /task_plan/.test(text))).length
  for (let index = 0; index < REMIND_AFTER; index++) {
    results.push((await $.tool.call({ tool: 'Bash', command: 'ls' } as never)) as never)
  }
  expect(reminded()).toBe(0)
  // A commit is work, not a milestone: the list may be stale now, after the calls before it.
  results.push((await $.tool.call({ tool: 'PowerShell', command: 'git commit -qm step' } as never)) as never)
  expect(reminded()).toBe(1)
  expect((results.at(-1)?.context ?? []).join(' ')).toMatch(/has not changed for 16 tool calls/)

  const step = (await $.tool.call({ tool: 'Bash', command: 'statem goto publish --run-id task-pane' } as never)) as never as {
    context?: readonly string[]
  }
  expect((step.context ?? []).join(' ')).toMatch(/A StateM step or a PR publication just ran/)

  // A subagent's calls neither remind nor count for the main list.
  for (let index = 0; index < REMIND_AFTER + 5; index++) {
    const tool = index ? { tool: 'Bash', command: 'statem goto x' } : { tool: 'Edit', file_path: '/a', old_string: 'a', new_string: 'b' }
    results.push((await $.tool.call({ ...tool, agentId: 'helper' } as never)) as never)
  }
  results.push((await $.tool.call({ tool: 'Edit', file_path: '/a', old_string: 'a', new_string: 'b' } as never)) as never)
  expect(reminded()).toBe(1)

  const refused = await $.tool.call({ tool: TOOL, steps: [{ title: '', status: 'done' }] } as never)
  expect(String((refused as { deny?: string }).deny)).toMatch(/no title/)
})

test("a subagent's list neither replaces the main one nor restarts its count", async ($, on) => {
  engine(on)
  on('tool.call', () => ({ result: {}, text: 'ok' }))
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  const edit = { tool: 'Edit', file_path: '/a', old_string: 'a', new_string: 'b' }
  for (let index = 0; index < REMIND_AFTER - 1; index++) await $.tool.call(edit as never)
  const theirs = { tool: TOOL, steps: [{ title: 'Read the logs', status: 'in_progress' }], agentId: 'helper' }
  expect(String((await $.tool.call(theirs as never) as { deny?: string }).deny)).toMatch(/belongs to the main agent/)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Test it/ }))?.text).toBe('▶ Test it')
  expect(await ui.find({ type: 'Text', text: /Read the logs/ })).toBeFalsy()
  await ui.unmount()
  const last = (await $.tool.call(edit as never)) as { context?: readonly string[] }
  expect((last.context ?? []).join(' ')).toMatch(/has not changed for 15 tool calls/)
})

test('a commit counts as work even when the rest of its line fails', async ($, on) => {
  engine(on)
  on('tool.call', (_, e) => String((e as { command?: string }).command).includes('commit')
    ? { result: {}, isError: true, text: '[feature abc1234] step\nfatal: failed to push' }
    : { result: {}, text: 'ok' })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  await $.tool.call({ tool: 'Bash', command: 'git commit -m step && git push' } as never)
  const contexts: string[] = []
  for (let index = 1; index < REMIND_AFTER; index++) {
    contexts.push(...(((await $.tool.call({ tool: 'Bash', command: 'ls' } as never)) as never as { context?: readonly string[] }).context ?? []))
  }
  expect(contexts.join(' ')).toMatch(/has not changed for 15 tool calls/)
})

test('a failed edit and a commit that was not made are not work', async ($, on) => {
  engine(on)
  let failure = ''
  on('tool.call', (_, e) => e.tool === 'Edit' || String((e as { command?: string }).command).includes('commit')
    ? { result: {}, isError: true, text: failure }
    : { result: {}, text: 'ok' })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  for (const [call, text] of [
    [{ tool: 'Edit', file_path: '/a.py' }, 'String to replace not found in file.'],
    [{ tool: 'Bash', command: 'make test && git commit -m step' }, '[test] 3 failed\nmake: *** [test] Error 1'],
    [{ tool: 'Bash', command: 'git commit -m step' }, 'On branch main\nnothing to commit, working tree clean'],
  ] as const) {
    failure = text
    await $.tool.call({ tool: TOOL, steps: [] } as never)
    await $.tool.call({ tool: TOOL, steps: STEPS } as never)
    const contexts: string[] = []
    for (const next of [call, ...Array.from({ length: REMIND_AFTER }, () => ({ tool: 'Bash', command: 'ls' }))]) {
      contexts.push(...(((await $.tool.call(next as never)) as never as { context?: readonly string[] }).context ?? []))
    }
    expect(contexts).toEqual([])
  }
})

test('finished rows stay in list order, dimmed and struck through', async ($, on) => {
  engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: [{ title: 'Pending first', status: 'pending' }, { title: 'Done second', status: 'done' },
    { title: 'Skipped third', status: 'skipped' }, { title: 'Running fourth', status: 'in_progress' }] } as never)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const rows = (await ui.findAll({ type: 'Text', text: /first|second|third|fourth/ })) as { text?: string; props?: Record<string, unknown> }[]
  await ui.unmount()
  expect(rows.map(row => row.text?.slice(2))).toEqual(['Pending first', 'Done second', 'Skipped third', 'Running fourth'])
  expect(rows.map(row => row.props?.strikethrough)).toEqual([false, true, true, false])
  expect(rows[2].text).toBe('– Skipped third')
})

test('the count: denied calls count, the same list again does not reset it, a cleared list drops the run', async ($, on) => {
  let opened = 0
  engine(on, () => opened++)
  on('tool.call', (_, e) =>
    String((e as { command?: string }).command).includes('forbidden')
      ? { deny: 'no' }
      : { result: {}, text: String((e as { command?: string }).command).startsWith('statem') ? '{"current": "verify"}' : 'ok' })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  await $.tool.call({ tool: 'Bash', command: 'statem cur --run-id r1 --json' } as never)
  await $.tool.call({ tool: 'Write', file_path: '/a', content: 'a' } as never)
  const contexts: string[] = []
  for (let index = 0; index < REMIND_AFTER - 3; index++) {
    const called = (await $.tool.call({ tool: 'Bash', command: index % 2 ? 'forbidden' : 'ls' } as never)) as never as {
      context?: readonly string[]
    }
    contexts.push(...(called.context ?? []))
  }
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  const last = (await $.tool.call({ tool: 'Bash', command: 'ls' } as never)) as never as { context?: readonly string[] }
  expect(contexts).toEqual([])
  expect((last.context ?? []).join(' ')).toMatch(/has not changed for 15 tool calls/)
  expect(opened).toBe(1)

  await $.tool.call({ tool: TOOL, steps: [] } as never)
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  expect(opened).toBe(2)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /statem/ })).toBe(undefined)
  await ui.unmount()
})

test('an approved plan asks Claude once for its steps', async ($, on) => {
  engine(on)
  on('tool.call', () => ({ result: {}, text: 'ok' }))
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const exited = (await $.tool.call({ tool: 'ExitPlanMode' } as never)) as never as { context?: readonly string[] }
  expect((exited.context ?? []).join(' ')).toMatch(/approved plan/)
  const after = (await $.tool.call({ tool: 'Bash', command: 'ls' } as never)) as never as { context?: readonly string[] }
  expect(after.context ?? []).toEqual([])
})

test('an empty session shows the placeholder', async ($, on) => {
  engine(on)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text' }))?.text).toBe('No steps yet.')
  await ui.unmount()
})

test('time of a step: its format, its start kept while the same step runs, a new step from zero', async () => {
  expect(elapsed(0, TEXTS.en)).toBe('<1m')
  expect(elapsed(59_999, TEXTS.en)).toBe('<1m')
  expect(elapsed(60_000, TEXTS.en)).toBe('1m')
  expect(elapsed(725_000, TEXTS.en)).toBe('12m')
  expect(elapsed(3_800_000, TEXTS.en)).toBe('1h 03m')
  expect(elapsed(3_800_000, TEXTS.ru)).toBe('1ч 03м')
  const started = restart({ step: null, startedAt: null, tick: 7 }, 'Test it', 1000)
  expect(started).toEqual({ step: 'Test it', startedAt: 1000, tick: 7 })
  expect(restart(started, 'Test it', 9000)).toBe(started)
  expect(restart(started, 'Publish', 9000)).toEqual({ step: 'Publish', startedAt: 9000, tick: 7 })
  expect(restart(started, null, 9000)).toEqual({ step: null, startedAt: null, tick: 7 })
  const plan = (TaskPlan.parse({ steps: STEPS }) as { plan: TaskPlan }).plan
  expect(plan.statusLine('12m')).toBe('▶ Test it · 12m · 1/4')
})

test('the arrow and the time do not blink; the time counts minutes, a new step starts from zero', async ($, on) => {
  const clock = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  const current = async () => {
    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    const title = (await ui.find({ type: 'Text', text: /Test it|Publish/ }))?.text
    const time = (await ui.find({ type: 'Text', text: TIME }))?.text
    await ui.unmount()
    return [title, time]
  }
  await clock.advance(62_000)
  expect(await current()).toEqual(['▶ Test it', '  1m'])
  await clock.advance(1000)
  expect(await current()).toEqual(['▶ Test it', '  1m'])
  // The same list again keeps the start; the next step starts from zero.
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  expect((await current())[1]).toBe('  1m')
  const next = [STEPS[0], { title: 'Test it', status: 'done' }, { title: 'Publish', status: 'in_progress' }]
  await $.tool.call({ tool: TOOL, steps: next } as never)
  expect((await current())[1]).toBe('  <1m')
  // Nothing under way: no time.
  await $.tool.call({ tool: TOOL, steps: [{ title: 'Publish', status: 'pending' }] } as never)
  await clock.advance(5000)
  expect(await current()).toEqual(['○ Publish', undefined])
})

test('an open pane shows each new minute without being opened again', async ($, on) => {
  const clock = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const seen: (string | undefined)[] = []
  for (let minute = 0; minute < 3; minute++) {
    seen.push((await ui.find({ type: 'Text', text: TIME }))?.text)
    await clock.advance(60_000)
  }
  await ui.unmount()
  expect(seen).toEqual(['  <1m', '  1m', '  2m'])
})

test('the status line is written when its text changes: once a minute at most while a step runs', async ($, on) => {
  const statuses: (string | undefined)[] = []
  const clock = engine(on, undefined, statuses)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  expect(statuses).toEqual(['▶ Test it · <1m · 1/4'])
  await clock.advance(59_000)
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  expect(statuses.length).toBe(1)
  await clock.advance(1000)
  expect(statuses).toEqual(['▶ Test it · <1m · 1/4', '▶ Test it · 1m · 1/4'])
  await clock.advance(30_000)
  expect(statuses.length).toBe(2)
})

test('the timer\'s colour by the time it shows', async () => {
  expect([119_999, 120_000, 299_999, 300_000, 899_999, 900_000].map(timerColor))
    .toEqual(['success', 'warning', 'warning', 'claude', 'claude', 'error'])
})

test('the timer shows the time of the step under way: turns do not restart it, a new step does', async ($, on) => {
  const clock = engine(on)
  on('turn.start', (_, e) => ({ turnId: (e as { turnId: string }).turnId }))
  on('turn.complete', (_, e) => ({ text: (e as { answer: string }).answer }))
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  const time = async () => {
    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    const text = (await ui.find({ type: 'Text', text: TIME }))?.text
    await ui.unmount()
    return text?.trim()
  }
  await clock.advance(70_000)
  await $.turn.start({ turnId: 't1' } as never)
  expect(await time()).toBe('1m')
  await clock.advance(60_000)
  await $.turn.complete({ answer: 'done', durationMs: 60_000, isAborted: false, reason: 'answer' } as never)
  expect(await time()).toBe('2m')
  await $.tool.call({ tool: TOOL, steps: [{ title: 'Write the mod', status: 'done' }, { title: 'Test it', status: 'done' },
    { title: 'Publish', status: 'in_progress' }] } as never)
  expect(await time()).toBe('<1m')
})

test('a later row with the same title starts its own time', async ($, on) => {
  const clock = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: [{ title: 'Wait', status: 'in_progress' }, { title: 'Work', status: 'pending' }] } as never)
  await clock.advance(70_000)
  await $.tool.call({ tool: TOOL, steps: [{ title: 'Add above', status: 'done' }, { title: 'Wait', status: 'in_progress' },
    { title: 'Work', status: 'pending' }] } as never)
  const time = async () => {
    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    const text = (await ui.find({ type: 'Text', text: TIME }))?.text
    await ui.unmount()
    return text?.trim()
  }
  expect(await time()).toBe('1m')
  await $.tool.call({ tool: TOOL, steps: [{ title: 'Wait', status: 'done' }, { title: 'Work', status: 'done' },
    { title: 'Wait', status: 'in_progress' }] } as never)
  expect(await time()).toBe('<1m')
})

test('while a question is open no step goes under way', async ($, on) => {
  engine(on)
  let during: { deny?: string } | undefined
  on('tool.call', async (_, e) => {
    if ((e as { tool: string }).tool === 'AskUserQuestion') {
      during = (await $.tool.call({ tool: TOOL, steps: [{ title: 'Background', status: 'in_progress' }] } as never)) as never
    }
    return { result: { answers: {} }, text: 'answered' }
  })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: [{ title: 'Asked', status: 'done' }] } as never)
  const asked = await $.tool.call({ tool: 'AskUserQuestion', questions: [] } as never)
  expect((asked as { deny?: string }).deny).toBe(undefined)
  expect(String(during?.deny)).toMatch(/the person is answering a question/)
  const after = await $.tool.call({ tool: TOOL, steps: [{ title: 'Background', status: 'in_progress' }] } as never)
  expect((after as { deny?: string }).deny).toBe(undefined)
})

test('a question waits until no step is under way', async ($, on) => {
  engine(on)
  on('tool.call', () => ({ result: { answers: {} }, text: 'answered' }))
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  const refused = await $.tool.call({ tool: 'AskUserQuestion', questions: [] } as never)
  expect(String((refused as { deny?: string }).deny)).toMatch(/task_plan first: the step "Test it" is in progress/)
  await $.tool.call({ tool: TOOL, steps: [{ title: 'Write the mod', status: 'done' }, { title: 'Test it', status: 'done' },
    { title: 'Publish', status: 'pending' }] } as never)
  const asked = await $.tool.call({ tool: 'AskUserQuestion', questions: [] } as never)
  expect((asked as { deny?: string }).deny).toBe(undefined)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: TIME })).toBe(undefined)
  await ui.unmount()
})

test('the tool asks for a step per move, a wait as a step, and no step under way during a question', async ($, on) => {
  let described = ''
  on('command.register', () => ({ value: { command: 'task-pane' } }))
  on('tool.register', (_, e) => {
    described = String((e as { description?: string }).description)
    return { value: { tool: TOOL } }
  })
  on('ui.status', () => ({ value: undefined }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  mock.clock(on, { now: 0 })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  expect(described).toMatch(/every move is a step/)
  expect(described).toMatch(/a wait .* is a step of its own/)
  expect(described).toMatch(/Before asking the person .* mark the step\s+under way done/)
})

test('in a narrow pane a long title is cut and the time stays', async ($, on) => {
  const clock = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const long = 'Wait for the Windows verification suite to finish'
  await $.tool.call({ tool: TOOL, steps: [{ title: long, status: 'in_progress' }] } as never)
  await clock.advance(3000)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal', props: { ...PANE.props, bodyColumns: 20 } })
  expect((await ui.find({ type: 'Text', text: TIME }))?.text).toBe('  <1m')
  await ui.unmount()
})

test('the minute counts from the start of the step, not of the session', async ($, on) => {
  const statuses: (string | undefined)[] = []
  const clock = engine(on, undefined, statuses)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.advance(1000)
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  await clock.advance(59_000)
  expect(statuses.at(-1)).toBe('▶ Test it · <1m · 1/4')
  await clock.advance(1000)
  expect(statuses.at(-1)).toBe('▶ Test it · 1m · 1/4')
  await clock.advance(60_000)
  expect(statuses.at(-1)).toBe('▶ Test it · 2m · 1/4')
})

test('the same list sent twice at once writes the status line once', async ($, on) => {
  const statuses: (string | undefined)[] = []
  engine(on, undefined, statuses)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await Promise.all([1, 2].map(() => $.tool.call({ tool: TOOL, steps: STEPS } as never)))
  expect(statuses).toEqual(['▶ Test it · <1m · 1/4'])
})

test('in the language of the option: Russian by the setup, English without one', { options: { language: 'ru' } }, async ($, on) => {
  const statuses: (string | undefined)[] = []
  engine(on, undefined, statuses)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const empty = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await empty.find({ type: 'Text' }))?.text).toBe('Шагов пока нет.')
  await empty.unmount()
  expect(await $.command.run({ command: 'task-pane', args: '' } as never)).toEqual({ text: 'Панель задачи открыта.' })
  await $.tool.call({ tool: TOOL, steps: STEPS } as never)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: TIME }))?.text).toBe('  <1м')
  await ui.unmount()
  expect(statuses).toEqual(['▶ Test it · <1м · 1/4'])
})
