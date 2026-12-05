"""Skills from other people's repositories: cloned at a pinned commit, then installed like the setup's own files."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .ledger import Journal, Ledger
from .oslayout import OsLayout
from .runner import DOWNLOAD, CommandRunner

log = logging.getLogger("ml_setup")
CATALOG = Path(__file__).resolve().parent.parent / "skills" / "catalog.json"
AGENT_ROOTS = {"claude": "claude:skills", "codex": "codex:skills"}


class ExternalSkills:
    def __init__(self, layout: OsLayout, runner: CommandRunner, ledger: Ledger, git: str, catalog: Path = CATALOG,
                 journal: Journal | None = None):
        self.layout, self.runner, self.ledger, self.git = layout, runner, ledger, git
        self.journal = journal or Journal(ledger, None, runner.dry_run)
        self.entries: list[dict] = json.loads(catalog.read_text(encoding="utf-8"))

    def contents(self, agents: list[str]) -> dict[Path, bytes]:
        """Destination -> content for every skill one of `agents` gets."""
        contents: dict[Path, bytes] = {}
        for entry in self.entries:
            targets = [AGENT_ROOTS[agent] for agent in entry["agents"] if agent in agents]
            if not targets:
                continue
            source = self._checkout(entry)
            if not source.is_dir():  # --dry-run: the clone is only planned
                continue
            files = [path for path in sorted(source.rglob("*")) if path.is_file() and ".git" not in path.relative_to(source).parts]
            for target in targets:
                base = self.layout.resolve(f"{target}/{entry['name']}")
                for path in files:
                    contents[base / path.relative_to(source)] = path.read_bytes()
        return contents

    def _checkout(self, entry: dict) -> Path:
        source = self.layout.data_dir / "skills" / entry["name"]
        if not (source / ".git").is_dir():
            if not self.runner.dry_run:
                source.parent.mkdir(parents=True, exist_ok=True)
            if not source.exists():  # a folder of the person's there stays theirs
                self.ledger.created(source)  # on record before it exists: a killed run's clone is the setup's
                self.journal.save()
            self.runner.run([self.git, "clone", "--quiet", entry["repo"], str(source)], timeout=DOWNLOAD)
        current = self.runner.probe([self.git, "-C", str(source), "rev-parse", "HEAD"])
        if not current or current.stdout.strip() != entry["commit"]:
            self.runner.run([self.git, "-C", str(source), "fetch", "--quiet", "origin"], timeout=DOWNLOAD)
            self.runner.run([self.git, "-C", str(source), "checkout", "--quiet", entry["commit"]], timeout=DOWNLOAD)
        log.info("skill %s at %s", entry["name"], entry["commit"])
        return source
