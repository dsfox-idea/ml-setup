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

`VERIFY_LIMA_VM=<vm> scripts/linux.sh install tests/ci-answers-codex.json` (or `tests/ci-answers.json` for Claude Code). Proof: `install: exit 0` in the
summary, `✔ Сетап установлен` in `install.log`, `ci_e2e (codex): ok`.

## Gotchas

- Where `claude.ai` does not answer (the Lima VM cannot resolve it), the official installer fails and the wizard
  takes Claude Code from the npm registry: `install.log` has `official Claude installer failed, trying the npm
  registry` and `claude from https://registry.npmjs.org/...`. Signing in to Claude still needs claude.ai, so a VM
  run checks the install, not the login.
- A user without passwordless sudo stops at Node.js (NodeSource asks for a password).
