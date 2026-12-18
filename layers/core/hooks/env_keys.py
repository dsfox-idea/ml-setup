"""Names of the keys in a .env file, one per line, never a value.

    python3 env_keys.py [FILE]    FILE defaults to .env

The setup closes .env files to Claude Code's reads, so a value cannot land in a transcript; rule 12 points here to
tell which keys a file already has.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

KEY = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=")


def names(text: str) -> list[str]:
    return [match.group(1) for match in map(KEY.match, text.splitlines()) if match]


def main(arguments: list[str]) -> int:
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
