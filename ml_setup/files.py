"""Writing files without losing the person's own edits."""

from __future__ import annotations

import difflib
import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .ledger import Ledger, digest
from .prompter import Prompter

log = logging.getLogger("ml_setup")

BLOCK_START = "<!-- ml-setup:start -->"
BLOCK_END = "<!-- ml-setup:end -->"


@dataclass
class Backups:
    root: Path
    stamp: str = time.strftime("%Y%m%d-%H%M%S")

    def save(self, path: Path, home: Path) -> Path:
        relative = path.relative_to(home) if path.is_relative_to(home) else Path(path.name)
        target = self.root / self.stamp / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        log.info("backed up %s to %s", path, target)
        return target


class FileWriter:
    """Writes the files of the layers.

    New file: written. Same content already there: taken over silently. Our unchanged file: replaced. A file that
    differs and was not written by us as it is now (the person's file or their edit of ours): the person decides.
    """

    def __init__(self, ledger: Ledger, prompter: Prompter, backups: Backups, home: Path, dry_run: bool):
        self.ledger, self.prompter, self.backups, self.home, self.dry_run = ledger, prompter, backups, home, dry_run
        self.changes: list[str] = []

    def write(self, path: Path, data: bytes, executable: bool = False) -> None:
        if path.is_file():
            current = path.read_bytes()
            if current == data:
                self.ledger.files[str(path)] = digest(data)
                return
            if not self.ledger.owns_unchanged(path) and not self._may_replace(path, current, data):
                self.ledger.files.pop(str(path), None)
                self.changes.append(f"оставлен как есть: {path}")
                return
            if not self.dry_run:
                self.backups.save(path, self.home)
            self.changes.append(f"обновлен: {path}")
        else:
            self.changes.append(f"создан: {path}")
        if not self.dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if executable:
                path.chmod(0o755)
            self.ledger.files[str(path)] = digest(data)

    def remove_unowned(self, keep: set[Path]) -> None:
        """Files a former run wrote that no layer writes now: removed when unchanged, kept when edited."""
        for name in list(self.ledger.files):
            path = Path(name)
            if path in keep:
                continue
            if self.ledger.owns_unchanged(path):
                self.changes.append(f"удален (больше не входит в сетап): {path}")
                if not self.dry_run:
                    path.unlink()
            elif path.exists():
                self.changes.append(f"оставлен, есть твои правки: {path}")
            self.ledger.files.pop(name, None)

    def _may_replace(self, path: Path, current: bytes, new: bytes) -> bool:
        while True:
            choice = self.prompter.choose(
                f"conflict:{path.name}",
                f"Файл {path} уже есть и отличается от версии сетапа. Что сделать?",
                [("backup", "Заменить, старый сохранить в бэкап"), ("keep", "Оставить мой"), ("diff", "Показать разницу")],
                default="backup",
            )
            if choice != "diff":
                return choice == "backup"
            diff = difflib.unified_diff(
                current.decode("utf-8", "replace").splitlines(), new.decode("utf-8", "replace").splitlines(),
                fromfile=f"{path} (сейчас)", tofile=f"{path} (сетап)", lineterm="",
            )
            self.prompter.show("\n".join(list(diff)[:200]))


class ManagedBlock:
    """The setup's rules inside CLAUDE.md / AGENTS.md between markers; everything outside stays the person's."""

    def __init__(self, path: Path):
        self.path = path

    def needs_consent(self, rules: str) -> bool:
        """The file has the person's own text and no block of ours yet: adding one could duplicate their rules."""
        if not self.path.is_file():
            return False
        text = self.path.read_text(encoding="utf-8")
        has_block = BLOCK_START in text and BLOCK_END in text
        return bool(text.strip()) and not has_block and not text.startswith(rules.strip())

    def merged(self, rules: str) -> str:
        block = f"{BLOCK_START}\n{rules.strip()}\n{BLOCK_END}\n"
        if not self.path.is_file():
            return block
        text = self.path.read_text(encoding="utf-8")
        if BLOCK_START in text and BLOCK_END in text:
            start = text.index(BLOCK_START)
            end = text.index(BLOCK_END, start) + len(BLOCK_END)
            return text[:start] + block.rstrip("\n") + text[end:]
        if text.startswith(rules.strip()):
            # Rules installed by hand before this wizard existed: wrap them instead of adding a second copy.
            return block + text[len(rules.strip()):].lstrip("\n")
        return block + "\n" + text

    def without_block(self) -> str | None:
        if not self.path.is_file():
            return None
        text = self.path.read_text(encoding="utf-8")
        if BLOCK_START not in text or BLOCK_END not in text:
            return None
        start = text.index(BLOCK_START)
        end = text.index(BLOCK_END, start) + len(BLOCK_END)
        return (text[:start] + text[end:]).lstrip("\n")
