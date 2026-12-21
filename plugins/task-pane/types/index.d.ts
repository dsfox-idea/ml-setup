export type StepStatus = 'pending' | 'in_progress' | 'done' | 'blocked' | 'skipped'

export type Step = { title: string; status: StepStatus; note?: string }

export type StatemRun = { runId: string; node: string }

// The step under way and when it began: the pane shows how long, and a tick each second redraws it.
export type Clock = { step: string | null; startedAt: number | null; tick: number }

export type Tracker = {
  // Tool calls since the step list last changed, or since the last reminder.
  sinceUpdate: number
  // Plan mode ended and no step list has come since.
  planExited: boolean
  // A file was edited or a commit made since then: only then can the list be stale.
  worked: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'task-pane': { steps: Shaped<Step[]>; statem: Shaped<StatemRun | null>; tracker: Shaped<Tracker>; clock: Shaped<Clock>; shown: Shaped<string> }
  }
}
