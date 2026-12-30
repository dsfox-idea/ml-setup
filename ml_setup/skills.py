"""Skills from other people's repositories: cloned at a pinned commit, then installed like the setup's own files."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from .ledger import Journal, Ledger
from .oslayout import OsLayout
from .runner import DOWNLOAD, CommandError, CommandRunner

log = logging.getLogger("ml_setup")
CATALOG = Path(__file__).resolve().parent.parent / "skills" / "catalog.json"
AGENT_ROOTS = {"claude": "claude:skills", "codex": "codex:skills"}


class ExternalSkills:
    """Each catalog entry: `name`, `repo`, `commit`, `agents`; `path` takes one folder of the repository as the skill
    (one repository can hold several), `license` copies that file of the repository next to it as LICENSE. Entries
    of one repository share one clone, named after the repository, at one commit."""

    def __init__(self, layout: OsLayout, runner: CommandRunner, ledger: Ledger, git: str, catalog: Path = CATALOG,
                 journal: Journal | None = None):
        self.layout, self.runner, self.ledger, self.git = layout, runner, ledger, git
        self.journal = journal or Journal(ledger, None, runner.dry_run)
        self.entries: list[dict] = json.loads(catalog.read_text(encoding="utf-8"))
        self.checked: dict[str, Path] = {}  # clones already at their commit in this run: one plan for a shared clone
        self.unreachable: dict[str, CommandError] = {}  # skill -> why its clone could not be brought to the commit
        clones: dict[str, tuple[str, str]] = {}
        for entry in self.entries:
            known = clones.setdefault(self.clone_name(entry), (entry["repo"], entry["commit"]))
            if known != (entry["repo"], entry["commit"]):
                raise ValueError(f"skills catalog: {entry['name']} needs {self.clone_name(entry)} at another repository or commit")

    @staticmethod
    def clone_name(entry: dict) -> str:
        """The repository's own name: the last part of a URL, an scp-like address or a local path on any OS."""
        return re.split(r"[\\/:]", entry["repo"].rstrip("/\\"))[-1].removesuffix(".git")

    def contents(self, agents: list[str]) -> dict[Path, bytes]:
        """Destination -> content for every skill one of `agents` gets. A skill whose repository is out of reach is left
        out and named in `unreachable`: the setup works without it, and its installed copy stays (`installed`)."""
        contents: dict[Path, bytes] = {}
        for entry in self.entries:
            targets = [AGENT_ROOTS[agent] for agent in entry["agents"] if agent in agents]
            if not targets:
                continue
            try:
                clone = self._checkout(entry)
            except CommandError as error:
                self.unreachable[entry["name"]] = error
                continue
            if not clone.is_dir():  # --dry-run: the clone is only planned
                continue
            source = self._inside(clone, entry.get("path", ""), entry)
            files = {path.relative_to(source): path.read_bytes() for path in sorted(source.rglob("*"))
                     if path.is_file() and ".git" not in path.relative_to(source).parts
                     and self._inside(clone, path, entry)}
            if not files:
                if self.runner.dry_run:  # the planned checkout of a newer commit may bring the folder
                    continue
                raise ValueError(f"skills catalog: {entry['name']} has no files at {entry.get('path') or 'the repository root'}")
            if entry.get("license"):  # the catalog names the license: it wins over a file of the folder
                files[Path("LICENSE")] = self._inside(clone, entry["license"], entry).read_bytes()
            for target in targets:
                base = self.layout.resolve(f"{target}/{entry['name']}")
                for relative, data in files.items():
                    contents[base / relative] = data
        return contents

    def installed(self) -> set[Path]:
        """The files on record of the skills in `unreachable`."""
        folders = [self.layout.resolve(f"{root}/{name}") for root in AGENT_ROOTS.values() for name in self.unreachable]
        return {path for path in map(Path, [*self.ledger.files, *self.ledger.pending]) if any(path.is_relative_to(folder) for folder in folders)}

    @staticmethod
    def _inside(clone: Path, relative, entry: dict) -> Path:
        """A path of the clone, also after links are followed: a catalog entry never reaches outside it."""
        path = (clone / relative).resolve()
        if not path.is_relative_to(clone.resolve()):
            raise ValueError(f"skills catalog: {entry['name']} points outside its repository: {relative}")
        return path

    def _checkout(self, entry: dict) -> Path:
        name = self.clone_name(entry)
        if name in self.checked:
            return self.checked[name]
        source = self.layout.data_dir / "skills" / name
        remains = self.journal.remove_remains(source)
        if remains or not (source / ".git").is_dir():
            if not self.runner.dry_run:
                source.parent.mkdir(parents=True, exist_ok=True)
            if remains or not source.exists():  # a folder of the person's there stays theirs
                self.ledger.created(source)  # on record before it exists: a killed run's clone is the setup's
                self.journal.save()
            # Without file contents (blob:none) and without the branch tip's files: the checkout below fetches those
            # of the pinned commit only, so a large history fits DOWNLOAD. A server without partial clone sends
            # everything, as a plain clone.
            self.runner.run([self.git, "clone", "--quiet", "--filter=blob:none", "--no-checkout", entry["repo"], str(source)],
                            timeout=DOWNLOAD)
        origin = self.runner.probe([self.git, "-C", str(source), "remote", "get-url", "origin"])
        if origin and origin.stdout.strip() and origin.stdout.strip() != entry["repo"]:
            # The catalog moved the skill to another repository of the same name: fetch from the new one.
            self.runner.run([self.git, "-C", str(source), "remote", "set-url", "origin", entry["repo"]], timeout=DOWNLOAD)
        current = self.runner.probe([self.git, "-C", str(source), "rev-parse", "HEAD"])
        if not current or current.stdout.strip() != entry["commit"]:
            self.runner.run([self.git, "-C", str(source), "fetch", "--quiet", "origin"], timeout=DOWNLOAD)
        # Every run, also at the commit: it fills a clone made without checkout (one cut off before it, too) and keeps
        # edits. Git fetches the file contents before it writes any, so a broken connection leaves no half checkout.
        self.runner.run([self.git, "-C", str(source), "checkout", "--quiet", entry["commit"]], timeout=DOWNLOAD)
        log.info("skill %s at %s", entry["name"], entry["commit"])
        self.checked[name] = source
        return source
