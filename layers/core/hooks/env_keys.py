"""Names of the keys in a .env file, one per line, never a value; and a new key added without one.

    python3 env_keys.py [FILE]             the key names of FILE (default .env)
    python3 env_keys.py --add NAME [FILE]  NAME= on a line of its own, unless FILE has the key already

The setup closes .env files to Claude Code's reads, so a value cannot land in a transcript; rule 12 points here.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

KEY = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def closes(text: str, quote: str) -> bool:
    """`text` holds the closing `quote` (a backslash escapes it inside double quotes)."""
    escaped = False
    for character in text:
        if escaped:
            escaped = False
        elif character == "\\" and quote == '"':
            escaped = True
        elif character == quote:
            return True
    return False


def names(text: str) -> list[str]:
    """Key names; the lines of a quoted value that goes on over several lines are part of the value, not keys."""
    found, open_quote = [], None
    for line in text.splitlines():
        if open_quote:
            if closes(line, open_quote):
                open_quote = None
            continue
        match = KEY.match(line)
        if not match:
            continue
        found.append(match.group(1))
        value = line[match.end():].lstrip()
        if value[:1] in ("'", '"') and not closes(value[1:], value[0]):
            open_quote = value[0]
    return found


def add(name: str, path: Path) -> int:
    if not NAME.fullmatch(name):
        print(f"not a key name: {name!r}")
        return 2
    try:
        text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    except OSError:
        print(f"no readable file {path}")
        return 1
    if name in names(text):
        print(f"{name} is in {path} already")
        return 0
    with path.open("a", encoding="utf-8") as file:
        file.write(("" if not text or text.endswith("\n") else "\n") + f"{name}=\n")
    print(f"{name}= added to {path}; the person fills in the value")
    return 0


def main(arguments: list[str]) -> int:
    if arguments[:1] == ["--add"]:
        if len(arguments) not in (2, 3):
            print(__doc__)
            return 2
        return add(arguments[1], Path(arguments[2] if len(arguments) == 3 else ".env"))
    path = Path(arguments[0] if arguments else ".env")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        print(f"no readable file {path}")
        return 1
    for name in names(text):
        print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
