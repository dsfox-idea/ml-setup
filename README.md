# ml-setup

One run sets up Claude Code and/or Codex on a clean machine with a tested working setup: rules, phase rules
and the hooks that bring them into context, StateM runbooks for multi-step work, an independent review before
publishing, MCP servers and plugins. Runs on macOS, Linux and Windows. The wizard asks only what it cannot
see on the machine; run it again to change anything.

## What you get

| Part | Claude Code | Codex |
| --- | --- | --- |
| Rules (`CLAUDE.md` / `AGENTS.md`, a managed block; your own text stays) | yes | yes |
| Phase rules (`~/.claude/phases`) brought into context by a hook at the start of planning, editing, review and publishing | yes | inline in `AGENTS.md` |
| StateM (`statem`) with the `dev-task` runbook, the `use-statem` skill, a runbook reviewer agent and a Stop hook | yes | `statem` and the `use-statem` skill |
| Review evidence (`review_evidence.py`): recorded test runs and a fresh-reviewer review of the diff (headless Claude; Codex when Claude Code is not installed) | yes | yes |
| Review gate (`review_gate.py`): `gh pr create` (not a draft), `gh pr ready` and `git push` to a branch with an open PR need a passing test run on HEAD and a review without open P0–P1 | yes | yes |
| Codex review before a PR is published (`gh pr create`, `gh pr ready`), with `review_model` from your Codex config | when Codex is also set up | — |
| MCP: context7, playwright, chrome-devtools; GitHub (via `gh`); excalidraw, figma (optional); gopls (when Go is installed) | yes | yes |
| Plugins: `bg-watch` (a side pane with background tasks), `plan-pane` (the plan in a side pane, with the fullscreen layout), Go and Rust language servers when installed | yes | — |
| Skills from other repositories at a pinned commit (`skills/catalog.json`): `code-review-skill` | — | yes |

## Install

You need a subscription or API key for at least one agent: Claude (Pro, Max, Team, Enterprise or Console) or
ChatGPT for Codex. The wizard installs whatever else is missing (git, Node.js, GitHub CLI, the agent CLIs) with
the system's usual installer: Homebrew on macOS, apt on Debian/Ubuntu, winget on Windows.

macOS / Linux:

```sh
curl -LsSf https://raw.githubusercontent.com/dsfox-idea/ml-setup/main/setup.sh | sh
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/dsfox-idea/ml-setup/main/setup.ps1 | iex
```

Started this way, the launcher clones the repository into `~/ml-setup` (git is needed for that) and runs the
setup from there; later runs use `~/ml-setup/setup.sh` or `setup.ps1`. `setup.sh` / `setup.ps1` install
[uv](https://docs.astral.sh/uv/) when it is missing (it brings Python 3.12 for the wizard and the hooks),
update the checkout with `git pull --ff-only` and start the wizard.

The wizard:

1. Finds Claude Code and Codex and whether you are signed in. Both signed in: both are set up without a
   question. Otherwise it asks which agents you use and offers to sign in.
2. Asks your name and emails (used in the git identity rule) and how the agent should address you in Russian.
3. Asks which optional MCP servers you want and offers `gh auth login` for the GitHub server. Choose
   "Без GitHub MCP" or press Ctrl+C during the login to go on without it; run the setup again later to add it.
4. Asks the permission mode: `auto` (recommended) or the usual confirmations.
5. Shows the summary and applies it after your confirmation.

A file that already exists and differs from the setup's version, or a rules block you edited, is never
overwritten silently: you choose to replace it (the old one goes to a backup), keep yours, or see the difference
first. `uninstall` puts back the files, hooks and settings values that were there before the setup.

## Run again, check, remove

```sh
~/ml-setup/setup.sh            # shows the current setup, asks what to change, updates everything
~/ml-setup/setup.sh status     # current setup and what was edited by hand: setup files, rules blocks,
                               # hooks, settings keys, settings files that no longer parse
~/ml-setup/setup.sh uninstall  # removes what the wizard added; your own files and edits stay
~/ml-setup/setup.sh --dry-run  # what would change, without changing anything
```

Answers, the record of what was installed, backups and `setup.log` live in `~/.config/ml-setup`
(`%APPDATA%\ml-setup` on Windows).

## Extra layers

A layer is a folder with `layer.json` that adds rules, phase rules, files, hooks and settings on top of the
core (`layers/core` is the reference). Add one with:

```sh
~/ml-setup/setup.sh --layer /path/to/layer
```

Layers stack in order: rules join into the managed block, a file two layers write is joined (a layer extends
the core's phase rules), and the hooks read the layer's settings from `hooks.json` in the configuration folder.
A layer's Codex rules must contain its phase rules inline, since Codex has no phase hook. A layer can ask its
own questions (`questions` in `layer.json`).

## Secrets

The wizard stores no tokens. The GitHub MCP server gets the GitHub CLI's token when it starts
(`mcp/github_mcp.py`); agents and MCP servers keep their own logins. Codex asks you to trust new hooks the
first time it sees them: that is Codex's own protection and is expected.

## Development

```sh
uv run --no-project --python 3.12 python -m unittest discover -s tests
uv run --no-project --python 3.12 python -m unittest discover -s layers/core/hooks
```

CI runs both suites on macOS, Linux and Windows runners, and on each of them a real install of the Claude Code
path (Claude Code installed but not signed in, GitHub MCP skipped), a rerun that must change nothing, `status`
and `uninstall`. Codex, signed-in agents, the GitHub MCP server and the answers to conflicts are covered by the
scenario tests with a simulated command line, not by a real install.
