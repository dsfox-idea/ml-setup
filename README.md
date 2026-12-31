# ml-setup

One run sets up Claude Code and/or Codex on a clean machine with a tested working setup: one set of rules in
three modes, MCP servers and plugins. Native, the default, relies on the agents' own plan mode, task list and
permissions, and its rules ask for a review before publishing; classic adds phase rules and the hooks that bring them into
context, StateM runbooks for multi-step work, and commands that run the tests and an independent review, record them and
publish only with both; fast is native without pull requests. Switch at any time (see [Modes](#modes)). Runs on
macOS, Linux and Windows. The wizard asks only what it cannot see on the machine; run it again to change
anything. The launcher installs the newest release, tested on Windows before it is tagged.

## What you get

| Part | Claude Code | Codex |
| --- | --- | --- |
| Rules (`CLAUDE.md` / `AGENTS.md`, a managed block; your own text stays) | yes | yes |
| Phase rules (`~/.claude/phases`) brought into context by a hook at the start of planning, editing, review and publishing | yes | inline in `AGENTS.md` |
| StateM (`statem`) with the `dev-task` runbook and, where StateM is installed, the `use-statem` skill, a runbook reviewer agent and a Stop hook | yes | `statem` and the `use-statem` skill |
| Review evidence (`review_evidence.py`): recorded test runs and an independent review of the diff by the other harness than the one that wrote the code, when it is there. Run from Claude Code (or from a terminal), one Codex reviews at high reasoning effort with the setup's checklist when it is signed in; run from Codex, a headless Claude reviews with the same checklist when `claude` is installed; without its command sandbox (Windows, Linux without bubblewrap and socat) it cannot run the proofs of its findings, so its P0–P1 block until fixed or disputed. That Claude has only the tools the review gives it, whatever the person's settings allow, and no MCP tools. Neither reviewer takes settings, hooks or MCP servers from the reviewed project: its rules (`CLAUDE.md`, `AGENTS.md`) are read as text to check the change against. Access to the model that a project keeps in its own `.claude/settings.json` does not reach the reviewer either: keep it in `~/.claude/settings.json`. A copy git cannot put back to its commit, or a HEAD that moved, ends the review with an error. Without the other one, or when its usage limit is used up, the remaining one reviews. The receipt names the findings, a change of the reviewer and the skill files the reviewer opened | yes | yes |
| Review gate (`review_gate.py`), the same in Claude Code and Codex, deciding from the command line alone: a `git push` to main, master or the remote's default branch is refused (code goes there only through a PR); `gh pr create`, `gh pr ready` and `gh pr merge` (or a merge through `gh api`) are refused with a pointer to `review_evidence.py publish` and `merge`; writing code or refs through `gh api` is refused. `publish` asks for `gh` and its sign-in before the tests and the review. On a GitLab server `glab` is signed in to it opens the merge request, or updates the open one, and `glab mr create`, `glab mr update --ready` and `glab mr merge` typed by an agent are refused; on another hosting (Bitbucket, Gitea, GitLab without `glab`) it sends the branch and gives you the link and the text for the request. There the merge is yours. A GitHub Enterprise server counts as GitHub once `gh` is signed in to it. Repositories listed as `owner/name` in `direct_push_repos` of a layer's `hook_config`, or carrying the GitHub topic `agent-direct-push` (only with your consent), keep pushing to their default branch | yes | yes |
| Claude reviewer model: `review_model` and `review_effort` (`low`…`max`) in a layer's `hook_config`, which the setup writes to `hooks.json` in the configuration folder (default `claude-opus-5-5`, `high`); set a model other than the one that writes the code | yes | when Claude Code is installed |
| Publication (`review_evidence.py publish --tests "<runner>"`): the suites side by side on HEAD and on the base (there, for `python -m unittest discover`, only the changed test modules), the review of the diff against the task's spec (or `--description`), and, with no open P0–P1, a push of the working branch and a ready PR (an open one is updated) whose description carries the P2/P3 follow-ups. A commit of tests alone does not spend the second round: the open P0–P1 stay until the code is fixed or they are disputed. `review_evidence.py merge N` merges only a PR whose head, as GitHub has it, has those receipts | yes | yes |
| MCP: context7, playwright (the wizard asks about both; an unticked one is not connected; playwright takes the [browser](#the-browser-of-playwright) the machine has); GitHub (via `gh`, without the tools that write files, delete a repository or merge PRs; in Claude Code permission rules refuse them, and ask before a merge, with a GitHub server of your own too); gopls (when Go is installed) | yes | yes |
| The person's own browser on macOS (the `browser` skill): the agent opens a page with the person's sign-ins, reads it, runs JavaScript on it and closes its tab, through AppleScript, without an MCP server. Chromium browsers and Safari; `browser` (a bundle id) in a layer's `hook_config` picks one, otherwise it is the system's default. `open` opens only known sites: those of `browser_hosts` in a layer's `hook_config` (`.example.com` covers its subdomains) and those added with `allow`, which always asks the person in Claude Code. `js` goes through the usual permission checks, a plain read of cookies is refused, and only tabs the skill opened are closed | yes | yes |
| Rarely used skills: a skill in `~/.claude/skills` not called for 30 days (Claude Code's own `skillUsage` counters) is listed to Claude by name only (`skillOverrides`: `name-only`), so its description stops taking room in every request; Claude still calls it by name, and the next run gives a skill called again its description back. Your own `skillOverrides` and the setup's own skills stay as they are; a wizard question turns it off | yes | — |
| Plugins, in the setup's language (option `language`, also in `/config`): `bg-watch` (a side pane with background tasks; classic only), `task-pane` (the steps left in the current task with their status and the StateM node; Claude keeps it current through its `task_plan` tool and is reminded when the list falls behind), Go and Rust language servers when installed (from Claude Code's own marketplace, which the setup connects when it is not there yet; it stays after uninstall) | yes | — |
| Skills from other repositories at a pinned commit (`skills/catalog.json`), each with its license: `code-review-skill` (awesome-skills), which the Codex reviewer opens first | — | yes |

## Install

You need a subscription or API key for at least one agent: Claude (Pro, Max, Team, Enterprise or Console) or
ChatGPT for Codex. Nothing has to be installed first: the wizard installs whatever is missing (git, Node.js,
GitHub CLI) with the system's usual installer: Homebrew on macOS, `apt-get`, `dnf`, `pacman`, `zypper` or `apk` on
Linux, winget on Windows. On Linux it also installs `bubblewrap` and `socat`, which the agents' command sandbox needs;
without them it goes on with a warning. Claude
Code and Codex come from their official installers. Where that is blocked (downloads.claude.ai answers 403 in some
networks), the wizard has npm download the same Claude Code binary (its platform package, checked against the registry's
checksum), and takes Codex from Homebrew (macOS) or npm (Linux). For a network that closes more, see
[Closed networks](#closed-networks).

On Linux the system packages need root or `sudo`. Without either, the report gives the command for an administrator;
Node.js, Claude Code and Codex go into your home folder. RHEL and its clones have no GitHub CLI, so the wizard adds its
repository (cli.github.com) there. Node.js comes from NodeSource on Debian and Ubuntu, from the
distribution on Alpine, and everywhere else (or when NodeSource is out of reach) from nodejs.org, checked against its
published sha256, into `~/.local/share/ml-setup/node`.

macOS / Linux:

```sh
curl -LsSf https://raw.githubusercontent.com/dsfox-idea/ml-setup/main/setup.sh | sh
```

On a Linux without `curl`: `wget -qO- https://raw.githubusercontent.com/dsfox-idea/ml-setup/main/setup.sh | sh`.

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/dsfox-idea/ml-setup/main/setup.ps1 | iex
```

Started this way, the launcher clones the repository into `~/ml-setup` and runs the setup from there. Without git
it downloads the archive of the newest release instead, and that copy becomes a clone once the wizard has installed
git; later runs use `~/ml-setup/setup.sh` or `setup.ps1`. `setup.sh` / `setup.ps1` install
[uv](https://docs.astral.sh/uv/) when it is missing (it brings Python 3.12 for the wizard and the hooks),
update the checkout and start the wizard. `~/ml-setup` follows the stable channel: the newest release tag `vX.Y.Z`,
a version that passed the suites on Windows, and a later run moves it to a newer release, never back. To follow
`main` instead: `git -C ~/ml-setup config ml-setup.channel main`. A clone of your own on a branch pulls that branch.

The wizard:

1. Asks the language ("Global env setup language": English or Russian). The wizard speaks it, and the rules
   and phase rules it installs are written in it. The default is the saved choice, or your system's language;
   `ML_SETUP_LANGUAGE=en|ru` sets it for a run. A layer without an English version keeps its own texts.
2. Finds Claude Code and Codex and whether you are signed in. Both signed in: both are set up without a
   question. Otherwise it asks which agents you need, with both ticked, and installs a missing one. Later runs keep
   your choice; the summary names an agent that is not set up.
3. Asks your name and emails (used in the git identity rule); in Russian also how the agent should address you
   (the masculine or feminine form).
4. Asks which MCP servers to connect: context7 (queries go to mcp.context7.com) and playwright, both ticked; then whether to
   connect the GitHub one, unless you are already signed in to GitHub CLI.
5. Asks the permission mode: `auto` (recommended) or the usual confirmations.
6. With both agents chosen, or the other one already on the machine: asks whether your code may go to the other vendor for
   a review (yes by default; see "In Claude Code with Codex signed in" below). An agent that comes to the machine later is asked
   about on the next run; until then your code goes nowhere.
7. Asks which optional steps to run: Claude Code plugins, StateM (only where no agent is in the classic mode, which needs it),
   the sign-ins, the GitHub CLI install. All are on by default; an unticked one is skipped on this and later runs until you
   tick it again. A list of your own in an answers file (`optional_steps`) names every step to run.
8. Shows the summary and applies it after your confirmation, step by step, with a line before each step.

When a new terminal would not find a program the setup installed, the wizard adds its folder to the end of PATH in
your shell profile (`.zshrc`, `.bashrc`, `.bash_profile`, `.profile`, or a file of its own for fish), between
`ml-setup` marks. To see what a new terminal finds, it starts your shell, as opening a terminal does, also in a dry
run. A profile that needs nothing is not touched, a block you delete is not put back, and `uninstall` removes it. On
Windows the report gives the command instead.

Sign-ins (Claude Code, Codex, GitHub CLI) come last, after everything else is in place: each one asks first,
and Ctrl+C during a browser sign-in skips it. The GitHub MCP server is connected after the GitHub sign-in; without
it the report says what to run.

### When a step fails

Commands the setup runs on its own get no terminal input (a program that would ask a question fails instead of
waiting unseen), print `еще идет: …` every 30 seconds, and are stopped after a limit: 2 minutes for MCP and
plugin commands, 5 for downloads, 15 for program installs. A failed or stopped command fails its step, and the
setup asks what to do: retry, skip (optional steps only) or stop. Without a terminal (`--answers`, `--yes`) an
optional step that fails is skipped and a required one stops the setup. What was done stays done and on record;
the next run continues without asking the same questions again.

### The browser of playwright

The server drives Chrome, else Edge, else another browser built on Chromium (Chromium, Brave, Vivaldi), with a
profile of its own: it sees none of your tabs and sign-ins. On a machine without any the setup has Playwright download Chromium;
on Debian and Ubuntu, with administrator rights, the libraries it needs too. On another Linux where they are missing, install
Chrome or the distribution's Chromium and run the setup again. That Chromium belongs to one version of Playwright: when `check`
says no page opens, a run of the setup downloads the right one. An uninstall leaves it in Playwright's cache.

### Closed networks

Whatever is already on the machine is not downloaded: a program you installed your own way is taken as it is. What the setup
downloads itself follows the settings its tools already have; it has no mirror settings of its own.

| Closed | What to do |
| --- | --- |
| raw.githubusercontent.com, github.com (the setup) | `git clone` a mirror into `~/ml-setup` and start `setup.sh` there, with `ML_SETUP_URL` set to the mirror when you use the one-line command |
| astral.sh (uv) | install uv first, for example `pipx install uv` from a mirror of PyPI |
| github.com (Python for uv) | `UV_PYTHON_INSTALL_MIRROR`; not needed when Python 3.12 is on the machine |
| pypi.org (a build tool of StateM) | `UV_DEFAULT_INDEX` |
| github.com (StateM and the Codex skill) | `git config --global url.https://git.example.com/.insteadOf https://github.com/` |
| claude.ai (Claude Code) | `registry=` in `~/.npmrc`: npm then downloads it |
| chatgpt.com (Codex) | Linux: the same `~/.npmrc`; macOS: the settings of Homebrew; Windows: install Codex first |
| Playwright's CDN (Chromium, only where no such browser is installed) | `PLAYWRIGHT_DOWNLOAD_HOST`, or install Chrome, Edge or Chromium first |
| nodejs.org | `NVM_NODEJS_ORG_MIRROR`, with the folders of `https://nodejs.org/dist`; no name and password in the address |
| Homebrew, winget, the packages of a Linux distribution, NodeSource, cli.github.com | the settings of the package manager, or install the program first |

What has no mirror you can leave out. In native and fast nothing needs StateM: a failed download is skipped with a line in the
report, and unticking the step stops the attempts. A later `mode classic` installs StateM first, and when that fails the mode stays
as it was. The Codex skill is tried again on the next run. Untick context7 and playwright where they cannot work; otherwise
`check` keeps naming them. In classic the setup still stops without StateM.

A proxy: `HTTPS_PROXY` and `https_proxy` for the setup, git, curl, uv, npm and both agents. A certificate authority of your own:
add it to the system's certificates (curl, git), and set `SSL_CERT_FILE` (uv, Python, Codex) and `NODE_EXTRA_CA_CERTS` (Claude Code,
npm). `SSL_CERT_FILE` replaces the usual certificates, so it must name the whole bundle with yours in it
(`/etc/ssl/certs/ca-certificates.crt` on Debian after `update-ca-certificates`). Codex starts MCP servers without the proxy
variables, so for playwright put the proxy into `~/.npmrc` too:

```ini
registry=https://npm.example.com/
https-proxy=http://proxy.example.com:8080
cafile=/etc/ssl/certs/ca-certificates.crt
```

Checked on Debian: an install through a proxy with its own certificate authority and mirrors only, and one with no network at all
(`closed.sh` of the `verify-ml-setup` skill). Not checked: mirrors of Homebrew and winget, Windows, and the agents' own sign-in and
work through a proxy.

### The report

```
✔ Сетап установлен: 10 из 11 шагов, пропущено: 1

  ✔ Программы             все уже стояли
  ✔ Файлы, хуки и скиллы  изменено 23, без изменений 6
  ✔ MCP-серверы           claude: +context7 +playwright; codex: +context7
  ↷ Плагины Claude        пропущен тобой
  ✔ Входы                 claude ✔  codex ✔
  …

Изменено: 29 файлов, 3 MCP (список — в логе)
Лог: ~/.config/ml-setup/setup.log
```

`⚠ Сетап установлен частично` means an optional step failed and was skipped; `✖ Сетап остановлен на шаге «…»`
means a required one stopped the setup. Either way the report lists what to do by hand. Exit codes: 0 done,
1 not applied (you declined), 2 stopped, 3 done with a failed optional step, 130 interrupted with Ctrl+C.

Your own `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md` are moved to `CLAUDE.md.bak` / `AGENTS.md.bak` next to
them (`.bak.2`, … when an older `.bak` is there), and the files get the setup's rules: two sets of instructions in
one file contradict each other. Blocks other tools keep in these files between their own markers
(`<!-- name:start -->` … `<!-- name:end -->`) stay in them. The report says where your file went and how to get it
back; `uninstall` puts it back, with those blocks as the tools keep them by then. Any other file that differs from the setup's version, or a rules block you edited later, is never
overwritten silently: you choose to replace it (the old one goes to a backup), keep yours, or see the difference
first. `uninstall` puts back the files, hooks and settings values that were there before the setup.

With `CLAUDE_CONFIG_DIR` or `CODEX_HOME` set, the setup goes to that folder, and its rules and messages name it instead of `~/.claude` or
`~/.codex` as this README does. One setup stands in one folder of each agent. When the variable later names another one, an install and
`mode` stop before any change and say how to go on: run with the folder the setup is in, or `uninstall` and install again. `check`,
`status` and `uninstall` work with the folder the setup is in.

An install at the terminal that gets through ends under its report with a slowly blinking "press any key", under
an animation when a layer gives one. Any key ends the wizard and starts the agent in your home folder: Claude Code
(after the first install with `/doctor`: a one-time check-up of the installation and a cleanup of what the machine
carried from before, such as unused MCP servers, plugins and skills, duplicated instructions), or Codex when Claude
Code is not chosen or not signed in. Ctrl+C ends the wizard without the agent. Without a terminal (an answers file,
`--yes`) or before signing in to Claude Code the report asks you to run `/doctor`.

Claude Code sessions that are open during the install pick up the hooks at once: in the classic mode their next edit
of a working copy waits for an approved plan. Finish or close them first.

## Run again, check, remove

```sh
~/ml-setup/setup.sh            # shows the current setup, asks what to change, updates everything
~/ml-setup/setup.sh status     # current setup and what was edited by hand: setup files, rules blocks,
                               # hooks, settings keys, settings files that no longer parse
~/ml-setup/setup.sh check      # tries everything for real and says what is left to do; changes nothing
~/ml-setup/setup.sh uninstall  # removes what the wizard added; your own files and edits stay
~/ml-setup/setup.sh --dry-run  # what would change, without changing anything
```

`check` also runs at the end of every install. It asks a new terminal for the programs, asks each program for its version
and each account for its sign-in, starts the setup's own hooks with a harmless event in a temporary home, sends the first
message of the protocol to every MCP server of the setup, has playwright open an empty page without a window, and looks at the Claude Code plugins and the Linux sandbox. Hooks of
other layers are only looked for. The verdict is one line, `✔ Ready to work` or `⚠ Left: ...`, with the commands that fix it
below. `check` exits with 0 when everything works and with 1 when something is left; an install keeps its own exit code. It
sends no request to a model, so it spends no limits and "ready" means signed in. The first start of a server through
`npx` downloads it, for at most two minutes. What you chose to skip is not checked.

Answers, the record of what was installed, backups and `setup.log` live in `~/.config/ml-setup`
(`%APPDATA%\ml-setup` on Windows).

## Modes

A new install starts each agent in native. In Claude Code use `/mode classic`, in Codex use `$mode classic`.
Replace `classic` with `native` or `fast` to switch. Omit the argument to see the current mode.
Open a new session after switching. Codex may ask you to trust hooks when returning to classic.
In native, Claude Code reviews the branch with Codex (or `/code-review` without it) before the PR. The saved workflows `ml-review` (several reviewers in parallel, each finding checked by three skeptics) and `ml-publish` are installed in `~/.claude/workflows/` for you to run on request: `/ml-review` reviews any branch.

```sh
~/ml-setup/setup.sh status
~/ml-setup/setup.sh mode classic               # sole agent, or Claude Code when both are installed
~/ml-setup/setup.sh mode classic --agent codex
~/ml-setup/setup.sh rules classic --agent codex # preview the rules
~/ml-setup/setup.sh mode native --agent codex
~/ml-setup/setup.sh mode fast                  # native without pull requests
```

On Windows use `setup.ps1` with the same arguments. Reinstall after updating the package.
An existing install keeps its modes; one saved before the modes existed is classic, and Codex is classic where the
profile predates its mode.

| Agent | classic | native |
| --- | --- | --- |
| Codex | Phase rules in AGENTS.md, StateM, edit and review gates | Plan mode, progress in the built-in plan when available, `/review` or `codex review`, command rules |
| Claude Code | Phase hooks, StateM, edit and review gates, task-pane and bg-watch | Plan mode and its approval form, task-pane, review and permissions from `native/settings.json`. See [the Claude Code comparison](native/README.md). |

### Fast: native without pull requests

In `fast` the agent commits straight to the main branch and pushes on its own once the plan is approved, the tests pass
and the review is done. What a pull request checked is a stage of the push: the hook `main_push.py` stops a `git push` to
the main branch and names what is missing.

| Checked | Refused when |
| --- | --- |
| Repository | it is not yours: not on github.com under your account or an organization you administer, nor in `direct_push_repos` or under the topic `agent-direct-push`. There the native rules apply: a working branch and a pull request |
| Commit size | a commit changes over 500 lines, added and removed, over all files, and its message has no `Large-Commit: <reason>` line |
| History | a merge is among the commits |
| Review | no review is on record for the diff that goes out |
| Command | another program runs before the push on its line, has options such as `--no-verify`, does not send `HEAD`, deletes the main branch, or goes to an address whose main branch is not at the commit last fetched |

`python3 ~/.claude/hooks/main_push.py review` has Codex review the commits that are not pushed yet and records the review
when it finds no P0–P1. Otherwise the agent fixes them, reviews again with `/code-review high` and records that with
`main_push.py reviewed "<who reviewed, how the P0–P1 were settled>"`. The record is the agent's word: nothing proves that such a
review took place. A forced push of the main branch, its deletion and a write through `gh api` are refused too; a forced push of another branch asks you (Codex refuses it). Refused is also a push of any
branch in another form than the plain one, `git push <remote> <branch>`: to an address instead of a configured remote, with
`git -c` or `--repo`, or on one line with `git config` or `git remote`. A script that pushes by itself is not seen. In Codex the hook
works only after you trust it in `/hooks`; until then nothing checks a push to the main branch. Running the tests before the push is a rule, not a check of the hook, and a push from your own
terminal is not checked. A branch protection that requires a pull request or a status check still rejects the push.

Both agents should write the full plan in chat before each approval. Native and fast Claude Code asks through plan mode's own form;
the others offer **Approve** and **Reject**. The setup turns a `plan-pane` plugin of another marketplace off (uninstall turns it
back on): it shows the plan in a pane instead of that form, and in windows already open it does so until `/reload-plugins` or a
restart. Claude Code's own plan sidebar (the built-in `cc-plugin-plan`) is off for the same reason: the side pane holds the
approved steps only.
If the client cannot record a form answer against the plan, reply `approve plan` or `reject plan`. Classic checks approval through hooks.
Native relies on the agent following the instructions. Shared StateM files under `~/.claude` do not require Claude Code.

You never type a command for the agent: what needs your consent (a push to main in native, dropped work, rewritten history)
shows a button in Claude Code, and the agent runs it after your yes. A Stop hook (`typed_command.py`, every mode) returns a message that asks
you to type `! command`. Codex hooks cannot ask, so classic and fast refuse rewritten history there.

In native and fast both agents lose only the core classic hooks: the hooks of other layers stay,
except those a layer registers for classic only (`modes` of a hook in `layer.json`).
Codex native and fast also add `rules/ml-setup.rules` under the Codex home; fast leaves the pushes to the hook.
The native policy requests a decision for `git push`, forced ones included, and for `gh pr merge`, pushes to main included;
the fast one forbids force flags. Read the command before you approve a push: prefix rules cannot infer the current branch or cover every
command spelling. Enforcement depends on the client's sandbox and approval policy. The installer leaves
those settings alone. The mode switch preserves other layers and the other agent's settings.

In Claude Code with Codex signed in, every mode has it review your changes: the diff and any file of the repository it opens go to OpenAI
through your Codex account. In native and fast the rules (NAT-4, FAST-3) give the agent this permission for every repository.
The other way round, in Codex with Claude Code installed, a headless Claude reviews what goes through `review_evidence.py`
(classic) or the `review-pr` skill: the diff and the files it opens go to Anthropic through your Claude account. The reviews the
native and fast rules ask of Codex are its own (`/review`, `codex review`, `main_push.py review`). The wizard asks about both with one question, "May your code go to
another vendor for a review?" (section "Code review", yes by default). After a "no" the rules hold neither the command nor
the permission, and the setup's review commands and `/ml-review` start only the reviewer of the vendor the code was
written with: Claude for Claude Code, Codex for Codex. For a command you run yourself that is the agent you set up; with both,
Claude, or Codex when there is no Claude.
Where that one is missing or out of its limit, the review stops and says so.

A reviewer whose usage limit, quota or credits are used up hands the review to the other one without a question: Codex
to Claude, and Claude to Codex when Codex is signed in. The agent tells you in chat and with a desktop notification
whose limit it was, who went on and when it resets; the report says the same, the PR names only the change of the
reviewer. With both limits used up nothing is published. Any other failure of a reviewer (a busy server, a timeout) is
no reason to switch in classic mode: the review asks to be run again. When Claude's own session or weekly limit stops
Claude Code itself, the task goes on after the reset.

## Extra layers

A layer is a folder with `layer.json` that adds rules, phase rules, files, hooks and settings on top of the
core (`layers/core` is the reference). Add one with:

```sh
~/ml-setup/setup.sh --layer /path/to/layer
```

Layers stack in order: rules join into the managed block, a file two layers write is joined (a layer extends
the core's phase rules), and the hooks read the layer's settings from `hooks.json` in the configuration folder.
A layer's Codex rules must contain its phase rules inline, since Codex has no phase hook. A layer can ask its
own questions (`questions` in `layer.json`). A question with `"list": true` takes comma-separated values: a list
item in `hook_config` that is exactly its placeholder (`"{{roots}}"`) becomes one item per value, and in
text the first value stands for it. An entry of `files` with `"requires_agents": ["codex"]` is installed only when those
agents are set up, one with `"requires_statem": true` only where StateM is. `finale` names a `.brl` braille animation inside the layer (BRL2, or BRL3 with
several sizes: the format is described in `ml_setup/brl.py`) that plays under the report
at the end of an install; the last layer that gives one wins.
`commands` lists programs the layer runs at the end of an install, after the plugins:
`{"title": "…", "run": ["prog", "arg"], "timeout": 1800, "ok": [0], "requires_agents": ["codex"]}`. `run` is a
list of arguments without a shell; the layer's values work in them, plus `{{layer}}` (its folder) and `{{agents}}`
(the chosen agents, comma-separated), and `python` as the program is the hooks' Python. An exit code outside `ok` or
a run past `timeout` seconds makes the step a warning that names the command, the reason and the last lines it
printed; the other commands and the setup go on. The commands run again on every install
and are not undone by uninstall, so they must be safe to rerun.

`mcp_servers` lists MCP servers for both agents:

```json
"mcp_servers": [
  {"name": "wiki", "url": "https://mcp.{{domain}}/wiki", "token_env": "WORK_TOKEN", "label": "wiki: the knowledge base"},
  {"name": "deploy", "command": ["python", "{{layer}}/mcp/deploy.py"], "choice": "auto", "needs": ["kubectl"]}
]
```

A server has either `url` or `command` (a list as `run` above, without `{{agents}}`). The setup asks about it together with its own servers,
or with `"choice": "auto"` connects it unasked where the programs of `needs` are; `check` tries it, and it goes away with
the layer or with uninstall. One with the name of a server of the setup replaces it (a mirror of `context7`); `github` is taken.
`token_env` is the name of the environment variable with the token of an https address (or one of this machine). Only the name is written: Claude Code
and Codex read the value where they start, and `check` says when the variable is not set. Claude Code gives no server
the variables of its own and of cloud credentials (`ANTHROPIC_API_KEY`, `NPM_TOKEN`): use a name of your own.

A layer can also open requests on its git hosting (GitHub and GitLab need none). It installs `vcs_workplace.py` beside the hooks (`claude:hooks/` and
`codex:hooks/` in `files`) with an adapter for the repositories whose origin is on one of `hosts`:

```python
from review_common import HostingAdapter, run


class Forge(HostingAdapter):
    names, hosts = ("forge",), ("git.example.com",)
    publishing = (("request",),)  # `forge request` typed by an agent is refused in classic: publish calls it

    def ready(self, root):  # optional; asked before the tests and the review
        if run(["forge", "auth", "status"], root).returncode != 0:
            raise RuntimeError("sign in: forge auth login")

    def request(self, root, branch, default, title, body):
        """Opens a request of the pushed branch, or updates the open one; returns its address. `body` is a file."""
        return self._checked(run(["forge", "request", "--from", branch, "--to", default, "--title", title,
                                  "--body-file", str(body)], root), "forge request")


def adapters():
    return [Forge()]
```

`review_evidence.py publish` then pushes the branch and opens the request. Until the adapter has `merge`, `pr_number` and
`pr_source`, a merge and a review by number are refused, and without `backlog` the follow-ups stay lines of the description
(`VcsAdapter` in `review_common.py` says what each does). Without an adapter the
branch is sent and the person gets the link.

`layers/pstack` is an optional layer in this repository: four engineering skills for Claude Code adapted from
pstack (Lauren Tan's skills from cursor/plugins, mirrored at [backnotprop/pstack](https://github.com/backnotprop/pstack); MIT,
`skills/LICENSE-pstack`), all started by hand:
`/benchmark-checklist` vets a measured number before it is reported, `/blast-radius` finds what a change breaks
beyond its diff and proves the one fact it is safe because of, `/correct` makes the mistakes agents repeat in a
repository impossible, and `/create-verification-skill` generates a project's `verify-<app>` skill that drives the
app like a user and keeps the evidence. Add it with `~/ml-setup/setup.sh --layer ~/ml-setup/layers/pstack`.

## Secrets

The wizard stores no tokens. The GitHub MCP server gets the GitHub CLI's token when it starts
(`mcp/github_mcp.py`); agents and MCP servers keep their own logins. Codex asks you to trust new hooks the
first time it sees them: that is Codex's own protection and is expected.

## Development

```sh
uv run --no-project --python 3.12 python -m unittest discover                    # both suites, in several processes
uv run --no-project --python 3.12 python -m unittest discover -k test_name       # the tests of that name
```

Changes are verified locally with the `verify-ml-setup` skill (`.claude/skills/verify-ml-setup`): both suites
and a dry run on macOS, and in a Linux VM, for a fresh user each time, an install with the network closed off
that must stop with a report, the install that continues it, `check`, a rerun that must change nothing, `status` and
`uninstall`. Its `scripts/clean.sh` runs the README command in empty containers of six Linux families, and `scripts/closed.sh` the setup in
containers without a way out. On Windows the same runs in a Windows VM over SSH (its `scripts/windows.sh`: both suites, a hook
started as the setup registers it, the install). That VM runs for a release only: `.githooks/release vX.Y.Z` puts
the suites through it on `origin/main`'s commit (starting the VM itself, `git config verify.windowsVm`, UTM) and tags
and pushes the version only when they pass; the pre-push hook refuses a `v` tag on a commit without such a run. A
push of anything else runs nothing on Windows and says nothing about it.
`.githooks/windows-check <commit>` runs the suites on any commit by hand. `tests/test_resilience.py`
makes every external command of a full install fail, hang or get Ctrl+C in turn and checks that a rerun brings
the machine to the same state as an install that never failed. Codex, signed-in agents, the GitHub MCP server and the answers to conflicts are covered by the
scenario tests with a simulated command line, not by a real install.
