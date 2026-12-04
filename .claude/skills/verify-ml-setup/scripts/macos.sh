#!/bin/bash
# Drives the ml-setup wizard on this Mac without touching the real home: a throwaway HOME, config and Codex home.
#
#   .claude/skills/verify-ml-setup/scripts/macos.sh <scenario> [answers file]
#
# Scenarios: unit (unit and hook tests in this checkout), dry-run (setup.sh --dry-run as a new person; nothing is
# installed, the plan and the report are checked). Answers default to tests/ci-answers.json.
# Evidence goes to /tmp/verify-ml-setup/<time>-macos/ and stays after the cleanup.
set -u
REPO=$(cd "$(dirname "$0")/../../../.." && pwd)
SCENARIO=${1:?scenario: unit or dry-run}
case "$SCENARIO" in unit|dry-run) ;; *) echo "unknown scenario $SCENARIO: unit or dry-run" >&2; exit 2 ;; esac
ANSWERS=${2:-tests/ci-answers.json}
EVIDENCE=/tmp/verify-ml-setup/$(date +%Y%m%d-%H%M%S)-macos
mkdir -p "$EVIDENCE"
echo "commit $(git -C "$REPO" rev-parse --short HEAD), answers $ANSWERS" > "$EVIDENCE/summary.txt"
status=0

if [ "$SCENARIO" = unit ]; then
  (cd "$REPO" && python3 -m unittest discover -s tests > "$EVIDENCE/unit.log" 2>&1) || status=1
  (cd "$REPO" && python3 -m unittest discover -s layers/core/hooks > "$EVIDENCE/hooks.log" 2>&1) || status=1
fi

if [ "$SCENARIO" = dry-run ]; then
  TEMP_HOME=$(mktemp -d /tmp/verify-ml-setup/home.XXXXXX)
  trap 'rm -rf "$TEMP_HOME"; echo "cleanup: $TEMP_HOME removed; evidence in $EVIDENCE"' EXIT
  # uv keeps its cache and Pythons where they are, so the run does not download them again.
  UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}" UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$HOME/.local/share/uv/python}" \
    HOME="$TEMP_HOME" XDG_CONFIG_HOME="$TEMP_HOME/.config" CODEX_HOME="$TEMP_HOME/.codex" \
    bash -c "cd '$REPO' && uv run --no-project --python 3.12 python -m ml_setup --dry-run --answers '$REPO/$ANSWERS' --yes" \
    > "$EVIDENCE/dry-run.log" 2>&1 || status=1
  # A dry run changes nothing: the throwaway home keeps no setup files.
  find "$TEMP_HOME" -name CLAUDE.md -o -name AGENTS.md -o -name ledger.json > "$EVIDENCE/dry-run-files.txt"
  [ -s "$EVIDENCE/dry-run-files.txt" ] && { echo "dry run wrote setup files" >> "$EVIDENCE/summary.txt"; status=1; }
fi

grep -h -a -E "^(Ran|OK|FAILED)|^План|Изменится|Traceback|Остановлено" "$EVIDENCE"/*.log >> "$EVIDENCE/summary.txt" 2>/dev/null
echo "exit $status" >> "$EVIDENCE/summary.txt"
cat "$EVIDENCE/summary.txt"
exit $status
