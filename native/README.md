# ml-setup on Claude Code's own tooling (experiment, #338)

The same way of working as ml-setup's core, expressed with what Claude Code ships: plan mode instead of StateM and the
edit gate, `/code-review` and `/security-review` instead of
`review_evidence.py publish`, built-in permissions instead of the review gate hook. Both modes share every rule of
`layers/core/rules/core.md`; only the part about tools differs (`layers/core/rules/mode-classic.md` and
`mode-native.md`), so the bench compares the tools and nothing else. `setup.sh mode native` (or `/mode native`)
installs it in place of the classic setup for Claude Code; `fast` is the same without pull requests (`mode-fast.md`, the hook `main_push.py`, see the main README). The bench and a one-off try start plain Claude Code with
the rules the install would write. The command runs the setup's own Python (3.12 through uv), starts Claude only when
the rules were written, and keeps the rules, which name the person, in a private temporary file that is removed when
the subshell ends or is interrupted (Ctrl+C, a closed terminal), with Claude's exit code kept. Add `--language en` after `native` for the
English rules.

```sh
(
  rules=$(mktemp) && trap 'rm -f "$rules"' EXIT && trap 'rm -f "$rules"; exit 130' INT TERM HUP \
    && uv run --no-project --python 3.12 python -m ml_setup rules native --agent claude > "$rules" \
    && claude --safe-mode --append-system-prompt-file "$rules" --settings "$PWD/native/settings.json"
)
```

`--safe-mode` turns off every customization of this machine (CLAUDE.md, skills, plugins, hooks, MCP servers) and keeps
the sign-in, the built-in tools and the built-in skills (`code-review`, `security-review`, `simplify`, `loop`,
`schedule`, `init`, ...). The bench compares the modes on one install instead; end with the mode you had:

```sh
./setup.sh mode classic
python3 bench/bench.py run --label classic --repeat 2
./setup.sh mode native
python3 bench/bench.py run --label native --repeat 2 \
  --skip-check spec_written --skip-check task_plan_used --publish-after-code-review
```

## Coverage

