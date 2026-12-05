#!/bin/bash
# Read-only: is this machine ready to verify ml-setup? Prints one line per check and what limits a run.
#
#   VERIFY_LIMA_VM=<vm> .claude/skills/verify-ml-setup/scripts/doctor.sh
set -u
REPO=$(cd "$(dirname "$0")/../../../.." && pwd)
echo "checkout: $(git -C "$REPO" rev-parse --short HEAD), $(git -C "$REPO" status --porcelain | wc -l | tr -d ' ') uncommitted files"
for tool in python3 git uv limactl claude codex; do
  printf '%-8s %s\n' "$tool" "$(command -v "$tool" || echo MISSING)"
done
if [ -z "${VERIFY_LIMA_VM:-}" ]; then
  echo "VERIFY_LIMA_VM is not set: Linux runs need a Lima VM (limactl list)"
  exit 0
fi
limactl list 2>/dev/null | awk -v vm="$VERIFY_LIMA_VM" 'NR==1 || $1==vm'
if limactl list 2>/dev/null | awk -v vm="$VERIFY_LIMA_VM" '$1==vm && $2=="Running" {found=1} END {exit !found}'; then
  # What the VM can reach decides which install paths a run can prove.
  limactl shell "$VERIFY_LIMA_VM" -- bash -c '
    for host in github.com astral.sh registry.npmjs.org claude.ai chatgpt.com; do
      printf "network %-20s %s\n" "$host" "$(code=$(curl -sS -o /dev/null -m 8 -w "%{http_code}" https://$host/ 2>/dev/null); [ "${code:-000}" = 000 ] && echo unreachable || echo "$code")"
    done
    printf "sudo     %s\n" "$(sudo -n true 2>/dev/null && echo "passwordless for $(whoami)" || echo "needs a password")"
    printf "sandbox  %s\n" "$(command -v bwrap >/dev/null && command -v socat >/dev/null && echo "bubblewrap and socat present" || echo "no bubblewrap/socat: reviewers there cannot confirm findings by a run")"'
else
  echo "VM $VERIFY_LIMA_VM is not running: limactl start $VERIFY_LIMA_VM"
fi
