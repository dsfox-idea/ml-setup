"""Where things live on this operating system."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class OsLayout:
    home: Path
    platform: str

    @classmethod
    def current(cls) -> "OsLayout":
        return cls(Path.home(), sys.platform)

    @property
    def is_windows(self) -> bool:
        return self.platform == "win32"

    @property
    def is_macos(self) -> bool:
        return self.platform == "darwin"

    @property
    def claude_dir(self) -> Path:
        return self.home / ".claude"

    @property
    def codex_dir(self) -> Path:
        return Path(os.environ.get("CODEX_HOME") or self.home / ".codex")

    @property
    def config_dir(self) -> Path:
        """Must match hooks/hook_config.config_dir: the hooks read what the wizard writes here."""
        if self.is_windows:
            return Path(os.environ.get("APPDATA") or self.home / "AppData" / "Roaming") / "ml-setup"
        base = os.environ.get("XDG_CONFIG_HOME")
        return (Path(base) if base else self.home / ".config") / "ml-setup"

    @property
    def data_dir(self) -> Path:
        return self.home / ".local" / "share" / "ml-setup"

    @property
    def bin_dir(self) -> Path:
        return self.home / ".local" / "bin"

    @property
    def venv(self) -> Path:
        """The Python the hooks run with."""
        return self.data_dir / "venv"

    @property
    def statem_venv(self) -> Path:
        return self.home / ".venvs" / "statem"

    @property
    def statem_source(self) -> Path:
        return self.home / ".local" / "share" / "statem" / "src"

    def venv_python(self, venv: Path) -> Path:
        return venv / ("Scripts/python.exe" if self.is_windows else "bin/python")

    def resolve(self, target: str) -> Path:
        """`claude:phases/x.md`, `codex:AGENTS.md`, `config:hooks.json`, `home:.local/bin/x` -> absolute path."""
        scope, _, relative = target.partition(":")
        roots = {"claude": self.claude_dir, "codex": self.codex_dir, "config": self.config_dir, "home": self.home}
        if scope not in roots or not relative:
            raise ValueError(f"bad target {target!r}: expected one of {sorted(roots)} followed by ':path'")
        path = (roots[scope] / relative).resolve()
        if not path.is_relative_to(roots[scope].resolve()):
            raise ValueError(f"target {target!r} leaves {roots[scope]}")
        return path
