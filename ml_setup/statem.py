"""StateM, the runbook engine behind the dev-task workflow: source at a pinned commit, its own venv, a `statem` command."""

from __future__ import annotations

import logging
from pathlib import Path

from .i18n import tr
from .changes import Change, ChangeKind
from .files import FileWriter
from .ledger import Journal, Ledger
from .oslayout import OsLayout, quoted
from .runner import DOWNLOAD, CommandRunner

log = logging.getLogger("ml_setup")
REPOSITORY_URL = "https://github.com/henryqin1997/statem"
PINNED_COMMIT = "51e4ae52b552d7e7fdd4383bc7377e421ea19967"
PYTHON_VERSION = "3.12"


class StatemInstaller:
    def __init__(self, layout: OsLayout, runner: CommandRunner, ledger: Ledger, uv: str, git: str,
                 journal: Journal | None = None):
        self.layout, self.runner, self.ledger, self.uv, self.git = layout, runner, ledger, uv, git
        self.journal = journal or Journal(ledger, None, runner.dry_run)
        self.changes: list[str] = []

    @staticmethod
    def wrapper(layout: OsLayout) -> Path:
        """The command itself, written last."""
        return layout.bin_dir / ("statem.cmd" if layout.is_windows else "statem")

    @classmethod
    def works(cls, layout: OsLayout, runner: CommandRunner) -> bool:
        started = runner.probe([str(cls.wrapper(layout)), "--help"])
        return started is not None and started.returncode == 0

    @staticmethod
    def _remains(source: Path) -> bool:
        """A `.git` that is no repository, and nothing beside it: what an uninstall left on Windows, where it could not delete
        Git's read-only packs, or one that was killed. Every later install stopped there."""
        return (source / ".git").is_dir() and not (source / ".git" / "HEAD").exists() and len(list(source.iterdir())) == 1

    def apply(self, writer: FileWriter) -> None:
        source = self.layout.statem_source
        dry_run = self.runner.dry_run
        remains = self._remains(source)
        if remains:
            self.journal.remove(source)
        if remains or not (source / ".git").is_dir():
            if not dry_run:
                source.parent.mkdir(parents=True, exist_ok=True)
            if remains or not source.exists():  # a folder of the person's there stays theirs
                self.ledger.created(source)
                self.journal.save()  # on record before it exists: a killed run's clone is the setup's
            self.runner.run([self.git, "clone", "--quiet", REPOSITORY_URL, str(source)], timeout=DOWNLOAD)
            self.changes.append(Change(ChangeKind.ADDED, tr("StateM скачан: {source}", source=source)))
        current = self.runner.probe([self.git, "-C", str(source), "rev-parse", "HEAD"])
        changed = not current or current.stdout.strip() != PINNED_COMMIT
        if changed:
            self.runner.run([self.git, "-C", str(source), "fetch", "--quiet", "origin"], timeout=DOWNLOAD)
            self.runner.run([self.git, "-C", str(source), "checkout", "--quiet", PINNED_COMMIT], timeout=DOWNLOAD)
            self.changes.append(Change(ChangeKind.UPDATED, tr("StateM переключен на {commit}", commit=PINNED_COMMIT[:7])))
        python = self.layout.venv_python(self.layout.statem_venv)
        if not python.exists():
            if not self.layout.statem_venv.exists():
                self.ledger.created(self.layout.statem_venv)
                self.journal.save()
            self.runner.run([self.uv, "venv", "--quiet", "--python", PYTHON_VERSION, str(self.layout.statem_venv)], timeout=DOWNLOAD)
            changed = True
        importable = self.runner.probe([str(python), "-c", "import statem"]) if python.exists() else None
        if changed or not importable or importable.returncode != 0:
            self.runner.run([self.uv, "pip", "install", "--quiet", "--python", str(python), str(source)], timeout=DOWNLOAD)
            self.changes.append(Change(ChangeKind.ADDED, tr("StateM установлен в {statem_venv}", statem_venv=self.layout.statem_venv)))
        cli = self.layout.claude_dir / "statem" / "statem_cli.py"
        if self.layout.is_windows:
            writer.write(self.layout.bin_dir / "statem.cmd", f'@"{python}" "{cli}" %*\r\n'.encode())
        # On Windows too: Git Bash, where the agents run most commands, does not find statem.cmd by the name `statem`.
        writer.write(self.layout.bin_dir / "statem", f'#!/bin/sh\nexec {quoted(python.as_posix())} {quoted(cli.as_posix())} "$@"\n'.encode(),
                     executable=True)
