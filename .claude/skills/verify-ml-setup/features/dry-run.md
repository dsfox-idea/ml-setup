# Dry run plans without changing anything

`setup.sh --dry-run` shows the plan and the commands it would run, and writes nothing to the home folder.

## Sub-features

- `План (--dry-run, ничего не изменено):` and an `Изменится:` line.
- Its log goes to a temporary file of its own, not to the config folder.

## How to get to it (user POV)

`~/ml-setup/setup.sh --dry-run` before deciding.

## Driving it with macos.sh

`scripts/macos.sh dry-run` with a throwaway HOME. Proof: exit 0, `План` in `dry-run.log`, and an empty
`dry-run-files.txt` (no CLAUDE.md, AGENTS.md or ledger in the throwaway home).

## Gotchas

- Programs that are missing on this Mac are only planned, so later steps show what they would do with them.
