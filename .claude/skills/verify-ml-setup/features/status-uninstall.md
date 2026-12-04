# Status and uninstall

`status` shows the setup and any hand edits; `uninstall` takes back what the setup added and returns what it
replaced (the person's own CLAUDE.md / AGENTS.md from .bak).

## Sub-features

- `status` right after an install: `Сетап вручную не менялся.`
- `uninstall --yes`: no rules block, no phase files, no setup MCP servers or Codex skills left.

## How to get to it (user POV)

`~/ml-setup/setup.sh status`, `~/ml-setup/setup.sh uninstall`.

## Driving it with linux.sh

Part of `scripts/linux.sh install` (the end of `tests/ci_e2e.py`). Proof: `install: exit 0`; the script asserts
the removals and fails otherwise.

## Gotchas

- A fresh user has no CLAUDE.md of its own, so the .bak round trip is covered by unit tests
  (`tests/test_resilience.py`), not by this run.
