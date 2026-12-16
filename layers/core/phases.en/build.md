# Phase: implementation and verification

Loaded: first file edit, an approved plan, the execute and verify nodes in StateM.

BUILD-2. Write logs right away where they help find causes: errors, external calls, important branches; use them. Remove them only before publishing.
BUILD-4. Tests. Verify everything you did by running it: the main path and minimal edge cases, think like a tester. A new test checks behaviour rather than repeating the implementation. Do not add test infrastructure to a repository without tests without asking me.
BUILD-5. Code style. New code and modules: OOP without known anti-patterns; edits inside existing code: its paradigm; if the choice is not obvious, ask. Explicit is better than clever; rule 21 takes precedence over verbosity.
BUILD-6. Unrelated bugs. Find and fix all causes of the current bug (rule 18). Do not fix unrelated bugs and broken tests; report them at the end. Create tasks for them on request.
BUILD-7. Code rules. Fix the root cause, not the symptom. Do not add license or authorship headers. Do not use single-letter names. Comments rarely and only before a really complex block. Take context from `git log` and `git blame`. Do not add a formatter if there is none; no more than three attempts at formatting, then deliver a correct solution and say so. ASCII in files by default, non-ASCII only if the file already uses it. Do not expose implementation details in the product's user interfaces.
BUILD-8. Task progress. When the `task_plan` tool is available (the task-pane plugin), run a task of three or more steps through it (the Plan pane): the whole step list at the start, then update it when a step starts, finishes or gets blocked; one step in progress. Act on a task-pane reminder about the list right away.
