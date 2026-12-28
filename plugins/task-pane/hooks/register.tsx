import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import { Nudge, STATUSES, StatemProbe, TaskPlan, elapsed, questionRefusal, restart, timerColor } from './logic'
import { textsFor } from './texts'

const PANE = 'task-pane'
const TITLE = 'Plan'
let texts = textsFor(undefined) // set by register from the plugin's option
const TOOL = 'task_plan'
const TOOL_NAME = `mcp__task-pane__${TOOL}`

// Change a tag when the stored value's fields change: it declines what an earlier version stored.
const stepsAtom = atom({ plugin: 'task-pane', key: 'steps' } as const, [], { shape: 'steps-1' })
const statemAtom = atom({ plugin: 'task-pane', key: 'statem' } as const, null, { shape: 'statem-1' })
const trackerAtom = atom({ plugin: 'task-pane', key: 'tracker' } as const, Nudge.initial(), { shape: 'tracker-2' })
const clockAtom = atom({ plugin: 'task-pane', key: 'clock' } as const, { step: null, startedAt: null, tick: 0 }, { shape: 'clock-1' })
// The status line last written: the same text is not written again (a rewrite moves the line among the others).
const shownAtom = atom({ plugin: 'task-pane', key: 'shown' } as const, '', { shape: 'shown-1' })
// The time is shown in minutes: the pane and the status line are redrawn once a minute, not every second.
const TICK_MS = 60_000

const DESCRIPTION =
  "Keeps the step list of the current task in the user's side pane, which shows what is left and the step under way. " +
  'Call it at the start of any task with three or more steps (after a plan is approved: with that plan\'s steps), ' +
  'and again whenever a step starts, finishes, gets blocked, or the plan changes. Always send the whole list. ' +
  'At most one step is in_progress. Titles are short (under 80 characters), in the language you speak with the user. ' +
  'An empty list clears the pane. The list is the table of contents of your work: every move is a step, added as ' +
  'soon as it is known; a wait (a check, a background job) is a step of its own, in progress while you wait. ' +
  'The timer shows how long the step under way has run. Before asking the person (AskUserQuestion), mark the step ' +
  'under way done, or blocked with a note: a question with a step in progress is refused.'

const SCHEMA = {
  type: 'object',
  properties: {
    steps: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          title: { type: 'string', description: 'What the step does, short' },
          status: { type: 'string', enum: [...STATUSES] },
          note: { type: 'string', description: 'Optional: why it is blocked or skipped' },
        },
        required: ['title', 'status'],
      },
    },
  },
  required: ['steps'],
}

const ICONS = { in_progress: '▶', pending: '○', blocked: '⏸', done: '✓', skipped: '–' } as const

const runningMs = async ($: EngineInterface) => {
  const clock = await read($, clockAtom)
  return clock.startedAt === null ? undefined : (await $.clock.now()) - clock.startedAt
}

const since = async ($: EngineInterface) => {
  const ms = await runningMs($)
  return ms === undefined ? undefined : elapsed(ms, texts)
}

const showStatus = async ($: EngineInterface) => {
  const text = new TaskPlan(await read($, stepsAtom)).statusLine(await since($))
  // Decided in one update: two events at once do not both write the same line.
  let isNew = false
  await update($, shownAtom, shown => {
    isNew = (text ?? '') !== shown
    return text ?? ''
  })
  if (isNew) $.ui.status(text)
}

// Each whole minute of the step under way, counted from its start: a tick the pane reads redraws it, the status line
// shows the time. A tick of a step no longer under way ends its chain.
const tickFrom = async ($: EngineInterface) => {
  const { startedAt } = await read($, clockAtom)
  if (startedAt === null) return
  const delay = TICK_MS - (((await $.clock.now()) - startedAt) % TICK_MS)
  $.clock.after(delay, () => {
    void (async () => {
      if ((await read($, clockAtom)).startedAt !== startedAt) return
      await update($, clockAtom, clock => ({ ...clock, tick: clock.tick + 1 }))
      await showStatus($)
      await tickFrom($)
    })().catch(error => $.ui.log(`task-pane: tick failed: ${String(error)}`, { to: 'debug' }))
  })
}

