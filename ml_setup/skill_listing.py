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


def display_name(skill_md: Path) -> str | None:
    """The `name` of a SKILL.md's frontmatter (the block between the leading `---` lines): the command the `/` menu
    shows. A value with spaces or a `#` is not a name Claude Code writes, so it is not one."""
    try:
        lines = skill_md.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return None
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if line.startswith("name:"):
                value = line[len("name:"):].strip()
                if not value.startswith(("'", '"')):
                    value = re.sub(r"\s+#.*$", "", value)
                value = value.strip("'\"").strip()
                return value if SAFE_NAME.fullmatch(value) else None
    return None


class SkillListing:
    DAYS = 30

    def __init__(self, claude_dir: Path, claude_json: Path, now: float | None = None):
        self.claude_dir, self.claude_json = claude_dir, claude_json
        self.now = time.time() if now is None else now

    def skills(self) -> dict[str, set[str]]:
        """The skills in ~/.claude/skills by folder, the key Claude Code's skillOverrides take, with every name a call of
        the skill is counted under: the folder's and the frontmatter's. A broken SKILL.md is no skill."""
        root = self.claude_dir / "skills"
        found: dict[str, set[str]] = {}
        for path in sorted(root.glob("*/SKILL.md")) if root.is_dir() else []:
            folder = path.parent.name
            if not path.is_file() or not SAFE_NAME.fullmatch(folder):
                continue
            found[folder] = {folder} | ({display_name(path)} - {None})
        return found

    def names(self) -> list[str]:
        return sorted(self.skills())

    def _usage(self) -> dict[str, float] | None:
        """Seconds since the epoch of the last call, by the key of Claude Code's own counters (`skillUsage` in
        ~/.claude.json). No file: Claude Code has counted no call yet. None when the file is there but cannot be read:
        then nothing can be told rare."""
        if not self.claude_json.exists():
            return {}
        try:
            data = json.loads(self.claude_json.read_text(encoding="utf-8"))
            usage = data.get("skillUsage") or {}
        except (OSError, ValueError, AttributeError) as error:
            log.info("no skill usage in %s: %s", self.claude_json, error)
            return None
        stamps = {}
        for key, entry in usage.items() if isinstance(usage, dict) else []:
            stamp = entry.get("lastUsedAt") if isinstance(entry, dict) else None
            if isinstance(stamp, (int, float)):
                stamps[str(key)] = stamp / 1000
        return stamps

    def available(self) -> bool:
        return self._usage() is not None

    def rare(self) -> list[str]:
        """Skills (by folder) not called in the last DAYS days, or never; none when the counters cannot be read. A call
        counts only under one of the skill's own names: `plugin:recent` is another skill than `recent`."""
        usage = self._usage()
        if usage is None:
            return []
        since = self.now - self.DAYS * 86400
        return [folder for folder, names in self.skills().items()
                if max((usage.get(name, 0.0) for name in names), default=0.0) <= since]

    def desired(self, current: dict | None, ours: set[str], kept: frozenset[str] = frozenset()) -> dict:
        return self.overrides(self.rare(), current, ours, kept)

    @staticmethod
    def overrides(rare: list[str], current: dict | None, ours: set[str], kept: frozenset[str] = frozenset()) -> dict:
        """skillOverrides to set: name-only for every rare skill, except one with an override that is not the setup's
        own (`ours`: the setup set it and it still holds the setup's value) and the skills in `kept` (the setup's own
        skills, and those a layer sets itself)."""
        if current is not None and not isinstance(current, dict):
            raise ValueError("skillOverrides in the Claude Code settings must be an object of skill names")
        mine = {name for name in (current or {}) if name not in ours}
        overrides = {name: NAME_ONLY for name in rare if name not in mine and name not in kept}
        return {"skillOverrides": overrides} if overrides else {}
