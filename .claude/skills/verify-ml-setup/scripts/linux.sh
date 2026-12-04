#!/bin/bash
# Drives the ml-setup wizard in a Lima VM as a brand-new user, the way a person on a clean Linux machine would.
#
#   VERIFY_LIMA_VM=<vm> .claude/skills/verify-ml-setup/scripts/linux.sh <scenario> [answers file]
#
# Scenarios: unit (unit and hook tests), offline (install without network must stop with a report),
# install (install, rerun without changes, status, uninstall; the CI end-to-end script), all (unit, then
# offline and install for the given answers file). Answers default to tests/ci-answers-codex.json.
# Evidence goes to /tmp/verify-ml-setup/<time>-linux/ on this machine and stays after the cleanup.
set -u
REPO=$(cd "$(dirname "$0")/../../../.." && pwd)
VM=${VERIFY_LIMA_VM:?set VERIFY_LIMA_VM to the Lima VM to use (limactl list)}
SCENARIO=${1:?scenario: unit, offline, install or all}
case "$SCENARIO" in unit|offline|install|all) ;; *) echo "unknown scenario $SCENARIO: unit, offline, install or all" >&2; exit 2 ;; esac
ANSWERS=${2:-tests/ci-answers-codex.json}
EVIDENCE=/tmp/verify-ml-setup/$(date +%Y%m%d-%H%M%S)-linux
USER_NAME="mlverify$(date +%H%M%S)"
mkdir -p "$EVIDENCE"

cleanup() {
  # Only what this run created: the user's processes, the user with its home, its sudoers entry.
  limactl shell "$VM" -- sudo pkill -u "$USER_NAME" >/dev/null 2>&1
  limactl shell "$VM" -- sudo userdel -r "$USER_NAME" >/dev/null 2>&1
  limactl shell "$VM" -- sudo rm -f "/etc/sudoers.d/$USER_NAME"
  echo "cleanup: user $USER_NAME removed; evidence in $EVIDENCE"
}

limactl start "$VM" >/dev/null 2>&1 || { echo "VM $VM did not start" | tee "$EVIDENCE/summary.txt"; exit 1; }
limactl shell "$VM" -- sudo useradd -m -s /bin/bash "$USER_NAME" || exit 1
trap cleanup EXIT
# Like a CI runner: sudo without a password (apt for Node.js and git).
echo "$USER_NAME ALL=(ALL) NOPASSWD:ALL" | limactl shell "$VM" -- sudo tee "/etc/sudoers.d/$USER_NAME" >/dev/null
# The repository with its .git (the launcher tests clone it); COPYFILE_DISABLE keeps macOS ._* files out.
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -C "$(dirname "$REPO")" --exclude __pycache__ -cf - "$(basename "$REPO")" |
  limactl shell "$VM" -- sudo -u "$USER_NAME" -H bash -c "tar -x -C ~ && mv ~/'$(basename "$REPO")' ~/ml-setup 2>/dev/null; curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1"

in_vm() {  # runs a command as the user in its copy, logs to the evidence folder, echoes the exit code
  local name=$1; shift
  limactl shell "$VM" -- sudo -u "$USER_NAME" -H bash -lc "cd ~/ml-setup && export PATH=\$HOME/.local/bin:\$PATH && $*" \
    > "$EVIDENCE/$name.log" 2>&1
  local code=$?
  echo "$name: exit $code" | tee -a "$EVIDENCE/summary.txt"
  return $code
}

echo "commit $(git -C "$REPO" rev-parse --short HEAD), user $USER_NAME, answers $ANSWERS" > "$EVIDENCE/summary.txt"
status=0
if [ "$SCENARIO" = unit ] || [ "$SCENARIO" = all ]; then
  in_vm unit "uv run --no-project --python 3.12 python -m unittest discover -s tests" || status=1
  in_vm hooks "uv run --no-project --python 3.12 python -m unittest discover -s layers/core/hooks" || status=1
fi
if [ "$SCENARIO" = offline ] || [ "$SCENARIO" = all ]; then
  in_vm offline "CI=true timeout 900 uv run --no-project --python 3.12 python tests/ci_e2e.py offline $ANSWERS" || status=1
fi
if [ "$SCENARIO" = install ] || [ "$SCENARIO" = all ]; then
  in_vm install "CI=true timeout 2400 uv run --no-project --python 3.12 python tests/ci_e2e.py $ANSWERS" || status=1
fi
# Test totals from the test logs; the wizard's verdicts only from the install logs (the tests print simulated failures).
for log in unit hooks; do [ -f "$EVIDENCE/$log.log" ] && grep -h -a -E "^(Ran|OK|FAILED)" "$EVIDENCE/$log.log" >> "$EVIDENCE/summary.txt"; done
for log in offline install; do
  [ -f "$EVIDENCE/$log.log" ] && grep -h -a -E "ci_e2e.*ok|ended with|^(✖|⚠|✔) Сетап" "$EVIDENCE/$log.log" >> "$EVIDENCE/summary.txt"
done
cat "$EVIDENCE/summary.txt"
exit $status
