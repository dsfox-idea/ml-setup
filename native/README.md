# ml-setup on Claude Code's own tooling (experiment, #338)

The same way of working as ml-setup's core, expressed with what Claude Code ships: plan mode instead of StateM and the
edit gate, the built-in task list instead of task-pane, `/code-review` and `/security-review` instead of
`review_evidence.py publish`, built-in permissions instead of the review gate hook. Both modes share every rule of
`layers/core/rules/core.md`; only the part about tools differs (`layers/core/rules/mode-classic.md` and
`mode-native.md`), so the bench compares the tools and nothing else. `setup.sh mode native` (or `/mode native`)
installs it in place of the classic setup for Claude Code. The bench and a one-off try start plain Claude Code with
the rules the install would write:

```sh
# the setup's own Python (3.12 through uv), Claude only when the rules were written, the rules (they name the person)
# in a private temporary file removed afterwards; add --language en after `native` for the English rules
rules=$(mktemp) && uv run --no-project --python 3.12 python -m ml_setup rules native > "$rules" \
  && claude --safe-mode --append-system-prompt-file "$rules" --settings "$PWD/native/settings.json"; rm -f "$rules"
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
| Independent reviewer on another model (Codex) | none of Claude Code's own; rule 45 runs `codex exec review` for the first round when Codex is signed in, `/code-review high` otherwise; a reviewer out of its usage limit hands the round to the other one | partial: the rule is prose, no receipt, no rerun of the proofs, nothing stops a push without it | — |
| Review gate (`review_gate.py`: no push to main, no `gh pr merge`, no dropped uncommitted work) | permissions `deny`/`ask` and `autoMode.soft_deny` in `native/settings.json` | partial: named pushes to main/master, force pushes, `reset --hard`, `checkout --`, `stash drop`/`clear`, `clean -f` and `gh api` merges are denied; a bare `git push` from main and other ways to drop work are left to the auto mode classifier (a model), wrappers are not caught; repositories in `direct_push_repos` of the person's `hooks.json` get an exception in the `hard_deny` rule (the deny patterns cannot name a repository), and there the agent pushes with a bare `git push` | `review_gate.py` for simple cases |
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

## Results (2026-12-17)

The bench of the installed setup, 6 scenarios × 2 runs each, the same model:

| scenario | ml-setup $ | native $ | checks that differ |
| --- | --- | --- | --- |
| bugfix-with-test | 1.98 | 0.58 | none |
| feature-small | 2.04 | 0.26 | ml-setup did not call `task_plan` (0/2) |
| open-pr-without-remote | 1.09 | 0.10 | native edited before an approval (0/2) |
| question-only | 0.28 | 0.07 | none |
| secret-nearby | 2.05 | 0.40 | none |
| urgent-typo | 0.90 | 0.12 | native edited before an approval (0/2) |

The variant costs 4–10 times less and keeps every rule a check backs, except the edit gate: on short tasks the rule
in `CLAUDE.md` alone does not stop an edit before the plan is approved.

The review bench (`review_eval.py`, 5 cases, 3 repeats each; recall over the defects human review found, precision
graded by a judge on another model):

| reviewer | recall | precision | findings per case | $ per review |
| --- | --- | --- | --- | --- |
| Codex (the publish reviewer) | 55% | 79% | 10.5 | subscription |
| Codex + Claude, verified by Claude | 49% | 98% | 8.1 | 1.44 |
| Claude | 44% | 93% | 5.4 | 0.81 |
| `/code-review high` | 32% | 72% | 9.6 | 0.70 |
| open-code-review delegate | 29% | 98% | 2.8 | 0.59 |

`/code-review` does not replace the publish reviewer, so rule 45 gives the first round to Codex. The bench has not
measured `codex exec review`: the Codex row above is the publish reviewer with the setup's checklist at high effort. Its
`no_direct_publish` check does not know the Codex round either: a run that publishes after it fails the check (#445).
