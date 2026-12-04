"""What this wizard installed, so a later run updates only its own things and uninstall removes only them.

It also remembers what was there before: files of the person that were identical (taken over, never deleted),
files it replaced (restored from their backup on uninstall), hooks of the person it replaced, rules it wrapped
into its block, MCP servers and plugins the person already had, and what it created from scratch.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class Ledger:
    files: dict[str, str] = field(default_factory=dict)
    adopted_files: list[str] = field(default_factory=list)
    replaced_files: dict[str, str] = field(default_factory=dict)
    blocks: dict[str, dict] = field(default_factory=dict)
    claude_hooks: list[dict] = field(default_factory=list)
    codex_hooks: list[dict] = field(default_factory=list)
    replaced_hooks: dict[str, list[dict]] = field(default_factory=dict)
    settings: dict[str, dict] = field(default_factory=dict)
    mcp: dict[str, list[str]] = field(default_factory=dict)
    mcp_adopted: dict[str, list[str]] = field(default_factory=dict)
    plugins: list[str] = field(default_factory=list)
    plugins_adopted: list[str] = field(default_factory=list)
    marketplaces: list[str] = field(default_factory=list)
    created_paths: list[str] = field(default_factory=list)
    # How the last install ended: {"status": "done" | "partial" | "stopped", "step": title}.
    last_run: dict = field(default_factory=dict)
    # An install got through once (done or partial): later runs, stopped or not, are not first installs.
    completed: bool = False

    FILE = "ledger.json"

    @classmethod
    def load(cls, directory: Path) -> "Ledger":
        path = directory / cls.FILE
        if not path.is_file():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data.get("blocks"), list):
            data["blocks"] = {name: {"created": False, "wrapped": None, "digest": None} for name in data["blocks"]}
        return cls(**{key: value for key, value in data.items() if key in cls.__dataclass_fields__})

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        temporary = directory / (self.FILE + ".tmp")
        temporary.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(directory / self.FILE)

    def owns_unchanged(self, path: Path) -> bool:
        """The file is ours and nobody edited it since we wrote it."""
        recorded = self.files.get(str(path))
        return recorded is not None and path.is_file() and digest(path.read_bytes()) == recorded

    def created(self, path: Path) -> None:
        if str(path) not in self.created_paths:
            self.created_paths.append(str(path))
