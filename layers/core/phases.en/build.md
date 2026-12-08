# Phase: implementation and verification

Loaded: first file edit, an approved plan, the execute and verify nodes in StateM.

BUILD-1. Try to write all code in OOP style, avoiding known OOP anti-patterns.
BUILD-2. Use logging actively where a log is needed to find causes: errors, external calls, important branches. Write logs right away and use them actively. Removing them makes sense only before publishing.
BUILD-3. Test what you did: not only the happy path but also minimal edge cases. When testing, think like a tester.
BUILD-4. Tests. Always verify everything you did: run it, go through edge cases (rule BUILD-3). Write new test code only where it checks behavior rather than repeating the implementation. Do not add test infrastructure to a repository without tests without asking me.
BUILD-5. Code style. New code and new modules: OOP (rule BUILD-1). Edits inside existing code: the paradigm of that code; if the choice is not obvious, ask. Explicit is better than clever. Verbosity is not a goal; rule 21 takes precedence.
BUILD-6. Unrelated bugs. Find and fix all causes of the current bug (rule 18). Do not fix unrelated bugs and broken tests; report them at the end. Create tasks for them on request.
BUILD-7. Code rules. Fix the root cause, not the symptom. A minimal focused diff. Do not add license or authorship headers. Do not use single-letter names. Comments in code rarely and only before a really complex block. Use `git log` and `git blame` for context. Do not add a formatter if there is none; no more than three attempts at formatting, then deliver a correct solution and say so. ASCII in files by default, non-ASCII only if the file already uses it. Do not expose implementation details in the product's user interfaces.
BUILD-8. Task progress. When the `task_plan` tool is available (the task-pane plugin), run a task of three or more steps through it (the Plan pane): the whole step list at the start, then update it when a step starts, finishes or gets blocked; one step in progress. Act on a task-pane reminder about the list right away.
