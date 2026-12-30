"""What this wizard installed, so a later run updates only its own things and uninstall removes only them.

It also remembers what was there before: files of the person that were identical (taken over, never deleted),
files it replaced (restored from their backup on uninstall), hooks of the person it replaced, rules it wrapped
into its block, MCP servers and plugins the person already had, and what it created from scratch.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def remove_tree(root: Path) -> None:
    """With what is read-only: Git makes its packs so, and Windows deletes no such file. What still does not go stays."""
    def again(function, path, error) -> None:
        if function not in (os.unlink, os.rmdir) or not isinstance(error, PermissionError):
            return
        try:
            for each in ([] if Path(path) == root else [os.path.dirname(path)]) + [path]:  # nothing outside the folder changes
                if not os.path.islink(each):
                    os.chmod(each, os.lstat(each).st_mode | stat.S_IRWXU)
            function(path)
        except OSError:
            pass
    shutil.rmtree(root, onexc=again)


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
    # Shell profiles with the setup's PATH block: {"folders", "created", "newline" (added before it), "written"}.
    shell_profiles: dict[str, dict] = field(default_factory=dict)
    # CLAUDE_CONFIG_DIR and CODEX_HOME of the install, "" for the usual folder (agent_folders.AgentFolders).
    agent_folders: dict[str, str] = field(default_factory=dict)
    # The package this install came from (installer.package_digest): `mode` asks for an install after an update.
    package: str = ""
    pending_modes: dict[str, str] = field(default_factory=dict)
    # How the last install ended: {"status": "done" | "partial" | "stopped", "step": title}.
    last_run: dict = field(default_factory=dict)
    # An install got through once (done or partial): later runs, stopped or not, are not first installs.
    completed: bool = False
    # Files a write was started on and not recorded as done: a killed run's file there is the setup's, not the person's.
    pending: list[str] = field(default_factory=list)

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


class Journal:
    """The setup's writes in an order a killed run can be continued from: what is about to change is on record in
    the ledger before the disk changes (`intend`, `save`), a file is replaced whole (a .part file renamed over it),
    and the record is completed after (`done`). A run killed at any point leaves a ledger the next run or uninstall
    can finish from. A dry run writes and records nothing."""

    def __init__(self, ledger: Ledger, directory: Path | None, dry_run: bool):
        self.ledger, self.directory, self.dry_run = ledger, directory, dry_run

    def save(self) -> None:
        if not self.dry_run and self.directory is not None:
            self.ledger.save(self.directory)

    def intend(self, path: Path) -> None:
        if str(path) not in self.ledger.pending:
            self.ledger.pending.append(str(path))
        self.save()

    def done(self, path: Path) -> None:
        if str(path) in self.ledger.pending:
            self.ledger.pending.remove(str(path))
        self.save()

    def remove(self, path: Path) -> None:
        if not self.dry_run:
            remove_tree(path) if path.is_dir() else path.unlink(missing_ok=True)

    def remove_remains(self, clone: Path) -> bool:
        """Whether `clone` was a `.git` that is no repository, and nothing beside it: what an uninstall left on Windows, where
        it could not delete Git's read-only packs, or one that was killed. An install would stop there every time."""
        remains = (clone / ".git").is_dir() and not (clone / ".git" / "HEAD").exists() and len(list(clone.iterdir())) == 1
        if remains:
            self.remove(clone)
        return remains

    def move(self, source: Path, target: Path) -> None:
        """In one step: the target is the source's file or still its own, never a mix. A target that is a link
        (dotfiles) stays one: the file it points to gets the content."""
        if self.dry_run:
            return
        if target.is_symlink():
            self.write_bytes(target, source.read_bytes())
            source.unlink()
        else:
            os.replace(source, target)

    def write_bytes(self, path: Path, data: bytes, mode: int | None = None) -> None:
        self._replace(path, lambda partial: partial.write_bytes(data), mode)

    def write_text(self, path: Path, text: str) -> None:
        self._replace(path, lambda partial: partial.write_text(text, encoding="utf-8"), None)

    def _replace(self, path: Path, fill, mode: int | None) -> None:
        if self.dry_run:
            return
        if path.is_symlink():
            path = path.resolve()  # a link kept in a dotfiles repository stays a link
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        if mode is None and path.exists():
            mode = path.stat().st_mode & 0o7777
        if mode is not None:  # a private file's copy is private from its first byte
            partial.unlink(missing_ok=True)
            partial.touch(mode=0o600)
        fill(partial)
        if mode is not None:
            partial.chmod(mode)
        os.replace(partial, path)
