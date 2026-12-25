# From nothing to ready

The README command on a Linux that has neither git, Node.js nor an agent, and what `check` says afterwards.

## Sub-features

- Five families: Fedora, AlmaLinux, openSUSE and Alpine as root, Debian as a user without `sudo`.
- `setup.sh check`: only the sign-ins are left (on Debian without rights also `gh`), and it exits with 1.
- `check` after a switch to classic starts the core's hooks: a new install is native and has none.
- A second run changes nothing; `uninstall` leaves the shell profiles as they were.

## How to get to it (user POV)

`curl -LsSf …/setup.sh | sh` on a new machine, then `~/ml-setup/setup.sh check`.

## Driving it with clean.sh

`scripts/clean.sh` for all five, `scripts/clean.sh alpine debian` for some. It takes the committed code (HEAD). Proof: `ok`
for every line of `summary.txt`; the wizard's own words are in `<family>-install.log` and `<family>-check.log`.

## Gotchas

- uv's installer puts `. "$HOME/.local/bin/env"` into the profiles. uv stays after `uninstall`, so that line stays too.
- `claude.ai` and `chatgpt.com` may not resolve in a container: the agents then come from the npm registry, and the
  sign-ins are not proven here.
- `bwrap` cannot start inside Docker: `check` shows the sandbox as a note, which does not count as something left.
- `check` greets the MCP servers for real, so the first one downloads the Playwright server from npm.
