"""Per-project StateM runtime directory, shared by the `statem` wrapper and the Stop hook.

StateM keeps its runtime in $STATEM_STATE_DIR (default `.statem/` in the cwd). A `.statem/` inside a
working copy would show up in status and could be committed, and one global directory
would let a run of one project continue sessions of another. Each project root therefore gets its own
directory under ~/.local/state/statem.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hook_config import HookConfig  # noqa: E402

STATE_ROOT = Path.home() / ".local" / "state" / "statem"


def statem_command() -> Path:
    """The `statem` wrapper as the setup installs it: PATH may lack its folder."""
    return Path.home() / ".local" / "bin" / ("statem.cmd" if os.name == "nt" else "statem")


class ProjectState:
    """The project root of a working directory and the StateM state directory that belongs to it."""

    def __init__(self, cwd: Path):
        self.cwd = cwd.expanduser().resolve()

    def root(self) -> Path:
        return self.working_copy() or self.cwd

    def working_copy(self) -> Path | None:
        """The root of the git or workplace working copy holding the folder, or None outside any."""
        for command in [["git", "rev-parse", "--show-toplevel"], *HookConfig().root_commands()]:
            found = self._probe(command)
            if found:
                return found
        return None

    def in_git(self) -> bool:
        return self._probe(["git", "rev-parse", "--show-toplevel"]) is not None

    def places(self) -> list[tuple[Path, Path]]:
        """(the working copy around, the place of this one inside it) for a submodule or a clone inside a project. A
        worktree of the repository around it is that repository itself, wherever its folder is."""
        found, root = [], self.working_copy()
        inner = root
        while inner is not None:  # `root`: the folder of the repository judged, `inner`: the last one around it
            outer = ProjectState(inner.parent).working_copy()
            if outer is None or outer not in inner.parents:
                break
            common = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
            repository = ProjectState(outer)._probe(common)
            if repository is not None and repository == ProjectState(root)._probe(common):
                root = outer
            else:
                found.append((outer, root.relative_to(outer)))
            inner = outer
        return found

    def state_dir(self) -> Path:
        explicit = os.environ.get("STATEM_STATE_DIR")
        if explicit:
            return Path(explicit).expanduser()
        root = self.root()
        digest = hashlib.sha256(str(root).encode()).hexdigest()[:10]
        return STATE_ROOT / f"{root.name or 'root'}-{digest}"

    def environment(self) -> dict[str, str]:
        return {**os.environ, "STATEM_STATE_DIR": str(self.state_dir()), "STATEM_PROJECT_DIR": str(self.root())}

    def _probe(self, command: list[str]) -> Path | None:
        try:
            result = subprocess.run(command, cwd=self.cwd, capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        line = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
        if result.returncode != 0 or not line or not Path(line).is_dir():
            return None
        return Path(line).resolve()
