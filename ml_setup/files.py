"""Writing files without losing the person's own files or edits."""

from __future__ import annotations

import difflib
import logging
import os
import re
import shutil
import time
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path

from .i18n import tr
from .changes import Change, ChangeKind
from .ledger import Journal, Ledger, digest
from .prompter import Prompter

log = logging.getLogger("ml_setup")

BLOCK_START = "<!-- ml-setup:start -->"
BLOCK_END = "<!-- ml-setup:end -->"
# A block another tool keeps in the file between its own markers (a desktop app: app-core).
TOOL_BLOCK = re.compile(r"<!-- ([\w.-]+):start -->.*?<!-- \1:end -->\n?", re.S)


@dataclass
class Backups:
    root: Path
    # One folder per run, named by its start; claimed on the first copy (see _folder).
    stamp: str = field(default_factory=lambda: datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    dry_run: bool = False
    saved: dict = field(default_factory=dict)  # path -> its copy made in this run
    claimed: bool = False

    def _folder(self) -> Path:
        """The run's own folder: a clock too coarse to tell two runs apart (Windows) gives the later one a suffix."""
        if not self.claimed:
            self.root.mkdir(parents=True, exist_ok=True)
            base, number = self.stamp, 1
            while True:
                try:
                    (self.root / self.stamp).mkdir()
                    break
                except FileExistsError:
                    number += 1
                    self.stamp = f"{base}-{number}"
            self.claimed = True
        return self.root / self.stamp

    def save(self, path: Path, home: Path) -> Path:
        """Where the copy of `path` goes; made there unless this is a dry run."""
        # A folder elsewhere (CLAUDE_CONFIG_DIR, CODEX_HOME) has many files of one name: the copy keeps the whole path.
        relative = path.relative_to(home) if path.is_relative_to(home) else Path("outside-home", re.sub(r"\W+", "_", path.anchor), *path.parts[1:])
        if self.dry_run:
            return self.root / self.stamp / relative
        if path in self.saved:
            return self.saved[path]  # saved already in this run: that copy is the one from before the setup
        target = self._folder() / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")  # a backup cut short must not pass for a whole one
        shutil.copy2(path, partial)
        os.replace(partial, target)
        self.saved[path] = target
        log.info("backed up %s to %s", path, target)
        return target


class ReplaceQuestion:
    """Asks whether the setup may replace something that is not its own unchanged version."""

    def __init__(self, prompter: Prompter):
        self.prompter = prompter

    def allows(self, key: str, what: str, current: str, new: str) -> bool:
        while True:
            choice = self.prompter.choose(
                f"conflict:{key}",
                tr("{what} отличается от версии сетапа. Что сделать?", what=what),
                [("backup", tr("Заменить, старое сохранить в бэкап")), ("keep", tr("Оставить мое")), ("diff", tr("Показать разницу"))],
                default="backup",
            )
            if choice != "diff":
                return choice == "backup"
            diff = difflib.unified_diff(current.splitlines(), new.splitlines(), fromfile=tr("сейчас"), tofile=tr("сетап"), lineterm="")
            self.prompter.show("\n".join(list(diff)[:200]))


class FileWriter:
    """Writes the files of the layers.

    New file: written. Same content already there: taken over and left in place on uninstall. Our unchanged file:
    replaced. A file that differs and is not our unchanged version: the person decides; a replaced file of theirs
    is restored from its backup when the setup no longer needs the path.
    """

    def __init__(self, ledger: Ledger, prompter: Prompter, backups: Backups, home: Path, dry_run: bool,
                 journal: Journal | None = None):
        self.ledger, self.backups, self.home, self.dry_run = ledger, backups, home, dry_run
        self.journal = journal or Journal(ledger, None, dry_run)
        self.question = ReplaceQuestion(prompter)
        self.changes: list[str] = []

    def write(self, path: Path, data: bytes, executable: bool = False) -> None:
        name = str(path)
        if path.is_file():
            current = path.read_bytes()
            if current == data:
                # A file a killed run had started to write is the setup's, not the person's.
                if name not in self.ledger.files and name not in self.ledger.adopted_files and name not in self.ledger.pending:
                    self.ledger.adopted_files.append(name)
                self.ledger.files[name] = digest(data)
                if name in self.ledger.pending:
                    self.journal.done(path)
                return
            owned = self.ledger.owns_unchanged(path)
            if not owned and not self.question.allows(path.name, tr("Файл {path}", path=path), current.decode("utf-8", "replace"),
                                                      data.decode("utf-8", "replace")):
                self.ledger.files.pop(name, None)
                if name in self.ledger.pending:
                    self.journal.done(path)  # the person keeps their file: no write of the setup is under way
                self.changes.append(Change(ChangeKind.KEPT, tr("оставлен как есть: {path}", path=path)))
                return
            backup = self.backups.save(path, self.home)
            # The person's content (theirs from the start, taken over, or their edit of ours) comes back on uninstall.
            if not owned or name in self.ledger.adopted_files:
                self.ledger.replaced_files.setdefault(name, str(backup))
            self.changes.append(Change(ChangeKind.UPDATED, tr("обновлен: {path}", path=path)))
        else:
            self.changes.append(Change(ChangeKind.ADDED, tr("создан: {path}", path=path)))
        self.journal.intend(path)
        self.journal.write_bytes(path, data, 0o755 if executable else None)
        if name in self.ledger.adopted_files:
            self.ledger.adopted_files.remove(name)
        self.ledger.files[name] = digest(data)
        self.journal.done(path)

    def remove_unowned(self, keep: set[Path], *, only: Path | None = None) -> None:
        """Files a former run wrote that no layer writes now.

        Taken-over files stay. Our unchanged files go, or give way to the person's file they replaced.
        Files edited by hand stay.
        """
        pending = set(self.ledger.pending)  # writes a killed run started: the setup's, whatever the digest says
        removed: list[Path] = []
        for name in [*self.ledger.files, *(name for name in self.ledger.pending if name not in self.ledger.files)]:
            path = Path(name)
            if path in keep or (only is not None and path != only):
                continue
            backup = self.ledger.replaced_files.get(name)
            if name in self.ledger.adopted_files:
                self.ledger.adopted_files.remove(name)
            elif self.ledger.owns_unchanged(path) or name in pending:
                if backup and Path(backup).is_file():
                    self.changes.append(Change(ChangeKind.RESTORED, tr("возвращен твой файл из бэкапа: {path}", path=path)))
                    self.journal.write_bytes(path, Path(backup).read_bytes(), Path(backup).stat().st_mode & 0o7777)
                else:
                    self.changes.append(Change(ChangeKind.REMOVED, tr("удален (больше не входит в сетап): {path}", path=path)))
                    self.journal.remove(path)
                    removed.append(path)
            elif path.exists():
                self.changes.append(Change(ChangeKind.KEPT, tr("оставлен, есть твои правки: {path}", path=path)))
            self.ledger.files.pop(name, None)
            self.ledger.replaced_files.pop(name, None)
            if name in self.ledger.pending:
                self.ledger.pending.remove(name)
        self._prune(removed)

    def _prune(self, removed: list[Path]) -> None:
        """Folders the removal left empty (a dropped skill's ~/.codex/skills/<name>), up the path. Never a folder within
        two levels of home (~/.codex, ~/.codex/skills): the agents and the person own those."""
        if self.dry_run:
            return
        for path in removed:
            folder = path.parent
            while folder.is_relative_to(self.home) and len(folder.relative_to(self.home).parts) > 2:
                try:
                    folder.rmdir()  # only an empty folder goes
                except OSError:
                    break
                folder = folder.parent


class ManagedBlock:
    """The setup's rules inside CLAUDE.md / AGENTS.md between markers; everything outside stays the person's."""

    def __init__(self, path: Path):
        self.path = path

    def _text(self) -> str:
        return self.path.read_text(encoding="utf-8") if self.path.is_file() else ""

    def _span(self, text: str) -> tuple[int, int] | None:
        if BLOCK_START not in text or BLOCK_END not in text:
            return None
        start = text.index(BLOCK_START)
        end = text.index(BLOCK_END, start) + len(BLOCK_END)
        return start, end

    def content(self) -> str | None:
        """The rules inside the block as they are in the file now, or None without a block."""
        text = self._text()
        span = self._span(text)
        if span is None:
            return None
        return text[span[0] + len(BLOCK_START): span[1] - len(BLOCK_END)].strip()

    def wraps_existing(self, rules: str) -> bool:
        """Rules installed by hand before this wizard existed: they get wrapped instead of copied."""
        text = self._text()
        return self._span(text) is None and bool(rules.strip()) and text.startswith(rules.strip())

    @staticmethod
    def tool_blocks(text: str) -> list[tuple[str, str]]:
        """(name, text) of the blocks other tools keep in the file: they stay in it whoever owns the rest."""
        return [(match.group(1), match.group(0)) for match in TOOL_BLOCK.finditer(text) if match.group(1) != "ml-setup"]

    @staticmethod
    def without_tool_blocks(text: str) -> str:
        return TOOL_BLOCK.sub(lambda match: match.group(0) if match.group(1) == "ml-setup" else "", text)

    @classmethod
    def with_tool_blocks(cls, text: str, blocks: list[tuple[str, str]], only: bool = False) -> str:
        """`text` with these blocks in place of its blocks of the same name; the others are added at its end.
        `only`: the tool blocks of `text` that are not among them go (their tool removed them)."""
        if only:
            counts: dict[str, int] = {"ml-setup": 1 << 30}
            for name, _block in blocks:
                counts[name] = counts.get(name, 0) + 1
            seen: dict[str, int] = {}
            kept = []
            position = 0
            for match in TOOL_BLOCK.finditer(text):
                seen[match.group(1)] = seen.get(match.group(1), 0) + 1
                if seen[match.group(1)] <= counts.get(match.group(1), 0):
                    continue  # a block the tool still keeps: replaced below; one it no longer has goes
                before = text[position:match.start()]
                after = text[match.end():]
                # A blank line set the block apart: it goes with it when nothing follows or another blank line does.
                if before.endswith("\n\n") and (not after or after.startswith("\n")):
                    before = before[:-1]
                elif not text[:match.start()].strip() and after.startswith("\n"):
                    after_skip = len(after) - len(after.lstrip("\n"))
                    kept.append(before)
                    position = match.end() + after_skip
                    continue
                kept.append(before)
                position = match.end()
            text = "".join(kept) + text[position:]
        queues: dict[str, list[str]] = {}
        for name, block in blocks:
            queues.setdefault(name, []).append(block if block.endswith("\n") else block + "\n")

        def replaced(match: re.Match) -> str:
            queue = queues.get(match.group(1))
            if not queue:
                return match.group(0)
            block = queue.pop(0)  # the n-th block of a tool takes the place of its n-th block
            return block if match.group(0).endswith("\n") else block[:-1]
        text = TOOL_BLOCK.sub(replaced, text)
        for queue in queues.values():
            for block in queue:
                text = text.rstrip("\n") + "\n\n" + block if text.strip() else block
        return text

    @staticmethod
    def alone(rules: str) -> str:
        """A file holding only the setup's block."""
        return f"{BLOCK_START}\n{rules.strip()}\n{BLOCK_END}\n"

    def merged(self, rules: str) -> str:
        block = f"{BLOCK_START}\n{rules.strip()}\n{BLOCK_END}\n"
        text = self._text()
        if not text:
            return block
        span = self._span(text)
        if span is not None:
            return text[:span[0]] + block.rstrip("\n") + text[span[1]:]
        if self.wraps_existing(rules):
            return block + text[len(rules.strip()):].lstrip("\n")
        return block + "\n" + text

    def without_block(self, replacement: str = "") -> str | None:
        """The file without the block; `replacement` takes its place (rules the block had wrapped)."""
        text = self._text()
        span = self._span(text)
        if span is None:
            return None
        inner = (replacement.strip() + "\n") if replacement.strip() else ""
        return (text[:span[0]] + inner + text[span[1]:].lstrip("\n") if inner else (text[:span[0]] + text[span[1]:]).lstrip("\n"))
