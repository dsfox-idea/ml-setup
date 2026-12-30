import type { Clock, StatemRun, Step, StepStatus, Tracker } from '../types'
import type { Texts } from './texts'

export const STATUSES: readonly StepStatus[] = ['pending', 'in_progress', 'done', 'blocked', 'skipped']
// Tool calls without a change of the list before Claude is reminded of it, once a file was edited or a commit made.
export const REMIND_AFTER = 15
// Tools that edit files: work after which a step may have finished.
const EDIT_TOOLS = new Set(['Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'apply_patch'])
const MAX_TITLE = 120

type Loose = Record<string, unknown>

/** How long a step has run, in whole minutes: <1m, 12m, or 1h 05m from an hour on. */
export const elapsed = (ms: number, texts: Texts): string => {
  const minutes = Math.max(0, Math.floor(ms / 60_000))
  if (minutes < 1) return `<1${texts.minutes}`
  const hours = Math.floor(minutes / 60)
  return hours ? `${hours}${texts.hours} ${String(minutes % 60).padStart(2, '0')}${texts.minutes}` : `${minutes}${texts.minutes}`
}

/** The timer's colour by how long the step runs: green, then yellow from 2 minutes, orange from 5, red from 15. */
export const timerColor = (ms: number): string =>
  ms < 120_000 ? 'success' : ms < 300_000 ? 'warning' : ms < 900_000 ? 'claude' : 'error'

/** The clock after a new list: the same step under way keeps its start, another one starts now, none stops it. */
export const restart = (clock: Clock, step: string | null, now: number): Clock =>
  step === null ? { step: null, startedAt: null, tick: clock.tick }
    : step === clock.step && clock.startedAt !== null ? clock : { step, startedAt: now, tick: clock.tick }

/** Why a question to the person is refused: a step is still under way, and its timer would run through the answer. */
export const questionRefusal = (plan: TaskPlan): string | undefined => {
  const current = plan.current
  return current === undefined ? undefined
    : `task_plan first: the step "${current.title}" is in progress. Before asking the person, mark it done, or ` +
      'blocked with a note, so no timer runs while they answer; then ask again.'
}

/** The steps of the current task, as Claude last sent them through task_plan. */
export class TaskPlan {
  constructor(readonly steps: readonly Step[]) {}

  /** The task_plan input as a plan, or the reason it is refused. */
  static parse(input: unknown): { plan: TaskPlan } | { error: string } {
    const raw = (input as Loose | undefined)?.steps
    if (!Array.isArray(raw)) return { error: 'steps must be an array of {title, status, note?}' }
    const steps: Step[] = []
    for (const [index, item] of raw.entries()) {
      const entry = item as Loose
      const title = typeof entry?.title === 'string' ? entry.title.trim() : ''
      const status = entry?.status as StepStatus
      if (!title) return { error: `step ${index + 1} has no title` }
      if (!STATUSES.includes(status)) return { error: `step ${index + 1} has status ${String(status)}; one of ${STATUSES.join(', ')}` }
      const note = typeof entry.note === 'string' && entry.note.trim() ? entry.note.trim() : undefined
      // By code points: a cut must not split a character in two.
      steps.push({ title: Array.from(title).slice(0, MAX_TITLE).join(''), status, ...(note ? { note } : {}) })
    }
    if (steps.filter(step => step.status === 'in_progress').length > 1) {
      return { error: 'at most one step can be in_progress' }
    }
    return { plan: new TaskPlan(steps) }
  }

  /** Whether two lists hold the same steps: sending the same list again is no update. */
  sameAs(other: TaskPlan): boolean {
    return JSON.stringify(this.steps) === JSON.stringify(other.steps)
  }

  get isEmpty(): boolean {
    return this.steps.length === 0
  }

  get current(): Step | undefined {
    return this.steps.find(step => step.status === 'in_progress')
  }

  /** The step under way as the clock knows it: its title and which row of that title it is, so a later row with the
   * same title starts its own time, while rows added above it leave the time alone. */
  get currentKey(): string | null {
    const index = this.steps.findIndex(step => step.status === 'in_progress')
    if (index < 0) return null
    const title = this.steps[index].title
    const occurrence = this.steps.slice(0, index).filter(step => step.title === title).length
    return occurrence ? `${title} #${occurrence + 1}` : title
  }

  get open(): Step[] {
    return this.steps.filter(step => step.status === 'pending' || step.status === 'in_progress' || step.status === 'blocked')
  }

  get finished(): number {
    return this.steps.filter(step => step.status === 'done' || step.status === 'skipped').length
  }

  get progress(): string {
    return `${this.finished}/${this.steps.length}`
  }

  /** One line for the status bar: the step under way, how long it runs, and the count; nothing without steps. */
  statusLine(time?: string): string | undefined {
    if (this.isEmpty) return undefined
    const current = this.current ?? this.open[0]
    const running = this.current && time ? ` · ${time}` : ''
    return current ? `▶ ${current.title}${running} · ${this.progress}` : `✓ ${this.progress}`
  }

  /** What task_plan answers: the list as stored. */
  describe(): string {
    if (this.isEmpty) return 'The step list is cleared.'
    const lines = this.steps.map((step, index) => `${index + 1}. [${step.status}] ${step.title}${step.note ? ` (${step.note})` : ''}`)
    return `Stored, ${this.progress} done:\n${lines.join('\n')}`
  }

  /** A reminder for Claude while steps are open. */
  reminder(cause: string): string {
    const current = this.current
    const next = this.open.find(step => step.status === 'pending')
    const parts = [`Task plan in the user's side pane: ${this.progress} done`]
    if (current) parts.push(`in progress: "${current.title}"`)
    if (next) parts.push(`next: "${next.title}"`)
    return `${parts.join('; ')}. ${cause} If a step has started or finished since the last update, call task_plan with the whole list now.`
  }
}

/** The simple commands a shell line runs, as words: quotes, comments and here-document bodies are not commands. */
export class ShellWords {
  // A delimiter is any word: `END-OF-TEXT` too.
  static readonly HEREDOC = /<<-?[ \t]*(['"]?)([^\s'"<>|;&()]+)\1[^\n]*\n[\s\S]*?\n[ \t]*\2[ \t]*(?=\n|$)/g
  // Words that run the next word, or the block after them, as the command: shell keywords and prefixes.
  static readonly LEADING = new Set(['if', 'then', 'elif', 'else', 'while', 'until', 'do', '!', 'time', 'env', 'command',
    'exec', 'nohup', 'builtin', 'try', 'catch', 'finally'])
  static readonly ASSIGNMENT = /^[A-Za-z_]\w*=/
  // PowerShell's `$out = git push`: the command after it runs. No bash line starts a command this way.
  static readonly VARIABLE = /(^|[;\n{}(])[ \t]*\$[\w:.]+[ \t]*\+?=(?!=)/g

  /** Each simple command's words, with leading variable assignments dropped and the program as its base name. */
  static commands(line: string): string[][] {
    const text = line.replace(ShellWords.HEREDOC, match => match.slice(0, match.indexOf('\n')))
      .replace(ShellWords.VARIABLE, '$1 ')
    const commands: string[][] = []
    let words: string[] = []
    let word = ''
    let started = false
    let blocks = 0
    // Nothing but such words so far (`else`): a brace opens a block here.
    const atStart = () => (started ? [...words, word] : words).every(item => ShellWords.LEADING.has(item))
    const endWord = () => {
      if (started) words.push(word)
      word = ''
      started = false
    }
    const endCommand = () => {
      endWord()
      const first = words.findIndex(item => !ShellWords.ASSIGNMENT.test(item) && !ShellWords.LEADING.has(item))
      const kept = first < 0 ? [] : words.slice(first)
      if (kept.length > 0) {
        kept[0] = (kept[0]!.split(/[\\/]/).pop() ?? kept[0]!).replace(/\.exe$/i, '')
        commands.push(kept)
      }
      words = []
    }
    for (let index = 0; index < text.length; index++) {
      const char = text[index]!
      if (char === "'") {
        const close = text.indexOf("'", index + 1)
        word += text.slice(index + 1, close < 0 ? text.length : close)
        started = true
        index = close < 0 ? text.length : close
      } else if (char === '"') {
        let close = index + 1
        while (close < text.length && text[close] !== '"') close += text[close] === '\\' ? 2 : 1
        word += text.slice(index + 1, close).replace(/\\(["\\$`\n])/g, '$1')
        started = true
        index = close
      } else if (char === '\\' && text[index + 1] === '\n') {
        index++ // a line continuation joins the lines
      } else if (char === '\\' && index + 1 < text.length) {
        word += text[index + 1]
        started = true
        index++
      } else if (char === '#' && !started) {
        while (index < text.length && text[index] !== '\n') index++
        endCommand()
      } else if (char === '{' && atStart()) {
        endWord()
        blocks++ // a script block or a group: its first word is a command, with or without a space after the brace
      } else if (char === '}' && blocks > 0 && !word.includes('{')) {
        blocks--
        endCommand()
      } else if (';&|\n()'.includes(char)) {
        endCommand()
      } else if (char === ' ' || char === '\t') {
        endWord()
      } else {
        word += char
        started = true
      }
    }
    endCommand()
    return commands
  }

  /** The subcommand of a program after its global options (`git -C dir -c k=v push`: `push`). */
  static subcommand(words: string[], optionsWithValue: readonly string[] = []): string[] {
    let index = 1
    while (index < words.length && words[index]!.startsWith('-')) {
      index += optionsWithValue.includes(words[index]!) ? 2 : 1
    }
    return words.slice(index)
  }
}

/** The run and node of a StateM command, read from the command and what it printed. */
export class StatemProbe {
  static readonly SUBCOMMANDS = ['start', 'goto', 'cur', 'next', 'save']
  static readonly CURRENT = /"current"\s*:\s*("(?:\\.|[^"\\])*")/g
  static readonly RUN_ID = /"run_id"\s*:\s*("(?:\\.|[^"\\])*")/g

  /** The last value of a JSON string field in the output, decoded: after `statem cur && statem goto` the second. */
  static last(pattern: RegExp, output: string): string | undefined {
    const found = [...output.matchAll(pattern)].pop()?.[1]
    if (found === undefined) return undefined
    try {
      return JSON.parse(found) as string
    } catch {
      return undefined
    }
  }

  static from(command: string, output: string): StatemRun | undefined {
    const statem = ShellWords.commands(command).find(
      words => words[0] === 'statem' && StatemProbe.SUBCOMMANDS.includes(words[1] ?? ''))
    if (!statem) return undefined
    const flag = statem.findIndex(word => word === '--run-id' || word.startsWith('--run-id='))
    const given = flag < 0 ? undefined : statem[flag]!.includes('=') ? statem[flag]!.split('=', 2)[1] : statem[flag + 1]
    // StateM's own id when it printed one: it makes "build one" `build-one`.
    const runId = StatemProbe.last(StatemProbe.RUN_ID, output) ?? given
    if (!runId) return undefined
    const named = StatemProbe.last(StatemProbe.CURRENT, output)
    // `... --json | jq -r .current` prints the node alone on its first line.
    const piped = ShellWords.commands(command).some(words => words[0] === 'jq' && words.includes('.current'))
    const bare = piped ? output.split('\n').map(line => line.trim()).find(Boolean) : undefined
    // jq prints `null` when StateM answered an error without a node.
    const node = named ?? (bare && bare !== 'null' && /^\S+$/.test(bare) ? bare : undefined)
    return node ? { runId, node } : undefined
  }
}

/** When to remind Claude of the list, and with what. */
export class Nudge {
  static readonly GIT_OPTIONS_WITH_VALUE = ['-C', '-c', '--git-dir', '--work-tree', '--namespace']

  /** Whether the line runs a StateM step or publishes a PR: a step has often just finished. */
  static milestone(command: string): boolean {
    return ShellWords.commands(command).some(words => {
      const program = words[0]
      if (program === 'gh') {
        const [noun, verb] = ShellWords.subcommand(words, ['-R', '--repo'])
        return noun === 'pr' && ['create', 'merge', 'ready'].includes(verb ?? '')
      }
      const script = words.findIndex(word => word.endsWith('review_evidence.py'))
      if (script >= 0) return ['publish', 'merge'].includes(words[script + 1] ?? '')
      return program === 'statem' && words[1] === 'goto'
    })
  }

  /** Whether the line makes a commit. */
  static commits(command: string): boolean {
    return ShellWords.commands(command).some(words =>
      words[0] === 'git' && ShellWords.subcommand(words, Nudge.GIT_OPTIONS_WITH_VALUE)[0] === 'commit')
  }

  /** What git prints for a commit it made: `[main abc1234] title`, `[main (root-commit) abc1234] title`. */
  static readonly COMMITTED = /^\[[^\]\n]* [0-9a-f]{4,64}\] /m

  /** Whether a tool call did work after which the list may be stale: a file edit or a commit. A failed edit changed
   *  nothing. A failed line may have committed before it failed (`git commit && git push`) or never got to the commit
   *  (`make test && git commit`): what git printed tells. */
  static worked(tool: string, command?: string, failed = false, output = ''): boolean {
    if (EDIT_TOOLS.has(tool)) return !failed
    return command !== undefined && Nudge.commits(command) && (!failed || Nudge.COMMITTED.test(output))
  }

  static initial(): Tracker {
    return { sinceUpdate: 0, planExited: false, worked: false }
  }

  /** The reminder due after a tool call, if any; `command` is a Bash call's command. */
  static due(tracker: Tracker, plan: TaskPlan, command?: string): string | undefined {
    if (plan.isEmpty) {
      return tracker.planExited
        ? 'Plan mode has ended: put the approved plan\'s steps into task_plan so the user can follow them in the side pane.'
        : undefined
    }
    if (plan.open.length === 0) return undefined
    if (command !== undefined && Nudge.milestone(command)) return plan.reminder('A StateM step or a PR publication just ran.')
    if (tracker.worked && tracker.sinceUpdate >= REMIND_AFTER) return plan.reminder(`The list has not changed for ${tracker.sinceUpdate} tool calls.`)
    return undefined
  }
}
