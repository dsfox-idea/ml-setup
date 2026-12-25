"""What the machine already has: tools, agent logins and subscriptions."""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .i18n import tr
from .oslayout import OsLayout
from .runner import CommandRunner

log = logging.getLogger("ml_setup")

TOOLS = ("git", "node", "npx", "gh", "go", "gopls", "cargo", "claude", "codex", "brew", "winget", "curl", "uv",
         "bash", "sudo", "apt-get", "dnf", "pacman", "zypper", "apk", "bwrap", "socat")
CREDENTIAL_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def registry_path() -> list[Path]:
    """The folders on the PATH a new window gets on Windows; none when it cannot be read."""
    folders: list[Path] = []
    try:
        import winreg  # noqa: PLC0415 - Windows only

        for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                          (winreg.HKEY_CURRENT_USER, "Environment")):
            with winreg.OpenKey(hive, key) as handle:
                value, _kind = winreg.QueryValueEx(handle, "Path")
                folders += [Path(os.path.expandvars(part)) for part in value.split(";") if part]
    except (OSError, ImportError) as error:
        log.warning("could not read PATH from the registry: %s", error)
    return folders


def installer_folders(layout: OsLayout) -> list[Path]:
    """Where the installers the setup uses put programs."""
    folders = [layout.bin_dir, layout.data_dir / "bin"]
    return folders if layout.is_windows else [*folders, Path("/opt/homebrew/bin"), Path("/usr/local/bin")]


def extend_path(layout: OsLayout) -> None:
    """Installers update PATH for new shells only: codex on Windows goes to %LOCALAPPDATA%\\Programs\\OpenAI and
    lands in the registry PATH. This process, and any later run started from an older window, needs those
    directories now."""
    extra = [*installer_folders(layout), *(registry_path() if layout.is_windows else [])]
    parts = os.environ.get("PATH", "").split(os.pathsep)
    for directory in extra:
        if str(directory) not in parts and directory.is_dir():
            parts.append(str(directory))
    os.environ["PATH"] = os.pathsep.join(parts)


@dataclass(frozen=True)
class AgentLogin:
    """Whether an agent CLI can work now, and how it is signed in."""

    installed: bool
    logged_in: bool
    method: str = ""
    plan: str = ""

    def describe(self) -> str:
        if not self.installed:
            return tr("не установлен")
        if not self.logged_in:
            return tr("установлен, вход не выполнен")
        # The method is kept in the setup's own language and shown in the one chosen since.
        details = ", ".join(tr(part) for part in (self.method, self.plan) if part)
        return tr("вход выполнен ({details})", details=details) if details else tr("вход выполнен")

    @classmethod
    def from_claude_status(cls, output: str | None, credential_env: bool) -> "AgentLogin":
        """`claude auth status --json`; an API key or token in the environment also counts as signed in."""
        try:
            data = json.loads(output or "")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if data.get("loggedIn") is True:
            return cls(True, True, str(data.get("authMethod") or ""), str(data.get("subscriptionType") or ""))
        if credential_env:
            return cls(True, True, "ключ в переменных окружения")
        return cls(True, False)

    @classmethod
    def from_codex_status(cls, output: str | None) -> "AgentLogin":
        """`codex login status` prints `Logged in using ChatGPT`, `Logged in using an API key ...` or `Not logged in`."""
        text = (output or "").strip()
        lower = text.lower()
        if lower.startswith("logged in"):
            method = "ChatGPT" if "chatgpt" in lower else ("API-ключ" if "api key" in lower else "")
            return cls(True, True, method)
        return cls(True, False)


@dataclass
class Environment:
    layout: OsLayout
    tools: dict[str, str] = field(default_factory=dict)
    claude: AgentLogin = AgentLogin(False, False)
    codex: AgentLogin = AgentLogin(False, False)
    gh_logged_in: bool = False
    git_name: str = ""
    git_email: str = ""

    def has(self, tool: str) -> bool:
        return tool in self.tools

    @classmethod
    def detect(cls, layout: OsLayout, runner: CommandRunner) -> "Environment":
        environment = cls(layout)
        extend_path(layout)
        environment.refresh(runner)
        return environment

    def _skip_git_stub(self) -> None:
        """A git further along PATH (Homebrew's) goes first, for the programs the setup starts too; none: no git."""
        folders = os.environ.get("PATH", "").split(os.pathsep)
        behind = shutil.which("git", path=os.pathsep.join(folder for folder in folders if folder != "/usr/bin"))
        if behind:
            self.tools["git"] = behind
            os.environ["PATH"] = os.pathsep.join([str(Path(behind).parent), *folders])
        else:
            del self.tools["git"]

    def refresh(self, runner: CommandRunner) -> None:
        self.tools = {name: path for name in TOOLS if (path := runner.which(name))}
        for extra in (self.layout.bin_dir / "claude", self.layout.bin_dir / "claude.exe"):
            if "claude" not in self.tools and extra.is_file():
                self.tools["claude"] = str(extra)
        if self.layout.is_macos and self.tools.get("git") == "/usr/bin/git":
            # Without the command line tools it is a stub that only opens a window offering to install them.
            selected = runner.probe(["xcode-select", "-p"])
            if selected and selected.returncode != 0:
                self._skip_git_stub()
        if self.has("claude"):
            status = runner.probe([self.tools["claude"], "auth", "status", "--json"])
            has_env = any(os.environ.get(name) for name in CREDENTIAL_ENV)
            self.claude = AgentLogin.from_claude_status(status.stdout if status else "", has_env)
        else:
            self.claude = AgentLogin(False, False)
        if self.has("codex"):
            status = runner.probe([self.tools["codex"], "login", "status"])
            self.codex = AgentLogin.from_codex_status((status.stdout + status.stderr) if status else "")
        else:
            self.codex = AgentLogin(False, False)
        if self.has("gh"):
            status = runner.probe([self.tools["gh"], "auth", "status"])
            self.gh_logged_in = bool(status and status.returncode == 0)
        if self.has("git"):
            for key, attribute in (("user.name", "git_name"), ("user.email", "git_email")):
                result = runner.probe([self.tools["git"], "config", "--global", key])
                setattr(self, attribute, result.stdout.strip() if result and result.returncode == 0 else "")
        log.info("detected tools=%s claude=%s codex=%s gh=%s", sorted(self.tools), self.claude, self.codex, self.gh_logged_in)
