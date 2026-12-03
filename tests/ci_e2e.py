"""End-to-end run on a clean CI machine: install, an idempotent second run, status, uninstall.

    python tests/ci_e2e.py [ANSWERS]     # default tests/ci-answers.json (Claude Code); ci-answers-codex.json: Codex only

Runs the real wizard (real agent installers, MCP and plugin commands) with the answers file.
Meant for disposable CI runners only: it changes the home directory of the user running it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
HOME = Path.home()
CODEX = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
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


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def hook_commands(path: Path) -> list[str]:
    data = json.loads(text(path) or "{}")
    return [hook["command"] for groups in data.get("hooks", {}).values() for group in groups for hook in group["hooks"]]


def codex_servers() -> set[str]:
    return set(tomllib.loads(text(CODEX / "config.toml")).get("mcp_servers", {}))


def check_installed(agents: list[str]) -> None:
    claude_rules, codex_rules = HOME / ".claude" / "CLAUDE.md", CODEX / "AGENTS.md"
    assert (MARKER in text(claude_rules)) == ("claude" in agents), "Claude rules block does not match the agents"
    assert (MARKER in text(codex_rules)) == ("codex" in agents), "Codex rules block does not match the agents"
    settings = HOME / ".claude" / "settings.json"
    if "claude" in agents:
        assert json.loads(text(settings))["permissions"]["defaultMode"] == "auto"
        for script in ("phase_context.py", "review_gate.py"):
            assert any(script in command for command in hook_commands(settings)), f"{script} hook missing"
        data = json.loads(text(settings))
        assert data["tui"] == "fullscreen", "fullscreen layout missing"
        assert {"bg-watch@ml-setup", "plan-pane@ml-setup"} <= set(data.get("enabledPlugins", {})), data.get("enabledPlugins")
    else:
        assert not any("phase_context.py" in command for command in hook_commands(settings)), "Claude hooks without Claude"
    if "codex" in agents:
        assert {"context7", "playwright", "chrome-devtools", "excalidraw"} <= codex_servers(), f"Codex MCP: {codex_servers()}"
        for skill in ("use-statem", "code-review-skill"):
            assert (CODEX / "skills" / skill / "SKILL.md").is_file(), f"Codex skill {skill} missing"
        assert any("review_gate.py" in command for command in hook_commands(CODEX / "hooks.json")), "Codex review gate missing"
    for hooks in (HOME / ".claude" / "settings.json", CODEX / "hooks.json"):
        for command in hook_commands(hooks):
            if '"' in command:  # the setup's own hooks: "python" -I -S "script"
                assert Path(command.rsplit('"', 2)[-2]).is_file(), f"hook script missing: {command}"
    # Phase rules, review evidence and StateM are shared: the Codex rules point at them too.
    for relative in ("phases/plan.md", "hooks/review_evidence.py", "hooks/review_checklist.md", "statem/dev-task.yaml"):
        assert (HOME / ".claude" / relative).is_file(), f"{relative} missing"
    assert any((HOME / ".local" / "bin" / name).is_file() for name in ("statem", "statem.cmd")), "statem missing"


def check_removed() -> None:
    assert MARKER not in text(HOME / ".claude" / "CLAUDE.md"), "Claude rules block left after uninstall"
    assert MARKER not in text(CODEX / "AGENTS.md"), "Codex rules block left after uninstall"
    assert not (HOME / ".claude" / "phases" / "plan.md").exists(), "phase files left after uninstall"
    assert not {"context7", "playwright"} & codex_servers(), f"Codex MCP left after uninstall: {codex_servers()}"
    for skill in ("use-statem", "code-review-skill"):
        assert not (CODEX / "skills" / skill / "SKILL.md").exists(), f"Codex skill {skill} left after uninstall"


def main() -> int:
    if os.environ.get("CI") != "true":
        raise SystemExit("ci_e2e.py changes the home directory; it runs on CI runners only")
    answers = Path(sys.argv[1]) if len(sys.argv) > 1 else REPOSITORY / "tests" / "ci-answers.json"
    agents = json.loads(answers.read_text(encoding="utf-8"))["agents"]
    wizard("install", "--answers", str(answers), "--yes", "--verbose")
    check_installed(agents)
    second = wizard("install", "--answers", str(answers), "--yes")
    assert changed_lines(second) == [], f"second run changed files: {changed_lines(second)}"
    status = wizard("status")
    assert "Сетап вручную не менялся." in status, "status reports hand edits right after an install"
    wizard("uninstall", "--yes")
    check_removed()
    print(f"ci_e2e ({', '.join(agents)}): ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
