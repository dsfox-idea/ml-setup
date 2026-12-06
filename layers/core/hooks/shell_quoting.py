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

from hook_text import tr  # noqa: E402
from review_common import ShellCommand  # noqa: E402

INTERPRETERS = re.compile(r"^(python[0-9.]*|node|ruby|perl|php)$")
# The short flags whose value is the script, by interpreter; they may be bundled (-ne, -Ic) or glued (-c"...").
SCRIPT_LETTERS = {"python": "c", "node": "ep", "ruby": "e", "perl": "eE", "php": "r"}
LONG_SCRIPT_FLAGS = {"--eval", "--print"}  # node; also as --eval="..."
# Options whose value is the next word, by interpreter.
OPTION_VALUES = {"python": {"-W", "-X"}, "node": {"-r", "--require", "--import"}, "ruby": {"-r", "-I"},
                 "perl": {"-I", "-M"}, "php": {"-d", "-c"}}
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
            program = line.program(words)
            if not program:
                continue  # an assignment alone: nothing runs
            body = line._nested_body(line._shell_behind_wrappers(program))
            if body is not None and (answer := refusal(body, depth + 1)):
                return answer  # bash -c '...': the inner shell reads its body afresh
        for body, _directory in line.nested(Path.cwd()):
            if answer := refusal(body, depth + 1):
                return answer  # $(...) runs its body as a command line of its own
    for start, body, quoted in line.substitutions():
        if not quoted or line.text[start] != "`":
            continue
        # The word the backtick sits in, closed where it stands: the script when the word before it is -c / -e
        # and an interpreter comes earlier (sudo -u x, nice, exec, uv run ... may stand before it).
        commands = ShellCommand(line.text[:start] + '"').commands()
        words = commands[-1] if commands else []
        # Only the interpreter's own options may stand between it and the flag: after a script name, -c is the
        # script's option (python3 deploy.py -c "...").
        program = script_interpreter(words)
        if program:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": tr(REASON, program=program, body=body)}}
    return None


def script_interpreter(words: list[str]) -> str | None:
    """The interpreter whose script is the last word (the one the backtick sits in), or None."""
    for index in range(len(words) - 1):
        if not INTERPRETERS.match(Path(words[index]).name):
            continue
        program = Path(words[index]).name
        kind = re.sub(r"[0-9.]+$", "", program)
        letters = SCRIPT_LETTERS[kind]
        longs = LONG_SCRIPT_FLAGS if kind == "node" else set()
        flag = re.compile(rf"^-[A-Za-z]*[{letters}]$")
        glued = re.compile(rf"^-[A-Za-z]*[{letters}].")  # -c"..." : the script in the same word as its flag
        position = index + 1
        while position < len(words):
            word = words[position]
            if position == len(words) - 1:
                return program if glued.match(word) or word.startswith(tuple(f"{long}=" for long in longs)) else None
            if position == len(words) - 2 and (flag.match(word) or word in longs):
                return program
            if flag.match(word) or word in longs:
                position += 2  # an earlier -e of several: its value, then the next option
                continue
            if not word.startswith("-") or word == "-m":
                return None  # a script name, or python -m module: what follows are its own arguments
            position += 2 if word in OPTION_VALUES[kind] else 1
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
