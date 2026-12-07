"""Which of the person's own skills Claude Code lists by name only: those it has not called for a while.

Every listed skill puts its description into every request. A skill collapsed to its name (`skillOverrides`:
`name-only`) stays callable: Claude sees the name and loads the skill when it needs it. Once it is called again, the
next run of the setup gives it back its description.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

log = logging.getLogger("ml_setup")

NAME_ONLY = "name-only"
# A settings path is split on dots, and a name with other characters is not one Claude Code writes.
SAFE_NAME = re.compile(r"[A-Za-z0-9_:-]+")
FRONTMATTER_NAME = re.compile(r"\A---\s*\n(?:.*\n)*?name:\s*['\"]?([^'\"\n]+?)['\"]?\s*\n", re.MULTILINE)


class SkillListing:
    DAYS = 30

    def __init__(self, claude_dir: Path, claude_json: Path, now: float | None = None):
        self.claude_dir, self.claude_json = claude_dir, claude_json
        self.now = time.time() if now is None else now

    def names(self) -> list[str]:
        """The skills in ~/.claude/skills, by the name in their SKILL.md (else the folder's)."""
        names = set()
        root = self.claude_dir / "skills"
        for skill in sorted(root.glob("*/SKILL.md")) if root.is_dir() else []:
            try:
                match = FRONTMATTER_NAME.match(skill.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            name = match.group(1).strip() if match else skill.parent.name
            if SAFE_NAME.fullmatch(name):
                names.add(name)
        return sorted(names)

    def last_used(self) -> dict[str, float]:
        """Seconds since the epoch of the last call of each skill, from Claude Code's own counters (`skillUsage` in
        ~/.claude.json). A nested skill may be counted as `<folder>:<name>`."""
        try:
            usage = json.loads(self.claude_json.read_text(encoding="utf-8")).get("skillUsage") or {}
        except (OSError, ValueError, AttributeError) as error:
            log.info("no skill usage in %s: %s", self.claude_json, error)
            return {}
        last: dict[str, float] = {}
        for key, entry in usage.items() if isinstance(usage, dict) else []:
            stamp = entry.get("lastUsedAt") if isinstance(entry, dict) else None
            if not isinstance(stamp, (int, float)):
                continue
            name = str(key).rsplit(":", 1)[-1]
            last[name] = max(last.get(name, 0.0), stamp / 1000)
        return last

    def rare(self) -> list[str]:
        """Skills not called in the last DAYS days, or never."""
        since = self.now - self.DAYS * 86400
        used = self.last_used()
        return [name for name in self.names() if used.get(name, 0.0) < since]

    def desired(self, current: dict, ours: set[str], installed: frozenset[str] = frozenset()) -> dict:
        """skillOverrides to set: name-only for every rare skill, except one whose override the person set and the
        skills the setup installs itself (`installed`)."""
        mine = {name for name, value in (current or {}).items() if name not in ours}
        overrides = {name: NAME_ONLY for name in self.rare() if name not in mine and name not in installed}
        return {"skillOverrides": overrides} if overrides else {}
