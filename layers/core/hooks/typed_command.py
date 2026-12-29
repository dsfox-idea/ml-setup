"""Stop hook of Claude Code: the agent does not end its turn by asking the person to type `! command`.

The person answers a question; the agent runs the command. Claude Code's own system prompt offers the `!` prefix for
that, so the rule alone (rule 3) does not hold. The message goes back once: with `stop_hook_active` set, or on any error,
the turn ends.
"""

from __future__ import annotations

import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_text import tr  # noqa: E402

# `! git push` in backticks, or alone on its line. Not `!important`, `!x` or a negation inside a longer script line.
# A program, a path or a PowerShell cmdlet (Get-Location).
PROGRAM = r"(?:[a-z.~/][\w./\\~-]*|[A-Za-z]:[\\/][\w./\\~-]*|[A-Z][A-Za-z]*-[A-Z]\w*)"
COMMAND = rf"![ \t]*{PROGRAM}[ \t]+[^`\n]+|![ \t]+{PROGRAM}[ \t]*"
TYPED = re.compile(rf"`(?:{COMMAND})`|^[ \t>]*(?:{COMMAND})$", re.MULTILINE)


def decide(payload: dict) -> dict | None:
    if payload.get("stop_hook_active") or not TYPED.search(str(payload.get("last_assistant_message") or "")):
        return None
    return {"decision": "block", "reason": tr("Не проси человека ввести команду: спроси его кнопкой (AskUserQuestion) или текстом и после согласия выполни сама. Команда, которой нужно разрешение, покажет свою кнопку, просто запусти ее. Если ты только цитировала команду, закончи ход.")}


def main() -> None:
    try:
        decision = decide(json.loads(sys.stdin.read() or "{}"))
    except Exception as error:  # noqa: BLE001 - a crash must not keep the session from ending its turn
        print(f"typed_command failed open: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if decision:
        print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
