"""End-to-end run on a clean CI machine: install, an idempotent second run, status, uninstall.

    python tests/ci_e2e.py

Runs the real wizard (real Claude Code installer, MCP and plugin commands) with tests/ci-answers.json.
Meant for disposable CI runners only: it changes the home directory of the user running it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
ANSWERS = REPOSITORY / "tests" / "ci-answers.json"
CLAUDE_MD = Path.home() / ".claude" / "CLAUDE.md"
MARKER = "<!-- ml-setup:start -->"


def wizard(*arguments: str) -> str:
    result = subprocess.run([sys.executable, "-m", "ml_setup", *arguments], cwd=REPOSITORY, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", env={**os.environ, "PYTHONUTF8": "1"}, check=False)
    output = result.stdout + result.stderr
    print(f"$ ml_setup {' '.join(arguments)} -> {result.returncode}\n{output}")
    if result.returncode != 0:
        raise SystemExit(f"wizard {arguments} failed")
    return output


def changed_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.strip().startswith(("- создан", "- обновлен", "- удален"))]


def main() -> int:
    if os.environ.get("CI") != "true":
        raise SystemExit("ci_e2e.py changes the home directory; it runs on CI runners only")
    wizard("install", "--answers", str(ANSWERS), "--yes", "--verbose")
    assert MARKER in CLAUDE_MD.read_text(encoding="utf-8"), "rules block missing after install"
    settings = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["permissions"]["defaultMode"] == "auto"
    assert any("phase_context.py" in hook["command"] for groups in settings["hooks"].values() for group in groups for hook in group["hooks"])
    second = wizard("install", "--answers", str(ANSWERS), "--yes")
    assert changed_lines(second) == [], f"second run changed files: {changed_lines(second)}"
    status = wizard("status")
    assert "Сетап вручную не менялся." in status, "status reports hand edits right after an install"
    wizard("uninstall", "--yes")
    assert MARKER not in (CLAUDE_MD.read_text(encoding="utf-8") if CLAUDE_MD.exists() else ""), "rules block left after uninstall"
    assert not (Path.home() / ".claude" / "phases" / "plan.md").exists(), "phase files left after uninstall"
    print("ci_e2e: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
