"""End-to-end run on a clean CI machine: an install without network that must stop with a report, the install
that continues it, an idempotent second run, status, uninstall.

    python tests/ci_e2e.py offline [ANSWERS]  # a clean runner without network: the setup stops with a report
    python tests/ci_e2e.py [ANSWERS]          # the install that continues it, a rerun, status, uninstall
    ANSWERS: default tests/ci-answers.json (Claude Code); ci-answers-codex.json: Codex only; ci-answers-both.json: both

Runs the real wizard (real agent installers, MCP and plugin commands) with the answers file.
Meant for disposable CI runners only: it changes the home directory of the user running it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
HOME = Path.home()
CODEX = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
MARKER = "<!-- ml-setup:start -->"
# Every download goes to a closed local port: git, uv, npm, curl and gh fail at once instead of reaching the net.
OFFLINE = {name: "http://127.0.0.1:9" for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")}
OFFLINE_LIMIT = 600
# What the report says, in the language of the answers file.
SAYS = {
    "stopped": {"ru": "✖ Сетап остановлен на шаге", "en": "✖ The setup stopped at the step"},
    "partial": {"ru": "⚠ Сетап установлен частично", "en": "⚠ The setup is installed in part"},
    "hints": {"ru": "Сделай вручную:", "en": "Do by hand:"},
    "installed": {"ru": "✔ Сетап установлен", "en": "✔ The setup is installed"},
    "nothing changed": {"ru": "Изменено: ничего, все уже было настроено", "en": "Changed: nothing, everything was set up already"},
    "left": {"ru": "⚠ Осталось: ", "en": "⚠ Left: "},
    "a new terminal": {"ru": "новый терминал не находит ", "en": "a new terminal does not find "},
    "a sign-in": {"ru": "вход в ", "en": "the sign-in to "},
    "no hand edits": {"ru": "Сетап вручную не менялся.", "en": "Nobody changed the setup by hand."},
}
LANGUAGE = "ru"


# The skills the catalog ships, read from it: a list kept here drifted from it.
CATALOG = json.loads((REPOSITORY / "skills" / "catalog.json").read_text(encoding="utf-8"))
CATALOG_SKILLS = tuple(entry["name"] for entry in CATALOG)

def says(what: str) -> str:
    return SAYS[what][LANGUAGE]


def wizard(*arguments: str, expect: tuple[int, ...] = (0,), extra_env: dict[str, str] | None = None) -> str:
    environment = {**os.environ, "PYTHONUTF8": "1", **(extra_env or {})}
    result = subprocess.run([sys.executable, "-m", "ml_setup", *arguments], cwd=REPOSITORY, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", env=environment, check=False)
    output = result.stdout + result.stderr
    print(f"$ ml_setup {' '.join(arguments)} -> {result.returncode}\n{output}")
    if result.returncode not in expect:
        raise SystemExit(f"wizard {arguments} ended with {result.returncode}, expected {expect}")
    assert "Traceback" not in output, "a traceback reached the screen"
    return output


def install_without_network(answers: Path) -> None:
    """A clean machine without network: the setup must stop at a step with a report and a hint, quickly."""
    started = time.monotonic()
    output = wizard("install", "--answers", str(answers), "--yes", expect=(2, 3), extra_env=OFFLINE)
    elapsed = time.monotonic() - started
    assert elapsed < OFFLINE_LIMIT, f"the setup without network took {elapsed:.0f} s"
    assert says("stopped") in output or says("partial") in output, "no verdict"
    assert says("hints") in output, "no hint what to do"


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def hook_commands(path: Path) -> list[str]:
    data = json.loads(text(path) or "{}")
    return [hook["command"] for groups in data.get("hooks", {}).values() for group in groups for hook in group["hooks"]]


def codex_servers() -> set[str]:
    return set(tomllib.loads(text(CODEX / "config.toml")).get("mcp_servers", {}))


def claude_servers() -> set[str]:
    return set(json.loads(text(Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME) / ".claude.json") or "{}").get("mcpServers", {}))


def shell_of(agent: str) -> list[str]:
    """What the agent starts its hooks with: sh, on Windows Git Bash (Claude Code) and PowerShell (Codex)."""
    if os.name != "nt":
        return ["sh", "-c"]
    if agent == "codex":
        return ["powershell", "-NoProfile", "-Command"]
    return [str(Path(shutil.which("git")).parent.parent / "bin" / "bash.exe"), "-c"]


def check_push_refused(agent: str, hooks: Path) -> None:
    """The installed review gate, started by its command on record, refuses a push to main."""
    groups = json.loads(text(hooks))["hooks"]["PreToolUse"]
    command = next(hook["command"] for group in groups for hook in group["hooks"] if "review_gate.py" in hook["command"])
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git push origin main"}, "cwd": str(REPOSITORY)}
    done = subprocess.run([*shell_of(agent), command], input=json.dumps(event), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=REPOSITORY, timeout=60, check=False)
    print(f"$ {agent}: {command} -> {done.returncode}\n{done.stdout}{done.stderr}")
    assert done.returncode == 0, f"the {agent} hook failed"
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", f"the {agent} hook let a push to main through"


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
        assert {"bg-watch@ml-setup", "task-pane@ml-setup"} <= set(data.get("enabledPlugins", {})), data.get("enabledPlugins")
        assert {"context7", "playwright"} <= claude_servers(), f"Claude Code MCP: {claude_servers()}"
        check_push_refused("claude", settings)
    else:
        assert not any("phase_context.py" in command for command in hook_commands(settings)), "Claude hooks without Claude"
    if "codex" in agents:
        assert {"context7", "playwright"} <= codex_servers(), f"Codex MCP: {codex_servers()}"
        for skill in ("use-statem", "mode", *CATALOG_SKILLS):
            assert (CODEX / "skills" / skill / "SKILL.md").is_file(), f"Codex skill {skill} missing"
        for entry in CATALOG:  # a folder of a larger repository carries that repository's license
            if entry.get("license"):
                assert (CODEX / "skills" / entry["name"] / "LICENSE").is_file(), f"Codex skill {entry['name']} without its license"
        check_push_refused("codex", CODEX / "hooks.json")
    for hooks in (HOME / ".claude" / "settings.json", CODEX / "hooks.json"):
        for command in hook_commands(hooks):
            if '"' in command:  # the setup's own hooks: "python" -X utf8 -I -S "script"
                assert Path(command.rsplit('"', 2)[-2]).is_file(), f"hook script missing: {command}"
    # Phase rules, review evidence and StateM are shared: the Codex rules point at them too.
    for relative in ("phases/plan.md", "hooks/review_evidence.py", "hooks/review_checklist.md", "statem/dev-task.yaml"):
        assert (HOME / ".claude" / relative).is_file(), f"{relative} missing"
    assert any((HOME / ".local" / "bin" / name).is_file() for name in ("statem", "statem.cmd")), "statem missing"


def check_removed() -> None:
    assert MARKER not in text(HOME / ".claude" / "CLAUDE.md"), "Claude rules block left after uninstall"
    assert MARKER not in text(CODEX / "AGENTS.md"), "Codex rules block left after uninstall"
    assert not (HOME / ".claude" / "phases" / "plan.md").exists(), "phase files left after uninstall"
    for clone in ("statem/src", "ml-setup/skills/code-review-skill"):
        assert not (HOME / ".local" / "share" / clone).exists(), f"{clone} left after uninstall"
    left = {"context7", "playwright"} & (codex_servers() | claude_servers())
    assert not left, f"MCP servers left after uninstall: {left}"
    for skill in ("use-statem", "mode", *CATALOG_SKILLS):
        assert not any(path.is_file() for path in (CODEX / "skills" / skill).rglob("*")), f"Codex skill {skill} left after uninstall"


def main() -> int:
    if os.environ.get("CI") != "true":
        raise SystemExit("ci_e2e.py changes the home directory; it runs on CI runners only")
    arguments = sys.argv[1:]
    offline = bool(arguments) and arguments[0] == "offline"
    arguments = arguments[1:] if offline else arguments
    answers = Path(arguments[0]) if arguments else REPOSITORY / "tests" / "ci-answers.json"
    global LANGUAGE
    data = json.loads(answers.read_text(encoding="utf-8"))
    agents, LANGUAGE = data["agents"], data.get("language", "ru")
    if offline:
        install_without_network(answers)
        print(f"ci_e2e offline ({', '.join(agents)}): ok")
        return 0
    first = wizard("install", "--answers", str(answers), "--yes", "--verbose")
    assert says("installed") in first, "no success verdict after the continued install"
    check_installed(agents)
    # Nobody signs in on such a machine: everything else works.
    checked = wizard("check", expect=(1,))
    left = next(line for line in checked.splitlines() if line.startswith(says("left"))).removeprefix(says("left")).split("; ")
    # On Windows the setup only tells the person what to add to PATH.
    expected = (says("a sign-in"), *([says("a new terminal")] if os.name == "nt" else []))
    assert all(item.startswith(expected) for item in left), f"check leaves more than the sign-ins: {left}"
    rules = text(HOME / ".claude" / "CLAUDE.md") + text(CODEX / "AGENTS.md")
    assert (re.search("[\u0400-\u04ff]", rules) is not None) == (LANGUAGE == "ru"), f"rules not in {LANGUAGE}"
    second = wizard("install", "--answers", str(answers), "--yes")
    assert says("nothing changed") in second, "the second run changed something"
    status = wizard("status")
    assert says("no hand edits") in status, "status reports hand edits right after an install"
    if "codex" in agents:
        classic = text(CODEX / "AGENTS.md")
        wizard("mode", "native", "--agent", "codex")
        assert "codex review" in text(CODEX / "AGENTS.md")
        assert (CODEX / "rules/ml-setup.rules").is_file()
        assert not any("task_gate.py" in command for command in hook_commands(CODEX / "hooks.json"))
        wizard("mode", "classic", "--agent", "codex")
        assert text(CODEX / "AGENTS.md") == classic
        assert not (CODEX / "rules/ml-setup.rules").exists()
        check_installed(agents)
    wizard("uninstall", "--yes")
    check_removed()
    print(f"ci_e2e ({', '.join(agents)}): ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
