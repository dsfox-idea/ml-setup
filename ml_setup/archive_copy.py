"""The setup's own copy when it was downloaded without git: setup.sh / setup.ps1 leave .ml-setup-archive in it."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

from .runner import DOWNLOAD, CommandRunner

REPOSITORY = Path(__file__).resolve().parent.parent


class ArchiveCopy:
    """Turns the unpacked archive of a release into a clone at that release, which later runs update."""

    MARK = ".ml-setup-archive"  # two lines: the repository's address and the release tag

    def __init__(self, runner: CommandRunner, git: str, root: Path = REPOSITORY):
        self.runner, self.git, self.root = runner, git, root

    def adopt(self) -> bool:
        """True when the copy became a clone. No file of it changes: the archive and the tag hold the same ones."""
        mark = self.root / self.MARK
        if not mark.is_file():
            return False
        if not (self.root / ".git").exists():
            url, release = mark.read_text(encoding="utf-8").splitlines()[:2]
            # Made aside and moved in whole: a run cut short leaves the archive as it was.
            partial = self.root / ".git.part"
            if partial.exists() and not self.runner.dry_run:
                self._remove(partial)
            self.runner.run([self.git, "clone", "--quiet", "--no-checkout", "--", url, str(partial)], timeout=DOWNLOAD)
            for argv in (["config", "ml-setup.channel", "stable"],
                         ["update-ref", "--no-deref", "HEAD", f"refs/tags/{release}^{{commit}}"], ["read-tree", "HEAD"]):
                self.runner.run([self.git, "-C", str(partial), *argv])
            if not self.runner.dry_run:
                os.replace(partial / ".git", self.root / ".git")
                self._remove(partial)
        if not self.runner.dry_run:
            mark.unlink()
        return True

    @staticmethod
    def _remove(folder: Path) -> None:
        def writable(function, path, _error) -> None:
            os.chmod(path, stat.S_IWRITE)  # git's objects are read-only, and Windows does not delete such files
            function(path)

        shutil.rmtree(folder, onexc=writable)
