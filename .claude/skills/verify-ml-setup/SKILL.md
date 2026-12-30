---
name: verify-ml-setup
description: Prove that the ml-setup wizard works the way a new person meets it - a fresh Linux user in a Lima VM and a throwaway home on macOS - by driving setup.sh and the CI end-to-end script, and keep the evidence. Use before publishing a change to the wizard, its layers or its hooks, and whenever "it works on my machine" is the only proof. GitHub CI is not a proof for this repository.
---

# Verify ml-setup

The wizard changes a person's home folder, so it is proven on homes that are not yours: a new user in a Lima VM
(Linux) and a throwaway `HOME` on this Mac. Every run leaves its logs and a summary in
`/tmp/verify-ml-setup/<time>-<platform>/`; the cleanup removes what the run created and never the evidence.

## Doctor

Run first, and again whenever a run fails strangely:

```sh
VERIFY_LIMA_VM=<vm> .claude/skills/verify-ml-setup/scripts/doctor.sh
```

It is read-only. It shows the checkout, the tools on this Mac, the VM state, what the VM can reach
(`github.com`, `astral.sh`, `registry.npmjs.org`, `claude.ai`, `chatgpt.com`), passwordless sudo, and whether
bubblewrap/socat are there for reviewers that confirm findings by a run. A host the VM cannot reach limits what a
run can prove: without `claude.ai` the Claude Code install stops at its download, so prove the Claude path up to
that step and the Codex path in full. Say which hosts were unreachable in the report.

## Launch

- Linux: `limactl list` names the VMs; pick one meant for throwaway checks and set `VERIFY_LIMA_VM`. Each run
  creates a user `mlverify<time>` with passwordless sudo (as on a CI runner), copies this checkout with its `.git`
  into the user's home, installs uv there, and removes the user afterwards. Two runs at once use two users; do not
  run them in a VM another session is using for something else.
- macOS: a throwaway `HOME`, `XDG_CONFIG_HOME` and `CODEX_HOME` under `/tmp/verify-ml-setup/`; uv keeps its real
  cache. Only `--dry-run` runs here: a real install on macOS would install programs system-wide (Homebrew).
- Windows: a Windows 11 VM (UTM on Apple Silicon) with OpenSSH Server, Git for Windows, Python 3.12 and uv
  (winget). Set `VERIFY_WINDOWS=<user>@<host>` and, when the key is not `~/.ssh/winvm`, `VERIFY_WINDOWS_KEY`. Each
  run copies this checkout to `%USERPROFILE%\verify-<time>` and removes it afterwards. `hooks` starts a hook the
  way the setup registers it, without PYTHONUTF8: that is how a hook once crashed on Windows and let every command
  through. `install` runs the real wizard for the VM's user with both agents, and starts the installed gate of each with its
  command on record: take a UTM snapshot before it and roll back after.

## Drive

```sh
VERIFY_LIMA_VM=<vm> .claude/skills/verify-ml-setup/scripts/linux.sh all tests/ci-answers-codex.json
VERIFY_LIMA_VM=<vm> .claude/skills/verify-ml-setup/scripts/linux.sh offline tests/ci-answers.json
.claude/skills/verify-ml-setup/scripts/clean.sh
.claude/skills/verify-ml-setup/scripts/closed.sh
.claude/skills/verify-ml-setup/scripts/macos.sh unit
.claude/skills/verify-ml-setup/scripts/macos.sh dry-run
uv run .claude/skills/verify-ml-setup/scripts/plan_form.py
VERIFY_WINDOWS=<user>@<host> .claude/skills/verify-ml-setup/scripts/windows.sh all
```

`linux.sh` scenarios: `unit` (unit and hook tests), `offline` (install with the network closed off must stop
with a verdict and a hint), `install` (install, `check`, a rerun that changes nothing, `status`, `uninstall`), `all`.
`clean.sh` runs the README command in Docker containers that have nothing: Ubuntu, Fedora, AlmaLinux, openSUSE, Alpine, Debian.
`closed.sh` installs in Docker containers without a way out: behind a proxy with mirrors only, and with no network at all.
Each is one feature of `features/`; read the feature file before claiming it works.

`plan_form.py` opens a real Claude Code window with this machine's installed setup and tells where a plan is approved: it
passes only when the plan and its buttons are in the chat and the side pane holds the approved steps alone. Run it after an
install that touches plugins, panes or rule 41, and after a Claude Code update that changes plan mode: no unit test sees
that interface. It uses a little of the account's limit.

## Evidence

A proof is the summary plus the logs of the same run: the commit, the answers file, each scenario's exit code, the
wizard's verdict lines (`✔ Сетап установлен`, `⚠`, `✖`) and the test totals. Exercise the real user path
(`setup.sh`, `tests/ci_e2e.py`), never internal functions. A dry run proves only the plan: check that the
throwaway home got no setup files (`dry-run-files.txt` is empty).

## Cleanup

Automatic at the end of each script, also after a failure: the Linux user, its home, its processes and its
sudoers entry; the throwaway macOS home; the containers of `clean.sh` and `closed.sh`, and the images they downloaded. The VM itself and `/tmp/verify-ml-setup/` stay.
