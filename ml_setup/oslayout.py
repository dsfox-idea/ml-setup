"""Where things live on this operating system."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# How the rules, skills and runbooks name a script of the hooks.
HOOK_COMMAND = re.compile(r"python3? ~/\.(claude|codex)/hooks/(\w+\.py)")
AGENT_PATH = re.compile(r"~/\.(claude|codex)(/[\w./-]*\w)")
BARE_PATH = re.compile(r"[\w./:~-]+")
# What a shell acts on inside double quotes. PowerShell also takes typographic quotes for quotes, double and single ones.
EXPANDED = re.compile(r'["$`\\]')
EXPANDED_POWERSHELL = re.compile(r'["\u201c\u201d\u201e$`]')
POWERSHELL_QUOTE = "['\u2018\u2019\u201a\u201b]"


def quoted(path: str, powershell: bool = False) -> str:
    """The path as one word of a command line of sh, or of PowerShell: in double quotes, which every shell reads, unless
    it has a character that acts there (`$` in C:/Users/Ann$Lee). hooks/hook_text.quoted is its twin for PowerShell."""
    if not (EXPANDED_POWERSHELL if powershell else EXPANDED).search(path):
        return f'"{path}"'
    return "'" + re.sub(POWERSHELL_QUOTE, r"\g<0>\g<0>", path) + "'" if powershell else shlex.quote(path)


def python3_runs() -> bool:
    """Whether `python3` starts a Python here. macOS without its command line tools has only a stub, which opens a window
    offering to install them. hooks/hook_text.python3_runs is its twin, as the hooks cannot import this."""
    folders = os.environ.get("PATH", os.defpath).split(os.pathsep)
    if os.environ.get("UV") and str(Path(sys.prefix) / "bin") in folders:
        # `uv run`, which starts the wizard, puts its own Python on PATH (the first such folder); the agents' has none.
        folders.remove(str(Path(sys.prefix) / "bin"))
    found = shutil.which("python3", path=os.pathsep.join(folders))
    if found != "/usr/bin/python3" or sys.platform != "darwin":
        return found is not None
    try:
        return subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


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
    def is_linux(self) -> bool:
        return not (self.is_windows or self.is_macos)

    @property
    def claude_dir(self) -> Path:
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.home / ".claude")

    @property
    def claude_json(self) -> Path:
        """Claude Code's own record, with the MCP servers: inside its folder only where the variable names one."""
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.home) / ".claude.json"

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

    def runnable(self, text: str) -> str:
        """`text` with its hook commands as this system runs them, and the paths of the agents' folders where
        CLAUDE_CONFIG_DIR and CODEX_HOME have them. On Windows `python3` is often only the Microsoft
        Store's stub, and PowerShell 5.1 leaves `~` to the program: the hooks' own Python and full paths work in both
        shells. Elsewhere the hooks' own Python stands in for a `python3` the machine does not have. The hooks do the
        same for their messages (hook_text.tr)."""
        if self.is_windows:
            text = self._windows_commands(text)
        elif HOOK_COMMAND.search(text) and not python3_runs():
            python = shlex.quote(self.venv_python(self.venv).as_posix())
            text = HOOK_COMMAND.sub(lambda match: f"{python} ~/.{match.group(1)}/hooks/{match.group(2)}", text)
        folders = {"claude": self.claude_dir, "codex": self.codex_dir}

        def spelled(match: re.Match) -> str:
            folder = folders[match.group(1)]
            return match.group(0) if folder == self.home / f".{match.group(1)}" else shlex.quote(folder.as_posix() + match.group(2))

        return AGENT_PATH.sub(spelled, text)

    def full_paths(self, text: str) -> str:
        """`text`, a file of Codex command rules, with the agents' folders in place of "<claude_dir>/..." and "<codex_dir>/...".
        A folder that is a link gives both its names: Codex calls it by the real one."""
        folders = {"claude": self.claude_dir, "codex": self.codex_dir}

        def spelled(match: re.Match) -> str:
            folder = folders[match.group(1)]
            names = dict.fromkeys(path.as_posix() + match.group(2) for path in (folder, folder.resolve()))
            return ", ".join(json.dumps(name, ensure_ascii=False) for name in names)

        return re.sub(r'"<(claude|codex)_dir>(/[^"]+)"', spelled, text)

    def _windows_commands(self, text: str) -> str:
        def spelled(match: re.Match) -> str:
            agent = {"claude": self.claude_dir, "codex": self.codex_dir}[match.group(1)]
            python, script = self.venv_python(self.venv).as_posix(), (agent / "hooks" / match.group(2)).as_posix()
            if BARE_PATH.fullmatch(python + script):
                return f"{python} {script}"
            # PowerShell takes a quoted first word for a string, not for a command: uv starts the same Python.
            return f"uv run --no-project --python {quoted(python, powershell=True)} python {quoted(script, powershell=True)}"

        return HOOK_COMMAND.sub(spelled, text)

    def codex_hook_python(self) -> str:
        """The hooks' Python as the first word of a Codex hook command. On Windows Codex runs hooks with PowerShell,
        which takes a quoted first word for a string and refuses the line; a bare path works in cmd too."""
        python = self.venv_python(self.venv).as_posix()
        if not self.is_windows:
            return quoted(python)
        return python if BARE_PATH.fullmatch(python) else f"& {quoted(python, powershell=True)}"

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
