# Install without network

On a clean machine with every download failing, the wizard stops at a step within minutes, with a verdict, the reason and what
to do; no traceback, nothing hanging. With the programs already there a native install goes to its end without what it could not
download. Behind a proxy with mirrors everything is installed.

## Sub-features

- Exit code 2 (stopped) or 3 (partial), never a hang.
- `Сделай вручную:` with a hint; the next run continues the stopped one.

## How to get to it (user POV)

A laptop on a train: `setup.sh` with no network.

## Driving it with linux.sh

`VERIFY_LIMA_VM=<vm> scripts/linux.sh offline tests/ci-answers.json`. `tests/ci_e2e.py offline` points every
download at a closed local port through the proxy variables. Proof: `offline: exit 0` and `ci_e2e offline (...):
ok` in `offline.log`.

## Driving it with closed.sh

`scripts/closed.sh` runs two containers side by side. `none`: programs and no network; the report names StateM and the skill, a
switch to classic is refused and changes no file, and with StateM and the MCP servers unticked `check` leaves only the sign-ins.
`mirrors`: a proxy with its own certificate authority in front of mirrors, the original addresses closed, set up as README's
"Closed networks" says. Proof: `mirrors: ok` and `none: ok` in `summary.txt`; `mirrors-gate.log` counts the refused addresses.

## Gotchas

- On Windows the PowerShell installers ignore proxy variables, so there the stop comes later (git, uv).
