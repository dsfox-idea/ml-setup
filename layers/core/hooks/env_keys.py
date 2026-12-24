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
# A quoted value that ends on its line, a comment after it or not; no other quote of its kind, so """ opens a long one.
# A quote after any backslash does not end it: whether it does after two of them, dotenv libraries disagree
# (python-dotenv: yes, dotenv for Node: no), and a line taken for a key by mistake would show a part of a value.
CLOSED = re.compile(r"""(['"])(?:(?!\1).|(?<=\\)\1)*(?<!\\)\1\s*(?:#.*)?""")


class MultiLine(Exception):
    """A quoted value goes on past its line: where it ends is not told, so nothing after it is read."""


def names(text: str) -> list[str]:
    """Key names; stops (MultiLine, with the names so far) at a quoted value that does not close on its line."""
    found = []
    for line in text.splitlines():
        match = KEY.match(line)
        if not match:
            continue
        found.append(match.group(1))
        value = line[match.end():].strip()
        if value[:1] in ("'", '"') and not CLOSED.fullmatch(value):
            raise MultiLine(found)
    return found


def add(name: str, path: Path) -> int:
    if not NAME.fullmatch(name):
        print("not a key name: a name is letters, digits and _, not starting with a digit ([A-Za-z_][A-Za-z0-9_]*)")
        return 2
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace") if path.exists() else ""
    except OSError:
        print(f"no readable file {path}")
        return 1
    try:
        present = names(text)
    except MultiLine:
        print(f"{path} has a value over several lines: add {name}= yourself or ask the person to")
        return 3
    if name in present:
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
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        print(f"no readable file {path}")
        return 1
    try:
        found, stopped = names(text), False
    except MultiLine as error:
        found, stopped = error.args[0], True
    for name in found:
        print(name)
    if stopped:
        print("(a value over several lines follows: the rest is not shown)")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
