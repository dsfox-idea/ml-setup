# ml-setup

Rules of this repository and what enforces each. A rule without a check here is a wish: add the check, not
stronger wording.

| Rule | Enforced by |
|---|---|
| Every external command has a time limit, or says that a person drives it | `tests/test_no_unbounded_commands.py` |
| A test sees nothing of the machine it runs on (home, PATH, inherited agent variables, Ctrl+C) | `tests/test_hermetic.py`: every test class derives from `layers/core/hooks/test_support.HermeticTest` |
| Whether a step changed anything comes from the kind of each change, never its wording | `ml_setup.changes.Change`; `steps.is_change` refuses a plain string |
| A run killed at any write can be continued by the next run and by uninstall | `ml_setup.ledger.Journal`; `tests/test_crash_safety.py` kills a run at every place that writes |
| A dry run takes the real run's path and changes nothing | `tests/test_dry_run.py` |
| Blocks other tools keep in CLAUDE.md / AGENTS.md stay there | `tests/test_installer.py::ForeignBlockTest` |
| What the setup installs names no person's folder or address and no server but the listed ones; what belongs to one environment goes to a layer | `tests/test_neutral_core.py` (`HOSTS`) |
| A hook finishes inside the timeout it is registered with | `tests/test_hook_budgets.py` |
| Rule references resolve; rules that once drifted say the same to Claude and Codex | `tests/test_rule_references.py` |
| The English rules carry the same rules and references as the Russian ones | `tests/test_rule_references.py` |
| Every Russian text of the wizard has an English one with the same fields; an English run shows no Russian | `tests/test_i18n.py` |
| A PR is opened, made ready and merged only through `review_evidence.py publish` / `merge`; the gate refuses the direct commands, `gh api`, `glab api`, GitLab's push options and the lines of a comment GitLab carries out, in both harnesses, and asks no network for them | `layers/core/hooks/test_review_gate.py` |
| Before a PR is published: tests on HEAD, a test that fails on the base, an independent review | `review_evidence.py publish`; `test_review_proof.py::PublishTest` |
| A Bash permission rule has its PowerShell twin: without one Claude Code on Windows turns the PowerShell tool off | `tests/test_mode.py::NativePermissionsTest` |
| In the fast mode a push to main goes out only from a personal repository, in commits of at most 500 lines (or with `Large-Commit: <reason>`), without merges and with a review on record | `layers/core/hooks/main_push.py`; `test_main_push.py` |
| The person never types a command for the agent: what needs consent asks with a prompt, and a turn that ends with `! command` goes back once | `layers/core/hooks/typed_command.py`, `test_typed_command.py`; `test_review_gate.py`, `test_main_push.py`, `tests/test_mode.py::NativePermissionsTest` |
| A Codex review starts through `codex_review.py` or `CodexReviewer`, never as a bare `codex exec`: the settings and MCP servers of the reviewed code stay off | `layers/core/hooks/test_codex_review.py`; `tests/test_mode.py`, `tests/test_workflows.py` |
| Shell commands are read with `review_common.ShellCommand` only | `layers/core/hooks/test_one_shell_parser.py` |
| The task-pane list stays current: Claude is reminded after 15 tool calls without a change once a file was edited or a commit made, after a StateM step or a PR publication, and once after an approved plan; a subagent's calls neither count nor remind (BUILD-8) | `plugins/task-pane/hooks/logic.ts` (`Nudge`); `claude plugin test plugins/task-pane` |
| No backtick inside a double-quoted interpreter script | `layers/core/hooks/shell_quoting.py` |
| Every Russian text of the hooks has an English one with the same fields; marks the hooks search for are found in either language | `layers/core/hooks/test_hook_text.py` |
| Both suites run as one command, dealt out to processes: every test found is counted, and a test without a result fails the run | `test_suites.py`; `tests/test_suites_side_by_side.py` |
| A push does not run the suites again when a clean HEAD already has a passing receipt of the same command, and one that only deletes branches runs nothing | `tests/test_publication_checks.py` |
| The Windows VM runs the suites for a release only: `.githooks/release vX.Y.Z` tags `origin/main`'s commit and pushes the tag only after they pass there, and the pre-push hook refuses a `v` tag without such a run; no other push sets the commit status `windows` | `.githooks/release`, `.githooks/windows-check`; `tests/test_publication_checks.py` |
| The setup scripts install the newest release tag: the launcher's clone follows the stable channel forward only, `ml-setup.channel main` follows main, a developer's copy pulls its branch | `setup.sh`, `setup.ps1`; `tests/test_launchers.py` |

Verification runs locally: `.claude/skills/verify-ml-setup` (both suites, a dry run on macOS, a Linux VM, a Windows VM).
There is no CI on GitHub: in a fresh clone run `git config core.hooksPath .githooks` first, so every push runs both suites (`.githooks/publication-checks`).
Record the suites with `review_evidence.py test -- uv run --no-project --python 3.12 python -m unittest discover`: the push then reuses that run instead of repeating it.
`-k <name>` runs the tests of that name only.
