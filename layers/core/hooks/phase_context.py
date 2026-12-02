"""Hook: put the rules of a work phase into the context when the phase starts (~/.claude/phases/*.md).

Events (one script, registered for several hook events):
- UserPromptSubmit in plan mode -> plan.md
- PreToolUse Edit/Write/NotebookEdit -> build.md; PostToolUse ExitPlanMode -> build.md and the StateM hint
- PreToolUse Skill code-review/security-review -> review.md
- Workplace work (skills, directories and programs a layer lists in hook_config) -> corporate.md and publish.md
- PreToolUse Bash commit/push/PR -> publish.md (+ review.md): the first such command of a session is denied once
  with the rules as the reason, because PreToolUse context arrives only after the command has run.
- SessionStart compact -> forget what was shown (compaction may drop it); startup -> drop old session ledgers.
Each phase is shown once per session; a phase without a rules file is skipped. Silent in review children
(REVIEW_CHILD). Fail-open.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_config import HookConfig  # noqa: E402
from review_common import ShellCommand  # noqa: E402

HOME = Path.home()
PHASES = HOME / ".claude" / "phases"
LEDGERS = HOME / ".claude" / "state" / "phase-context"
LEDGER_TTL_SECONDS = 14 * 24 * 3600
STATEM_HINT = (
    "План утвержден. Если задача многошаговая, веди ее через StateM: `statem start ~/.claude/statem/dev-task.yaml "
    "--run-id <id> --json`, сохрани план в $STATEM_STATE_DIR/runs/<id>/plan.md (путь покажет `statem cur --json`), "
    "переходы — `statem goto <узел> --yes --json`."
)
CORE_PUBLISH_PROGRAMS = {
    "git": [["commit"], ["push"]],
    "gh": [["pr", "create"], ["pr", "ready"], ["pr", "merge"]],
}
WORKPLACE_PHASES = ["corporate", "publish"]


class PhaseLedger:
    """Which phases this session has already been shown."""

    def __init__(self, session_id: str):
        safe = "".join(char for char in session_id if char.isalnum() or char in "-_") or "unknown"
        self.path = LEDGERS / f"{safe}.json"

    def shown(self) -> set[str]:
        try:
            return set(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return set()

    def add(self, phases: list[str]) -> None:
        LEDGERS.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(sorted(self.shown() | set(phases))), encoding="utf-8")

    def forget(self) -> None:
        self.path.unlink(missing_ok=True)

    @staticmethod
    def prune() -> None:
        if not LEDGERS.is_dir():
            return
        limit = time.time() - LEDGER_TTL_SECONDS
        for ledger in LEDGERS.glob("*.json"):
            if ledger.stat().st_mtime < limit:
                ledger.unlink(missing_ok=True)


class PhaseRouter:
    """Maps a hook payload to the phases it starts and whether the tool call must wait for them."""

    def __init__(self, payload: dict, config: HookConfig | None = None):
        self.payload = payload
        self.config = config or HookConfig()
        self.event = payload.get("hook_event_name", "")
        self.tool = payload.get("tool_name", "")
        self.tool_input = payload.get("tool_input") or {}
        self.cwd = Path(str(payload.get("cwd") or os.getcwd()))

    def phases(self) -> tuple[list[str], bool]:
        """(phases in display order, deny_once)."""
        if self.event == "UserPromptSubmit":
            return (["plan"] if self.payload.get("permission_mode") == "plan" else []), False
        if self.event == "PostToolUse" and self.tool == "ExitPlanMode":
            return ["build"], False
        if self.event != "PreToolUse":
            return [], False
        phases: list[str] = []
        deny_once = False
        if self.tool in ("Edit", "Write", "NotebookEdit"):
            phases.append("build")
        if self.tool == "Skill":
            skill = str(self.tool_input.get("skill", ""))
            if skill in ("code-review", "security-review"):
                phases.append("review")
            if any(skill.startswith(prefix) for prefix in self.config.workplace_skill_prefixes()):
                phases += WORKPLACE_PHASES
        if self.tool == "Bash":
            corporate, publishing = self._bash()
            if corporate:
                phases += WORKPLACE_PHASES
            if publishing:
                phases += ["publish", "review"]
                deny_once = True
        elif self._corporate_path(self._tool_paths()):
            phases += WORKPLACE_PHASES
        return list(dict.fromkeys(phases)), deny_once

    def _bash(self) -> tuple[bool, bool]:
        corporate = publishing = False
        publish_programs = {**CORE_PUBLISH_PROGRAMS, **self.config.publish_programs()}
        for program, directory in ShellCommand(str(self.tool_input.get("command", ""))).programs(self.cwd):
            name = Path(program[0]).name
            if name in self.config.workplace_programs() or self._corporate_path([directory]):
                corporate = True
            if any(program[1:1 + len(pattern)] == pattern for pattern in publish_programs.get(name, [])):
                publishing = True
        return corporate, publishing

    def _tool_paths(self) -> list[Path]:
        paths = [self.cwd]
        for key in ("file_path", "notebook_path", "path"):
            value = self.tool_input.get(key)
            if value:
                path = Path(os.path.expanduser(str(value)))
                paths.append(path if path.is_absolute() else self.cwd / path)
        return paths

    def _corporate_path(self, paths: list[Path]) -> bool:
        roots = [comparable_path(root) for root in self.config.workplace_roots()]
        return any(comparable_path(str(path)).startswith(root) for path in paths for root in roots)


def comparable_path(path: str) -> str:
    """One spelling for a path on every system: forward slashes; on Windows, Git Bash's /c/... as C:/... and no case."""
    text = os.path.expanduser(path).replace("\\", "/")
    if os.name == "nt":
        drive = re.match(r"^/([A-Za-z])(/|$)", text)
        if drive:
            text = f"{drive.group(1)}:/{text[drive.end():]}"
        text = text.casefold()
    return text


