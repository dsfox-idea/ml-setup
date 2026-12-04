# First install

The setup on a machine that never had it: programs, files and hooks, rules, settings, StateM, MCP servers,
plugins (Claude Code), sign-ins last.

## Sub-features

- Claude Code answers (`tests/ci-answers.json`) and Codex answers (`tests/ci-answers-codex.json`).
- A continued install: the run after a stopped one (the `offline` scenario first) says it continues.

## How to get to it (user POV)

`curl … setup.sh | sh` or `~/ml-setup/setup.sh`; here `tests/ci_e2e.py` runs `python -m ml_setup install
--answers <file> --yes --verbose` the same way.

## Driving it with linux.sh

`VERIFY_LIMA_VM=<vm> scripts/linux.sh install tests/ci-answers-codex.json`. Proof: `install: exit 0` in the
summary, `✔ Сетап установлен` in `install.log`, `ci_e2e (codex): ok`.

## Gotchas

- The Claude Code installer needs `claude.ai`; a VM without it stops at `Программы` with the curl error. That is
  the right behaviour, not a pass of the Claude path.
- A user without passwordless sudo stops at Node.js (NodeSource asks for a password).
