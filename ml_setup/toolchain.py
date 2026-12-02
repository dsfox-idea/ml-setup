"""Installing the programs the setup needs, with each operating system's usual installer."""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import re
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path

from .detect import Environment
from .prompter import Prompter
from .runner import CommandError, CommandRunner

log = logging.getLogger("ml_setup")

CLAUDE_UNIX = ["bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"]
CLAUDE_WINDOWS = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "irm https://claude.ai/install.ps1 | iex"]
CODEX_WINDOWS = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "irm https://chatgpt.com/codex/install.ps1 | iex"]


def windows_powershell_env() -> dict[str, str]:
    """Windows PowerShell started from a PowerShell 7 session inherits its PSModulePath and then cannot load its own
    modules (Get-FileHash is missing and the official installers stop); without the variable it rebuilds the default."""
    return {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
BREW_INSTALL = ["/bin/bash", "-c", "curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh | /bin/bash"]
WINGET_IDS = {"git": "Git.Git", "node": "OpenJS.NodeJS.LTS", "gh": "GitHub.cli"}
BREW_NAMES = {"git": ["git"], "node": ["node"], "gh": ["gh"], "codex": ["--cask", "codex"], "github-mcp-server": ["github-mcp-server"]}
APT_NAMES = {"git": "git", "node": "nodejs npm", "gh": "gh"}
GITHUB_MCP_REPO = "github/github-mcp-server"
NODE_MINIMUM = (20, 19)
NODESOURCE = ["bash", "-c", "curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -"]


class ToolchainError(RuntimeError):
    pass


class Toolchain:
    def __init__(self, environment: Environment, runner: CommandRunner, prompter: Prompter):
        self.environment, self.runner, self.prompter = environment, runner, prompter
        self.layout = environment.layout
        self.apt_updated = False

    def node_version(self) -> tuple[int, int] | None:
        if not self.environment.has("node"):
            return None
        result = self.runner.probe([self.environment.tools["node"], "--version"])
        match = re.match(r"v?(\d+)\.(\d+)", result.stdout.strip()) if result and result.returncode == 0 else None
        return (int(match.group(1)), int(match.group(2))) if match else None

    def _managed_node(self) -> bool:
        """Whether the Node first on PATH is the one the system installer manages, so upgrading it changes that Node."""
        node = Path(os.path.realpath(self.environment.tools.get("node", "")))
        if self.layout.is_macos:
            prefix = self.runner.probe([self.environment.tools.get("brew", "brew"), "--prefix"])
            if not prefix or prefix.returncode != 0 or not prefix.stdout.strip():
                return False
            return node.is_relative_to(Path(os.path.realpath(prefix.stdout.strip())))
        if self.layout.is_windows:
            program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            return node.is_relative_to(program_files / "nodejs")
        installed = self.runner.probe(["dpkg", "-s", "nodejs"])
        return node == Path("/usr/bin/node") and bool(installed and installed.returncode == 0)

    def ensure_node(self) -> str | None:
        """Node.js NODE_MINIMUM or newer for the MCP servers that run through npx (chrome-devtools-mcp needs 20.19+).

        A missing Node is installed. An old one is upgraded only when the system installer owns it; an old Node from
        nvm or a manual install is left alone, and the returned warning says what to do.
        """
        version = self.node_version()
        if version is not None and version >= NODE_MINIMUM:
            return None
        shown = ".".join(map(str, NODE_MINIMUM))
        if version is not None and not self._managed_node():
            return (f"Node.js {version[0]}.{version[1]} на PATH старше {shown} и поставлен не системным установщиком "
                    f"(nvm или вручную): обнови его сам (например, nvm install 22), иначе MCP-серверы через npx не запустятся")
        log.info("node %s is missing or older than %s", version, shown)
        self.prompter.show(f"Ставлю Node.js {shown}+…" if version is None else f"Node.js {version[0]} устарел, обновляю…")
        if self.layout.is_macos:
            self._ensure_brew()
            self.runner.run([self.environment.tools.get("brew", "brew"), "upgrade" if version else "install", "node"])
        elif self.layout.is_windows:
            self._winget(WINGET_IDS["node"], upgrade=version is not None)
        elif self.environment.has("apt-get"):
            self.runner.run(NODESOURCE, interactive=True)
            self.runner.run(["sudo", "apt-get", "install", "-y", "nodejs"], interactive=True)
        else:
            raise ToolchainError(f"нужен Node.js {shown}+: поставь его сам и запусти setup еще раз")
        self.refresh_path()
        self.environment.refresh(self.runner)
        version = self.node_version()
        if self.runner.dry_run or (version is not None and version >= NODE_MINIMUM):
            return None
        if version is None:
            raise ToolchainError("Node.js установлен, но не найден в PATH; открой новый терминал и запусти setup еще раз")
        return (f"Node.js {version[0]}.{version[1]} все еще первый на PATH (другой источник, например nvm): "
                f"переключи его на {shown}+, иначе MCP-серверы через npx не запустятся")

    def ensure(self, tool: str) -> None:
        if self.environment.has(tool):
            return
        log.info("installing %s", tool)
        self.prompter.show(f"Ставлю {tool}…")
        self._install(tool)
        self.refresh_path()
        self.environment.refresh(self.runner)
        if not self.environment.has(tool) and not self.runner.dry_run:
            raise ToolchainError(f"{tool} установлен, но не найден в PATH; открой новый терминал и запусти setup еще раз")

    def _install(self, tool: str) -> None:
        if tool == "claude":
            if self.layout.is_windows:
                self.runner.run(CLAUDE_WINDOWS, interactive=True, env=windows_powershell_env())
            else:
                self.runner.run(CLAUDE_UNIX, interactive=True)
            return
        if self.layout.is_macos:
            self._ensure_brew()
            self.runner.run([self.environment.tools.get("brew", "brew"), "install", *BREW_NAMES[tool]])
        elif self.layout.is_windows:
            if tool == "codex":
                self.runner.run(CODEX_WINDOWS, interactive=True, env=windows_powershell_env())
            else:
                self._winget(WINGET_IDS[tool])
        else:
            if tool == "codex":
                self.ensure_node()
                npm = shutil.which("npm") or "npm"
                self.runner.run([npm, "install", "-g", "--prefix", str(self.layout.home / ".local"), "@openai/codex"])
            elif self.environment.has("apt-get"):
                if not self.apt_updated:
                    self.runner.run(["sudo", "apt-get", "update"], interactive=True)
                    self.apt_updated = True
                self.runner.run(["sudo", "apt-get", "install", "-y", *APT_NAMES[tool].split()], interactive=True)
            else:
                raise ToolchainError(f"не умею ставить {tool} на этом Linux без apt-get: поставь его сам и запусти setup еще раз")

    def _ensure_brew(self) -> None:
        if self.environment.has("brew"):
            return
        if not self.prompter.confirm("install_homebrew", "Для установки программ на macOS нужен Homebrew. Поставить его сейчас (спросит пароль)?", True):
            raise ToolchainError("без Homebrew не поставить недостающие программы")
        self.runner.run(BREW_INSTALL, interactive=True)
        self.refresh_path()
        self.environment.refresh(self.runner)

    def _winget(self, package: str, upgrade: bool = False) -> None:
        if not self.environment.has("winget"):
            raise ToolchainError("нужен winget (App Installer из Microsoft Store), чтобы поставить недостающие программы")
        self.runner.run([self.environment.tools["winget"], "upgrade" if upgrade else "install", "--id", package, "-e",
                         "--source", "winget", "--accept-package-agreements", "--accept-source-agreements"])

    def refresh_path(self) -> None:
        """Installers update PATH for new shells only; this process needs the new directories now."""
        extra = [self.layout.bin_dir, self.layout.data_dir / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
        if self.layout.is_windows:
            extra = [self.layout.bin_dir, self.layout.data_dir / "bin"]
            try:
                import winreg  # noqa: PLC0415 - Windows only

                for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                                  (winreg.HKEY_CURRENT_USER, "Environment")):
                    with winreg.OpenKey(hive, key) as handle:
                        value, _kind = winreg.QueryValueEx(handle, "Path")
                        extra += [Path(os.path.expandvars(part)) for part in value.split(";") if part]
            except (OSError, ImportError) as error:
                log.warning("could not read PATH from the registry: %s", error)
        parts = os.environ.get("PATH", "").split(os.pathsep)
        for directory in extra:
            if str(directory) not in parts and directory.is_dir():
                parts.append(str(directory))
        os.environ["PATH"] = os.pathsep.join(parts)

    def github_mcp_server(self, ledger) -> Path:
        """The github-mcp-server binary: Homebrew on macOS, the verified release asset elsewhere (recorded in the
        ledger as created by the setup, so uninstall removes it)."""
        found = shutil.which("github-mcp-server") or shutil.which("github-mcp-server", path=str(self.layout.data_dir / "bin"))
        if found:
            return Path(found)
        if self.layout.is_macos:
            self._ensure_brew()
            self.runner.run([self.environment.tools.get("brew", "brew"), "install", "github-mcp-server"])
            return Path(shutil.which("github-mcp-server") or "/opt/homebrew/bin/github-mcp-server")
        target = self._github_mcp_release()
        if not self.runner.dry_run:
            ledger.created(target)
        return target

    def _github_mcp_release(self) -> Path:
        system = "Windows" if self.layout.is_windows else "Linux"
        machine = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
        if machine is None:
            raise ToolchainError(f"нет сборки github-mcp-server для {platform.machine()}")
        asset = f"github-mcp-server_{system}_{machine}.{'zip' if self.layout.is_windows else 'tar.gz'}"
        target = self.layout.data_dir / "bin" / ("github-mcp-server.exe" if self.layout.is_windows else "github-mcp-server")
        if self.runner.dry_run:
            self.runner.planned.append(f"download {asset} from {GITHUB_MCP_REPO}")
            return target
        gh = self.environment.tools.get("gh", "gh")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.runner.run([gh, "release", "download", "--repo", GITHUB_MCP_REPO, "--pattern", asset,
                             "--pattern", "*checksums.txt", "--dir", str(directory)])
            checksums = next(directory.glob("*checksums.txt")).read_text(encoding="utf-8")
            expected = next((line.split()[0] for line in checksums.splitlines() if line.endswith(asset)), None)
            actual = hashlib.sha256((directory / asset).read_bytes()).hexdigest()
            if expected != actual:
                raise ToolchainError(f"контрольная сумма {asset} не совпала с опубликованной; файл не установлен")
            name = target.name
            if asset.endswith(".zip"):
                with zipfile.ZipFile(directory / asset) as archive:
                    data = archive.read(name)
            else:
                with tarfile.open(directory / asset) as archive:
                    member = archive.extractfile(name)
                    if member is None:
                        raise ToolchainError(f"в {asset} нет {name}")
                    data = member.read()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o755)
        return target

    def login(self, agent: str) -> None:
        commands = {"claude": [self.environment.tools.get("claude", "claude"), "auth", "login"],
                    "codex": [self.environment.tools.get("codex", "codex"), "login"],
                    "gh": [self.environment.tools.get("gh", "gh"), "auth", "login"]}
        try:
            self.runner.run(commands[agent], interactive=True)
        except CommandError as error:
            raise ToolchainError(f"вход в {agent} не выполнен: {error}") from error
        self.environment.refresh(self.runner)
