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

# `! git push` in backticks, or alone on its line. Code has `!` too, so without a space after it (`!isReady || x`, a line
# of .gitignore) only programs a person is asked to run count, and a negated check of a script (`! grep -q x f`) never does.
KNOWN = r"(?:git|gh|glab|gcloud|aws|az|npm|npx|pnpm|yarn|uv|pip|python3?|node|claude|codex|docker|ssh|sudo|brew|winget|bash|pwsh|powershell)"
PROGRAM = r"(?:[a-z.~/][\w./\\~-]*|[A-Za-z]:[\\/][\w./\\~-]*|[A-Z][A-Za-z]*-[A-Z]\w*)"
CHECKS = r"(?!(?:grep|egrep|rg|test|command|cmp|diff|which|type)\b)"
COMMAND = rf"!{KNOWN}[ \t]+[^`\n]+|![ \t]+{CHECKS}{PROGRAM}(?:[ \t]+[^`\n]*)?"
TYPED = re.compile(rf"(?<![^\s(\[{{«\"'*_:])`(?:{COMMAND})`|^[ \t>]*(?:{COMMAND})$", re.MULTILINE)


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