export const register: Register = (on, options) => {
  texts = textsFor(options?.language)
  // Questions open right now: the call of AskUserQuestion lasts until the person answers.
  let asking = 0
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: PANE, description: 'Show the steps of the current task in a side pane' })
    await $.tool.register({ name: TOOL, description: DESCRIPTION, inputSchema: SCHEMA, isDeferred: false })
    const restored = new TaskPlan(await read($, stepsAtom))
    // A step stored before the clock existed (or by a session that ended): its time counts from now.
    const now = await $.clock.now()
    await update($, clockAtom, clock => restart(clock, restored.currentKey, now))
    if (!restored.isEmpty) {
      await showStatus($)
      void $.ui.open({ id: PANE, title: TITLE })
    }
    await tickFrom($)
    return next(e)
  })

  on('command.run', { command: PANE }, async $ => {
    await $.ui.open({ id: PANE, title: TITLE })
    return { text: texts.opened }
  }).catch(($, e, next) => next(e))

  on('tool.call', { tool: TOOL_NAME }, async ($, e) => {
    // The pane shows the main agent's list: a subagent's would replace it and restart the count of its calls.
    if ((e as { agentId?: string }).agentId !== undefined) {
      return { deny: 'task_plan: the list belongs to the main agent; work without it and report your result' }
    }
    const parsed = TaskPlan.parse(e)
    if ('error' in parsed) return { deny: `task_plan: ${parsed.error}` }
    const plan = parsed.plan
    // While the person answers no step goes under way, even from a background agent: no timer runs meanwhile.
    if (asking > 0 && plan.current !== undefined) {
      return { deny: `task_plan: the person is answering a question; put "${plan.current.title}" in progress after the answer` }
    }
    const before = new TaskPlan(await read($, stepsAtom))
    await update($, stepsAtom, () => plan.steps.slice())
    const now = await $.clock.now()
    // A step that starts now gets its own minute ticks, from the one call whose update started it.
    let isStarted = false
    await update($, clockAtom, clock => {
      const next = restart(clock, plan.currentKey, now)
      isStarted = next.startedAt !== null && next.startedAt !== clock.startedAt
      return next
    })
    if (isStarted) await tickFrom($)
    // The same list sent again changes nothing, so the count of calls without a change goes on.
    if (!plan.sameAs(before)) await update($, trackerAtom, () => Nudge.initial())
    // A cleared list ends the task: the next one may run without StateM.
    if (plan.isEmpty) await update($, statemAtom, () => null)
    await showStatus($)
    // Opened by itself once per list: a pane the person closed stays closed while steps are ticked.
    if (before.isEmpty && !plan.isEmpty) void $.ui.open({ id: PANE, title: TITLE })
    return { result: plan.describe() }
  })

  on('tool.call', async ($, e, next) => {
    // While the person answers no row is under way and no timer runs: the agent closes the row before asking.
    if (e.tool === 'AskUserQuestion') {
      const refusal = questionRefusal(new TaskPlan(await read($, stepsAtom)))
      if (refusal !== undefined) return { deny: refusal }
    }
    const question = e.tool === 'AskUserQuestion'
    if (question) asking++
    let ran: Awaited<ReturnType<typeof next>>
    try {
      ran = await next(e)
    } finally {
      if (question) asking--
    }
    if (e.tool === TOOL_NAME) return ran
    try {
      const command = e.tool === 'Bash' || e.tool === 'PowerShell' ? String((e as unknown as { command?: unknown }).command ?? '') : undefined
      const answered = ran.deny === undefined && !ran.isError
      if (command !== undefined && answered) {
        const run = StatemProbe.from(command, ran.text ?? '')
        if (run) await update($, statemAtom, () => run)
      }
      // A subagent's or a teammate's calls are not the main loop's work: they neither count nor remind.
      if ((e as { agentId?: string }).agentId !== undefined) return ran
      const plan = new TaskPlan(await read($, stepsAtom))
      // An approved plan: ExitPlanMode answered (a hook earlier in line may take the attachment that says so).
      const exited = e.tool === 'ExitPlanMode' && answered
      // Counted, judged and reset in one update: calls that end together send one reminder, not one each.
      let reminder: string | undefined
      await update($, trackerAtom, tracker => {
        const counted = {
          sinceUpdate: tracker.sinceUpdate + 1,
          planExited: tracker.planExited || exited,
          worked: tracker.worked || (ran.deny === undefined && Nudge.worked(e.tool, command, !answered, ran.text ?? '')),
        }
        reminder = ran.deny === undefined ? Nudge.due(counted, plan, answered ? command : undefined) : undefined
        return reminder === undefined ? counted : Nudge.initial()
      })
      if (reminder === undefined || ran.deny !== undefined) return ran
      $.ui.log(`task-pane: reminded after ${e.tool}`, { to: 'debug' })
      return { ...ran, context: [...(ran.context ?? []), reminder] }
    } catch (error) {
      $.ui.log(`task-pane: tool.call ${e.tool} failed: ${String(error)}`, { to: 'debug' })
      return ran
    }
  }).catch(($, e, next) => next(e))

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const plan = new TaskPlan(await read($, stepsAtom))
    const run = await read($, statemAtom)
    await read($, clockAtom)  // read while drawing: each tick redraws the pane
    const ms = await runningMs($)
    const time = ms === undefined ? undefined : elapsed(ms, texts)

    return (
      <Box flexDirection="column">
        {run && <Text color="suggestion" wrap="truncate-end">{`◆ statem ${run.runId}: ${run.node}`}</Text>}
        {plan.isEmpty && <Text dimColor>{texts.empty}</Text>}
        {/* the list as the agent sent it, a table of contents: finished rows stay, dimmed and struck through */}
        {plan.steps.map(step => (
          <Box flexDirection="column">
            <Box flexDirection="row">
            <Box flexShrink={1}>
            <Text
              bold={step.status === 'in_progress'}
              dimColor={step.status === 'done' || step.status === 'skipped'}
              strikethrough={step.status === 'done' || step.status === 'skipped'}
              color={step.status === 'in_progress' ? 'success' : step.status === 'blocked' ? 'warning' : undefined}
              wrap="truncate-end"
            >
              {`${ICONS[step.status as keyof typeof ICONS]} ${step.title}`}
            </Text>
            </Box>
            {/* the time keeps its own place: a long title is cut, never the time */}
            {step.status === 'in_progress' && time && ms !== undefined
              && <Box flexShrink={0}><Text color={timerColor(ms)} bold>{`  ${time}`}</Text></Box>}
            </Box>
            {step.note && <Text dimColor wrap="truncate-end">{`  ${step.note}`}</Text>}
          </Box>
        ))}
        {!plan.isEmpty && <Text dimColor>{`✓ ${plan.progress}`}</Text>}
      </Box>
    )
  })
}
