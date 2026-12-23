#!/bin/bash
# Checks ml-setup in a Windows VM over SSH, the way a person on Windows runs it.
#
#   VERIFY_WINDOWS=<user>@<host> [VERIFY_WINDOWS_KEY=~/.ssh/<key>] .claude/skills/verify-ml-setup/scripts/windows.sh <scenario> [answers file]
#
# Scenarios: unit (both suites, as the pre-push hook runs them), hooks (a hook started the way the setup registers
# it denies a push to main in Russian, without PYTHONUTF8), install (the end-to-end script: install without network,
# install, rerun, status, uninstall), all. Answers default to tests/ci-answers-codex.json.
# install runs the real wizard for the VM's user (CI=true lets ci_e2e change that home): keep the VM disposable and
# take a UTM snapshot to roll back to.
# The VM needs OpenSSH Server with this key, Git for Windows, Python 3.12 and uv (winget). The checkout is copied to
# %USERPROFILE%\verify-<time> and removed afterwards. Evidence goes to /tmp/verify-ml-setup/<time>-windows/.
set -u
REPO=$(cd "$(dirname "$0")/../../../.." && pwd)
HOST=${VERIFY_WINDOWS:?set VERIFY_WINDOWS to <user>@<host> of the Windows VM}
KEY=${VERIFY_WINDOWS_KEY:-$HOME/.ssh/winvm}
SCENARIO=${1:?scenario: unit, hooks, install or all}
case "$SCENARIO" in unit|hooks|install|all) ;; *) echo "unknown scenario $SCENARIO: unit, hooks, install or all" >&2; exit 2 ;; esac
ANSWERS=${2:-tests/ci-answers-codex.json}
STAMP=$(date +%Y%m%d-%H%M%S)
EVIDENCE=${WINDOWS_CHECK_LOGS:-/tmp/verify-ml-setup}/$STAMP-windows
COPY="verify-$STAMP"
mkdir -p "$EVIDENCE"

# A VM that no longer answers ends the connection in a minute: neither a suite nor the cleanup waits for it forever.
win() { ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "$HOST" "$@"; }

cleanup() {
  rm -rf "$SNAPSHOT"
  win "rmdir /s /q %USERPROFILE%\\$COPY" >/dev/null 2>&1
  echo "cleanup: %USERPROFILE%\\$COPY removed; evidence in $EVIDENCE"
}

win "ver" >/dev/null 2>&1 || { echo "no SSH to $HOST with $KEY" | tee "$EVIDENCE/summary.txt"; exit 1; }
# The commit alone (VERIFY_COMMIT, default HEAD) as a repository of its own: `git archive` of that revision, then a
# fresh one-commit repository, so the launcher tests can clone it and nothing else (other branches, uncommitted or
# ignored files) leaves the machine. GIT_DIR and the like of a push from a worktree must not reach these commands.
# COPYFILE_DISABLE keeps macOS ._* files out.
REVISION=$(git -C "$REPO" rev-parse "${VERIFY_COMMIT:-HEAD}") || exit 1
SNAPSHOT=$(mktemp -d)
trap cleanup EXIT  # before the copies are made: a run stopped meanwhile leaves none
mkdir "$SNAPSHOT/copy"
git -C "$REPO" archive "$REVISION" | tar -x -C "$SNAPSHOT/copy" \
  && env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_OBJECT_DIRECTORY -u GIT_COMMON_DIR sh -c '
       cd "$1" && git init -q && git add -A && git -c user.name=verify -c user.email=verify@localhost commit -qm "$2"' _ "$SNAPSHOT/copy" "$REVISION" \
  || { echo "cannot make a copy of $REVISION" | tee "$EVIDENCE/summary.txt"; exit 1; }
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -C "$SNAPSHOT/copy" -cf - . |
  win "mkdir %USERPROFILE%\\$COPY && tar -x -f - -C %USERPROFILE%\\$COPY" || exit 1

in_vm() {  # runs a cmd.exe command in the copy, logs to the evidence folder, echoes the exit code
  local name=$1; shift
  win "cd /d %USERPROFILE%\\$COPY && $*" > "$EVIDENCE/$name.log" 2>&1
  echo $?
}

{
  echo "commit ${REVISION:0:7}"
  echo "windows $(win ver 2>/dev/null | tr -d '\r' | grep -v '^$')"
  echo "answers $ANSWERS"
} > "$EVIDENCE/summary.txt"

if [[ "$SCENARIO" == unit || "$SCENARIO" == all ]]; then
  # PYTHONUTF8 as in the pre-push hook: the wizard always runs with it (setup.ps1), the hooks with -X utf8.
  echo "unit wizard $(in_vm unit-wizard 'set PYTHONUTF8=1&& uv run --no-project --python 3.12 python -m unittest discover -s tests')" >> "$EVIDENCE/summary.txt"
  echo "unit hooks $(in_vm unit-hooks 'set PYTHONUTF8=1&& uv run --no-project --python 3.12 python -m unittest discover -s layers/core/hooks')" >> "$EVIDENCE/summary.txt"
fi
if [[ "$SCENARIO" == hooks || "$SCENARIO" == all ]]; then
  # No PYTHONUTF8: the agent starts a hook as the setup registered it, and its pipe is in the ANSI code page.
  printf '%s' '{"tool_name": "Bash", "tool_input": {"command": "git push origin main"}, "cwd": "."}' |
    win "cd /d %USERPROFILE%\\$COPY && uv run --no-project --python 3.12 python -X utf8 -I -S layers/core/hooks/review_gate.py" \
    > "$EVIDENCE/hooks.log" 2>&1
  if LC_ALL=C grep -q '"permissionDecision": "deny"' "$EVIDENCE/hooks.log" && grep -q 'заблокирован' "$EVIDENCE/hooks.log"; then
    echo "hooks deny 0" >> "$EVIDENCE/summary.txt"
  else
    echo "hooks deny 1" >> "$EVIDENCE/summary.txt"
  fi
fi
if [[ "$SCENARIO" == install || "$SCENARIO" == all ]]; then
  echo "install offline $(in_vm install-offline "set PYTHONUTF8=1&& set CI=true&& uv run --no-project --python 3.12 python tests/ci_e2e.py offline $ANSWERS")" >> "$EVIDENCE/summary.txt"
  echo "install $(in_vm install "set PYTHONUTF8=1&& set CI=true&& uv run --no-project --python 3.12 python tests/ci_e2e.py $ANSWERS")" >> "$EVIDENCE/summary.txt"
fi
cat "$EVIDENCE/summary.txt"
! grep -Eq ' [1-9][0-9]*$' "$EVIDENCE/summary.txt"
