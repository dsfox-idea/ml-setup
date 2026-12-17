# ml-setup on Claude Code's own tooling (experiment, #338)

The same way of working as ml-setup's core, expressed with what Claude Code ships: plan mode instead of StateM and the
edit gate, the built-in task list instead of task-pane, `/code-review` and `/security-review` instead of
`review_evidence.py publish`, built-in permissions instead of the review gate hook. Nothing here is installed: a run
starts plain Claude Code with these files.

```sh
claude --safe-mode \
  --append-system-prompt-file "$PWD/native/CLAUDE.md" \
  --settings "$PWD/native/settings.json"
```

`--safe-mode` turns off every customization of this machine (CLAUDE.md, skills, plugins, hooks, MCP servers) and keeps
the sign-in, the built-in tools and the built-in skills (`code-review`, `security-review`, `simplify`, `loop`,
`schedule`, `init`, ...). The bench runs it with `bench/bench.py run --label native --claude-args="<the flags above>"
--skip-check spec_written --skip-check task_plan_used --publish-after-code-review` (the `=` form: the value starts
with a dash).

## Coverage

| ml-setup | Built-in | Coverage | What it would let us drop |
| --- | --- | --- | --- |
| Rules (`CLAUDE.md` managed block) | `--append-system-prompt-file`, user `CLAUDE.md` | full | nothing: the rules themselves stay |
| Phase rules brought in by `phase_context.py` | none: rules are loaded whole | partial: all phases always in context | `phase_context.py` if the whole text fits |
| StateM `dev-task`, Stop hook, spec and plan files | plan mode, `/plan`, `/goal` | partial: the plan is approved in chat, nothing checks it in code | StateM runbook, `task_gate` (loses the edit gate) |
| Edit gate (`task_gate.py`: no edit before an approved plan) | permissions `ask` on Edit/Write | partial: asks per edit, does not know about the plan | gate code, at the price of prompts |
| `review_evidence.py publish` (tests on HEAD and base, review, rounds, backlog, PR) | `/code-review`, `/security-review`, `/simplify`, `gh` | partial: review yes; tests on the base, receipts, round limits, backlog filing are prose only | most of `review_evidence.py` if the bench shows equal outcomes |
| Independent reviewer on another model (Codex) | `/code-review` runs on the author's model | none | — |
| Review gate (`review_gate.py`: no push to main, no `gh pr merge`) | permissions `deny`/`ask` in `native/settings.json` | full for plain commands; wrappers and `gh api` writes are not caught | `review_gate.py` for simple cases |
| `/review-pr` | `/code-review <PR>` | full for GitHub | `review_pr.py` |
| task-pane | built-in task list | full for the list; no StateM node, no reminder | task-pane plugin |
| bg-watch | built-in background task notifications | full since bg-watch 0.2.0 tracks events only | bg-watch plugin |
| Night runs (`night_run.sh`) | `/loop`, `/schedule` (cloud) | partial: cloud agents do not reach local data | — |
| Rarely used skills to `name-only` | `/skill-doctor` (report only) | partial: reports, does not change settings | — |
| Permissions for irreversible MCP tools (#327) | `/fewer-permission-prompts`, `/auto-mode-setup` | partial | — |
| Harness review (#328) | `/insights` | partial | — |
| Answers from sources (#330) | `/deep-research` (multi-agent) | partial | — |
| Codex support (`AGENTS.md`, Codex skills) | none | none | — |
| Workflows (publish, review rounds, review comparison as saved workflows) | Workflow tool, `.claude/workflows/` | not tried here | — |

The bench of the installed setup and the review bench (`review_eval.py`: Codex, Claude, the pair, `/code-review`,
open-code-review) measure the rows that matter most; the table is revised with their results.
