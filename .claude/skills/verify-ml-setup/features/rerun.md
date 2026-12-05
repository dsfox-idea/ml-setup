# A rerun that changes nothing

Running setup again on a machine where it is installed changes no file, server or plugin.

## Sub-features

- Report line `Изменено: ничего, все уже было настроено`.

## How to get to it (user POV)

`~/ml-setup/setup.sh` a second time, choosing nothing to change.

## Driving it with linux.sh

Part of `scripts/linux.sh install`: `tests/ci_e2e.py` runs install twice and fails when the second report changed
something. Proof: `install: exit 0` and no `the second run changed something` in `install.log`.

## Gotchas

- A step that reports a note as a change (a kept server, a kept plugin) breaks this; notes must not count.
