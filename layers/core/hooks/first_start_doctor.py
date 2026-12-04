"""SessionStart hook: the first interactive Claude Code session after the setup starts with /doctor.

After a first install the wizard leaves `doctor-pending` in the ml-setup configuration folder. The first
interactive session takes the mark away and asks Claude to run /doctor before anything else: a one-time check-up
of the installation and a cleanup of what a setup carries from before (unused MCP servers, plugins and skills,
duplicated instructions). Non-interactive sessions (`claude -p`, the SDK; CLAUDE_CODE_ENTRYPOINT sdk-*) and
resumed sessions leave the mark for the real first start.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_config import config_dir  # noqa: E402

MARK = "doctor-pending"
CONTEXT = (
    "Это первый запуск Claude Code после установки ml-setup. До ответа на первое сообщение пользователя запусти /doctor "
    "(скилл doctor): он проверит установку, найдет неиспользуемые MCP-серверы, плагины и скиллы и дубли в инструкциях "
    "и предложит очистку. Одной строкой скажи пользователю, что это разовая проверка после установки, проведи ее, "
    "затем вернись к его сообщению."
)


def decide(payload: dict, environment: dict, folder: Path) -> dict | None:
    if payload.get("source") != "startup" or environment.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return None
    mark = folder / MARK
    try:
        mark.unlink()
    except OSError:
        return None  # no mark, or another session took it first
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": CONTEXT}}


def main() -> None:
    try:
        answer = decide(json.loads(sys.stdin.read(1_000_000) or "{}"), dict(os.environ), config_dir())
    except Exception as error:  # noqa: BLE001 - a hook must not stop the session
        print(f"first_start_doctor failed: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if answer:
        print(json.dumps(answer, ensure_ascii=False))


if __name__ == "__main__":
    main()
