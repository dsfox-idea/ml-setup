"""PreToolUse hook for Bash: refuses a backtick inside "..." given to an interpreter (python -c, node -e, ...).

In double quotes the shell runs `word` as a command before the interpreter sees the script, so an edit script that
quotes Markdown code (`uninstall`) runs `uninstall` instead. The fix is a script in a file or single quotes; the
refusal says so. Any failure of the hook lets the command through: it guards a slip, not a policy.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_common import ShellCommand  # noqa: E402

INTERPRETERS = re.compile(r"^(python[0-9.]*|node|ruby|perl|php)$")
REASON = ("Обратная кавычка внутри \"...\" у {program}: shell выполнит `{body}` как команду раньше, чем скрипт "
          "запустится. Запиши скрипт в файл (Write) и запусти {program} -I ФАЙЛ, или возьми его в одинарные кавычки.")


def decide(payload: dict) -> dict | None:
    if payload.get("tool_name") != "Bash":
        return None
    return refusal(str((payload.get("tool_input") or {}).get("command", "")))


def refusal(command: str, depth: int = 0) -> dict | None:
    line = ShellCommand(command)
    if depth < 3:
        for words in line.commands():
            body = line._nested_body(line._shell_behind_wrappers(line.program(words)))
            if body is not None and (answer := refusal(body, depth + 1)):
                return answer  # bash -c '...': the inner shell reads its body afresh
    for start, body, quoted in line.substitutions():
        if not quoted or line.text[start] != "`":
            continue
        commands = ShellCommand(line.text[:start] + '"').commands()
        program = ShellCommand.program(commands[-1]) if commands else []
        if program and not INTERPRETERS.match(Path(program[0]).name):
            # sudo -u x, nice -n 5, exec, uv run ...: the interpreter is the first word that names one.
            program = next((program[index:] for index, word in enumerate(program) if INTERPRETERS.match(Path(word).name)),
                           program)
        if program and INTERPRETERS.match(Path(program[0]).name):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": REASON.format(program=Path(program[0]).name, body=body)}}
    return None


def main() -> None:
    try:
        decision = decide(json.loads(sys.stdin.read(1_000_000) or "{}"))
    except Exception as error:  # noqa: BLE001 - a slip guard must never block work by its own failure
        print(f"shell_quoting failed open: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if decision:
        print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
