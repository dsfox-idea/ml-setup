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


def skill_name(skill_md: Path) -> str:
    """The `name` of a SKILL.md's frontmatter (the block between the leading `---` lines), else its folder's name."""
    try:
        lines = skill_md.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return skill_md.parent.name
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if line.startswith("name:"):
                value = re.sub(r"\s+#.*$", "", line[len("name:"):]).strip().strip("'\"").strip()
                if value:
                    return value
    return skill_md.parent.name


class SkillListing:
    DAYS = 30

    def __init__(self, claude_dir: Path, claude_json: Path, now: float | None = None):
        self.claude_dir, self.claude_json = claude_dir, claude_json
        self.now = time.time() if now is None else now

    def names(self) -> list[str]:
        """The skills in ~/.claude/skills, by the name in their SKILL.md."""
        root = self.claude_dir / "skills"
        found = {skill_name(path) for path in root.glob("*/SKILL.md")} if root.is_dir() else set()
        return sorted(name for name in found if SAFE_NAME.fullmatch(name))

    def _usage(self) -> dict[str, float]:
        """Seconds since the epoch of the last call, by the key of Claude Code's own counters (`skillUsage` in
        ~/.claude.json)."""
        try:
            usage = json.loads(self.claude_json.read_text(encoding="utf-8")).get("skillUsage") or {}
        except (OSError, ValueError, AttributeError) as error:
            log.info("no skill usage in %s: %s", self.claude_json, error)
            return {}
        stamps = {}
        for key, entry in usage.items() if isinstance(usage, dict) else []:
            stamp = entry.get("lastUsedAt") if isinstance(entry, dict) else None
            if isinstance(stamp, (int, float)):
                stamps[str(key)] = stamp / 1000
        return stamps

    def last_used(self, names: list[str]) -> dict[str, float]:
        """The last call of each skill. A key is a skill's own name when one has it (a name may hold a colon);
        otherwise a nested skill is counted as `<folder>:<name>`."""
        known = set(names)
        last: dict[str, float] = {}
        for key, stamp in self._usage().items():
            name = key if key in known else key.rsplit(":", 1)[-1]
            last[name] = max(last.get(name, 0.0), stamp)
        return last

    def rare(self) -> list[str]:
        """Skills not called in the last DAYS days, or never."""
        since = self.now - self.DAYS * 86400
        names = self.names()
        used = self.last_used(names)
        return [name for name in names if used.get(name, 0.0) <= since]

    def desired(self, current: dict, ours: set[str], kept: frozenset[str] = frozenset()) -> dict:
        """skillOverrides to set: name-only for every rare skill, except one with an override that is not the setup's
        own (`ours`: the setup set it and it still holds the setup's value) and the skills in `kept` (the setup's own
        skills, and those a layer sets itself)."""
        if not isinstance(current or {}, dict):
            raise ValueError("skillOverrides in the Claude Code settings must be an object of skill names")
        mine = {name for name in (current or {}) if name not in ours}
        overrides = {name: NAME_ONLY for name in self.rare() if name not in mine and name not in kept}
        return {"skillOverrides": overrides} if overrides else {}
