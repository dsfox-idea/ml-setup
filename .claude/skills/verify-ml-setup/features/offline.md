# Install without network stops with a report

With every download failing, the wizard stops at a step within minutes, with a verdict, the reason and what to do;
no traceback, nothing hanging.

## Sub-features

- Exit code 2 (stopped) or 3 (partial), never a hang.
- `Сделай вручную:` with a hint; the next run continues the stopped one.

## How to get to it (user POV)

A laptop on a train: `setup.sh` with no network.

## Driving it with linux.sh

`VERIFY_LIMA_VM=<vm> scripts/linux.sh offline tests/ci-answers.json`. `tests/ci_e2e.py offline` points every
download at a closed local port through the proxy variables. Proof: `offline: exit 0` and `ci_e2e offline (...):
ok` in `offline.log`.

## Gotchas

- On Windows the PowerShell installers ignore proxy variables, so there the stop comes later (git, uv).