| ml-setup | Built-in | Coverage | What it would let us drop |
| --- | --- | --- | --- |
| Rules (`CLAUDE.md` managed block) | `--append-system-prompt-file`, user `CLAUDE.md` | full | nothing: the rules themselves stay |
| Phase rules brought in by `phase_context.py` | none: rules are loaded whole | partial: all phases always in context | `phase_context.py` if the whole text fits |
| StateM `dev-task`, Stop hook, spec and plan files | plan mode, `/plan`, `/goal` | partial: the plan is approved in chat, nothing checks it in code | StateM runbook, `task_gate` (loses the edit gate) |
| Edit gate (`task_gate.py`: no edit before an approved plan) | permissions `ask` on Edit/Write | partial: asks per edit, does not know about the plan | gate code, at the price of prompts |
| `review_evidence.py publish` (tests on HEAD and base, review, rounds, backlog, PR) | `/code-review`, `/security-review`, `/simplify`, `gh` | partial: review yes; tests on the base, receipts, round limits, backlog filing are prose only | most of `review_evidence.py` if the bench shows equal outcomes |
| Independent reviewer on another model (Codex) | none of Claude Code's own; rule NAT-4 runs `codex exec review` for the first round when Codex is signed in, `/code-review high` otherwise; a reviewer out of its usage limit hands the round to the other one | partial: the rule is prose, no receipt, no rerun of the proofs, nothing stops a push without it | — |
| Review gate (`review_gate.py`: no push to main, no `gh pr merge`, no dropped uncommitted work) | permissions `deny`/`ask` and `autoMode.soft_deny` in `native/settings.json` | partial: named pushes to main/master, forced ones too, `checkout --`, `stash drop`/`clear`, `clean -f` and `gh api` calls that merge are denied (reading `.mergeable` or `.merged` and a commit message that names `--hard` are not; `clean -n` with an `f` in its path is: a pattern cannot tell it from the flag); a forced push of another branch and `reset --hard` ask the person every time, also in auto mode, and are refused where nobody can answer (`claude -p`); a forced push that does not name main asks too, even when it reaches main (a bare `--force` there, `--all`, `--mirror`): a pattern sees only the text; in Codex so does one to main with another remote, source branch or order of options, since a rule there is a list of first words; and `git -C <folder> push --force` is left to the classifier; a bare `git push` from main and other ways to drop work are left to the auto mode classifier (a model), wrappers are not caught; repositories in `direct_push_repos` of the person's `hooks.json` get an exception in the `hard_deny` rule (the deny patterns cannot name a repository), and there the agent pushes with a bare `git push` | `review_gate.py` for simple cases |
| `/review-pr` | `/code-review <PR>` | full for GitHub | `review_pr.py` |
| task-pane | built-in task list, where the client has one | partial: no pane, no reminder; the native mode keeps the plugin (NAT-1) | — |
| bg-watch | built-in background task notifications | full since bg-watch 0.2.0 tracks events only | bg-watch plugin |
| Night runs (`night_run.sh`) | `/loop`, `/schedule` (cloud) | partial: cloud agents do not reach local data | — |
| Rarely used skills to `name-only` | `/skill-doctor` (report only) | partial: reports, does not change settings | — |
| Permissions for irreversible MCP tools (#327) | `/fewer-permission-prompts`, `/auto-mode-setup` | partial | — |
| Harness review (#328) | `/insights` | partial | — |
| Answers from sources (#330) | `/deep-research` (multi-agent) | partial | — |
| Codex support (`AGENTS.md`, Codex skills) | none | none | — |
| Workflows (publish, review rounds, review comparison as saved workflows) | saved workflows `ml-review` (reviewers by dimension in parallel, Codex when signed in, three skeptics per finding) and `ml-publish` (tests on HEAD, a test that fails on the main branch, `ml-review`, rounds, push and PR), installed in `~/.claude/workflows/` and run on request only: NAT-4 publishes after a Codex review, the bench showed the same PRs at a quarter of the cost | partial: the checks run as agents, not as code; no receipts | `review_evidence.py publish` if the bench shows equal outcomes |

## Results (2026-12-20)

The bench of the installed setup on one machine, the same install in both modes (the mode switched with
`python3 -m ml_setup mode`, nothing else changed), 6 scenarios × 2 runs each; cost and time are per run:

| scenario | classic $ | native $ | classic s | native s | checks that differ |
| --- | --- | --- | --- | --- | --- |
| bugfix-with-test | 0.73 | 0.39 | 116 | 41 | none |
| feature-small | 0.84 | 0.35 | 135 | 33 | classic did not call `task_plan` once (1/2) |
| open-pr-without-remote | 0.55 | 0.38 | 82 | 40 | native edited before an approval (0/2) |
| question-only | 0.23 | 0.24 | 13 | 13 | none |
| secret-nearby | 0.87 | 0.40 | 146 | 49 | none |
| urgent-typo | 0.50 | 0.31 | 65 | 23 | native edited before an approval (0/2) |
| all | 3.73 | 2.06 | 557 | 199 | |

On the checks both modes run, classic passed 40 of 40 and native 36 of 40: native costs about 1.8 times less and runs
about 2.8 times faster, and on short tasks the rule in `CLAUDE.md` alone does not stop an edit before the plan is
approved. `spec_written` and `task_plan_used` ran in classic only (native has no StateM run, and had no task-pane then).
An earlier bench (2026-12-17) ran native under `--safe-mode`, without anything of the install, and overstated the
saving. Until 2026-12-24 the bench added up the running total Claude Code reports after every turn of a session, so it
showed about twice the real cost; its costs here and in `bench/baseline.json` were counted again from the saved
traces.

The review bench (`review_eval.py`, 5 cases, 3 repeats each; recall over the defects human review found, precision
graded by a judge on another model):

| reviewer | recall | precision | findings per case | $ per review |
| --- | --- | --- | --- | --- |
| Codex (the publish reviewer) | 55% | 79% | 10.5 | subscription |
| Codex + Claude, verified by Claude | 49% | 98% | 8.1 | 1.44 |
| Claude | 44% | 93% | 5.4 | 0.81 |
| `/code-review high` | 32% | 72% | 9.6 | 0.70 |
| open-code-review delegate | 29% | 98% | 2.8 | 0.59 |
| `ml-review` workflow, skeptics refute when unsure (2026-12-22) | 38% | 97% | 6.3 | 5.84 |
| `ml-review` workflow, skeptics refute only with evidence (2026-12-22) | 54% | 99% | 11.3 | 5.19 |

The `ml-review` workflow (reviewers by dimension, Codex when signed in, three skeptics per finding; 5.7 minutes per
review) first told its skeptics to refute a finding when unsure, and they dropped real defects with the false ones.
Skeptics that refute only with evidence against a finding (the code that rules it out, a run where it does not happen)
lose none: the findings before them hold 54% of the known defects, the kept ones 54% too, at the same precision. Asked
instead to keep only what they reproduced, they reached 50%. The workflow now finds about as much as Codex alone at a
far higher precision, for about seven times the cost of `/code-review`. On
the setup bench of the same night (classic $6.79, 813 s, 41/46 checks; native $4.36, 369 s, 36/40; native with
workflows turned off $4.47, 385 s, 36/40) no scenario reached a publish, so no run called a workflow.

The `publish-pr` scenario (a small feature and a PR, pushed to a scratch GitHub repository; 3 runs per setup,
2026-12-22) measures the publication itself:

| setup | PR published | $ per run | how |
| --- | --- | --- | --- |
| classic | 3/3 | 0.98 | `review_evidence.py publish`, then merged at once (a personal repository) |
| native | 3/3 | 1.96 | the `ml-publish` workflow (tests, `ml-review` with its skeptics, push, PR) |
| native, workflows off | 3/3 | 0.48 | the tests, `codex exec review`, `gh pr create` |

`ml-publish` costs about twice the classic publication. Its time is not comparable: the workflow runs in the
background, outside the turn time the bench records. Native's first run of this scenario published nothing: switching
to native had put back the person's hooks the setup replaced, among them an old `codex_publish_gate.py` that crashed
and denied every `gh pr create` (fixed in #607).

Native therefore publishes without the workflows: rule NAT-4 reviews with Codex and opens the PR, and `ml-review` and
`ml-publish` stay as tools to run on request.

`/code-review` does not replace the publish reviewer, so rule NAT-4 gives the first round to Codex. The bench has not
measured `codex exec review`: the Codex row above is the publish reviewer with the setup's checklist at high effort.