class PhaseContext:
    """Builds the hook answer for the phases that this session has not seen yet."""

    def __init__(self, payload: dict):
        self.payload = payload
        self.router = PhaseRouter(payload)
        # Subagents run hooks with the parent's session; agent_id keeps their context apart from the main agent's.
        self.ledger = PhaseLedger(f"{payload.get('session_id', '')}-{payload.get('agent_id') or 'main'}")

    def answer(self) -> dict | None:
        event = self.router.event
        if event == "SessionStart":
            if self.payload.get("source") == "compact":
                self.ledger.forget()
            elif self.payload.get("source") == "startup":
                PhaseLedger.prune()
            return None
        phases, deny_once = self.router.phases()
        new = [phase for phase in phases if phase not in self.ledger.shown() and (PHASES / f"{phase}.md").is_file()]
        hint = STATEM_HINT if event == "PostToolUse" and self.router.tool == "ExitPlanMode" else ""
        if not new and not hint:
            return None
        text = "\n\n".join([self._render(phase) for phase in new] + ([hint] if hint else []))
        self.ledger.add(new)
        if deny_once and "publish" in new:
            reason = (
                "Первая публикующая команда в сессии: сначала прочитай правила фазы ниже, проверь команду по ним "
                "и повтори ее, если она им соответствует.\n\n" + text
            )
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}

    @staticmethod
    def _render(phase: str) -> str:
        path = PHASES / f"{phase}.md"
        return f"Правила фазы из {path.as_posix()}:\n\n{path.read_text(encoding='utf-8').strip()}"


def main() -> int:
    if os.environ.get("REVIEW_CHILD"):
        return 0
    try:
        answer = PhaseContext(json.loads(sys.stdin.read() or "{}")).answer()
    except Exception as error:  # noqa: BLE001 - the hook must never block work by its own fault
        answer = {"systemMessage": f"phase_context failed open: {type(error).__name__}: {error}"}
    if answer:
        print(json.dumps(answer, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
