"""Installing the programs the setup needs, with each operating system's usual installer."""

from __future__ import annotations

import base64
import http.client
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from .i18n import tr
from .detect import Environment, extend_path
from .prompter import Prompter
from .runner import DOWNLOAD, CommandError, CommandRunner

log = logging.getLogger("ml_setup")

CLAUDE_UNIX = ["bash", "-c", "set -o pipefail; curl -fsSL https://claude.ai/install.sh | bash"]
CLAUDE_WINDOWS = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "irm https://claude.ai/install.ps1 | iex"]
CODEX_WINDOWS = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "irm https://chatgpt.com/codex/install.ps1 | iex"]


def windows_powershell_env() -> dict[str, str]:
    """Windows PowerShell started from a PowerShell 7 session inherits its PSModulePath and then cannot load its own
    modules (Get-FileHash is missing and the official installers stop); without the variable it rebuilds the default."""
    return {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
BREW_INSTALL = ["/bin/bash", "-c", "set -o pipefail; curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh | /bin/bash"]
WINGET_IDS = {"git": "Git.Git", "node": "OpenJS.NodeJS.LTS", "gh": "GitHub.cli"}
BREW_NAMES = {"git": ["git"], "node": ["node"], "gh": ["gh"], "codex": ["--cask", "codex"], "github-mcp-server": ["github-mcp-server"]}
APT_NAMES = {"git": "git", "node": "nodejs npm", "gh": "gh"}
GITHUB_MCP_REPO = "github/github-mcp-server"
NODE_MINIMUM = (20, 19)
CODEX_SECURITY = "@openai/codex-security@0.12.1"  # pinned: its scan report feeds the security reviewer
CODEX_SECURITY_NODE = (((22, 13), (23, 0)), ((24, 0), (25, 0)), ((26, 0), (27, 0)))  # its engines: ^22.13 || ^24 || ^26
NODESOURCE = ["bash", "-c", "set -o pipefail; curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -"]


class ToolchainError(RuntimeError):
    pass


class ClaudeFromNpm:
    """The Claude Code binary from its npm platform package. The official installer downloads from
    downloads.claude.ai, which some networks block (HTTP 403) while the npm registry stays reachable. The package
    holds only the binary; the tarball is checked against the sha512 the registry publishes for it."""

    REGISTRY = "https://registry.npmjs.org/@anthropic-ai/claude-code-{platform}/stable"
    MACHINES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}

    def __init__(self, layout, opener=urllib.request.urlopen):
        self.layout, self.opener = layout, opener

    def platform(self) -> str:
        machine = self.MACHINES.get(platform.machine().lower())
        if machine is None:
            raise ToolchainError(tr("нет сборки Claude Code для {machine}", machine=platform.machine()))
        if self.layout.is_windows:
            return f"win32-{machine}"
        if self.layout.is_macos:
            return f"darwin-{machine}"
        musl = any(Path("/lib").glob("ld-musl-*"))
        return f"linux-{machine}" + ("-musl" if musl else "")

    def install(self) -> Path:
        name = "claude.exe" if self.layout.is_windows else "claude"
        target = self.layout.bin_dir / name
        url = self.REGISTRY.format(platform=self.platform())
        with self.opener(url, timeout=60) as response:
            dist = json.load(response)["dist"]
        algorithm, _, expected = dist["integrity"].partition("-")
        if algorithm != "sha512":
            raise ToolchainError(tr("npm-реестр дал контрольную сумму {algorithm}, а не sha512; Claude не установлен", algorithm=algorithm))
        log.info("claude from %s", dist["tarball"])
        with tempfile.TemporaryDirectory() as temporary:
            archive_path = Path(temporary) / "claude.tgz"
            digest = hashlib.sha512()
            with self.opener(dist["tarball"], timeout=DOWNLOAD) as response, archive_path.open("wb") as archive_file:
                for chunk in iter(lambda: response.read(1 << 20), b""):
                    digest.update(chunk)
                    archive_file.write(chunk)
            if base64.b64encode(digest.digest()).decode() != expected:
                raise ToolchainError(tr("контрольная сумма пакета Claude из npm-реестра не совпала с опубликованной; Claude не установлен"))
            with tarfile.open(archive_path) as archive:
                member = archive.extractfile(f"package/{name}")
                if member is None:
                    raise ToolchainError(tr("в пакете Claude из npm-реестра нет {name}", name=name))
                target.parent.mkdir(parents=True, exist_ok=True)
                partial = target.with_name(name + ".part")
                with partial.open("wb") as output:
                    shutil.copyfileobj(member, output)
        partial.chmod(0o755)
        os.replace(partial, target)
        return target


class Toolchain:
    def __init__(self, environment: Environment, runner: CommandRunner, prompter: Prompter):
        self.environment, self.runner, self.prompter = environment, runner, prompter
        self.layout = environment.layout
        self.apt_updated = False
        self.claude_npm = ClaudeFromNpm(self.layout)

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
            return (tr("Node.js {major}.{minor} на PATH старше {shown} и поставлен не системным установщиком (nvm или вручную): "
                       "обнови его сам (например, nvm install 22), иначе MCP-серверы через npx не запустятся",
                       major=version[0], minor=version[1], shown=shown))
        log.info("node %s is missing or older than %s", version, shown)
        self.prompter.show(tr("Ставлю Node.js {shown}+…", shown=shown) if version is None else tr("Node.js {major} устарел, обновляю…", major=version[0]))
        if self.layout.is_macos:
            self._ensure_brew()
            self.runner.run([self.environment.tools.get("brew", "brew"), "upgrade" if version else "install", "node"])
        elif self.layout.is_windows:
            self._winget(WINGET_IDS["node"], upgrade=version is not None)
        elif self.environment.has("apt-get"):
            self.runner.run(NODESOURCE, interactive=True)
            self.runner.run(["sudo", "apt-get", "install", "-y", "nodejs"], interactive=True)
        else:
            raise ToolchainError(tr("нужен Node.js {shown}+: поставь его сам и запусти setup еще раз", shown=shown))
        self.refresh_path()
        self.environment.refresh(self.runner)
        version = self.node_version()
        if self.runner.dry_run or (version is not None and version >= NODE_MINIMUM):
            return None
        if version is None:
            raise ToolchainError(tr("Node.js установлен, но не найден в PATH; открой новый терминал и запусти setup еще раз"))
        return (tr("Node.js {major}.{minor} все еще первый на PATH (другой источник, например nvm): переключи его на "
                   "{shown}+, иначе MCP-серверы через npx не запустятся", major=version[0], minor=version[1], shown=shown))

    def ensure(self, tool: str) -> None:
        if self.environment.has(tool):
            return
        log.info("installing %s", tool)
        self.prompter.show(tr("Ставлю {tool}…", tool=tool))
        self._install(tool)
        if self.runner.dry_run:
            self.runner.planned_tools.add(tool)
        self.refresh_path()
        self.environment.refresh(self.runner)
        if not self.environment.has(tool) and not self.runner.dry_run:
            raise ToolchainError(tr("{tool} установлен, но не найден в PATH; открой новый терминал и запусти setup еще раз", tool=tool))

    def _install(self, tool: str) -> None:
        if tool == "claude":
            # The installers ask nothing: they run with the install limit and a "still running" line.
            try:
                if self.layout.is_windows:
                    self.runner.run(CLAUDE_WINDOWS, env=windows_powershell_env())
                else:
                    self.runner.run(CLAUDE_UNIX)
            except CommandError as official:
                log.warning("official Claude installer failed, trying the npm registry: %s", official)
                self.prompter.show(tr("Официальный установщик Claude не сработал, ставлю Claude из npm-реестра…"))
                try:
                    self.claude_npm.install()
                except (OSError, ValueError, KeyError, tarfile.TarError, http.client.HTTPException, ToolchainError) as error:
                    raise ToolchainError(tr("Claude не установлен: официальный установщик ({official}) и npm-реестр ({error}) недоступны",
                                            official=official.reason or official, error=error)) from error
            return
        if self.layout.is_macos:
            self._ensure_brew()
            self.runner.run([self.environment.tools.get("brew", "brew"), "install", *BREW_NAMES[tool]])
        elif self.layout.is_windows:
            if tool == "codex":
                self.runner.run(CODEX_WINDOWS, env=windows_powershell_env())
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
                raise ToolchainError(tr("не умею ставить {tool} на этом Linux без apt-get: поставь его сам и запусти setup еще раз", tool=tool))

    def _ensure_brew(self) -> None:
        if self.environment.has("brew"):
            return
        if not self.prompter.confirm("install_homebrew", tr("Для установки программ на macOS нужен Homebrew. Поставить его сейчас (спросит пароль)?"), True):
            raise ToolchainError(tr("без Homebrew не поставить недостающие программы"))
        self.runner.run(BREW_INSTALL, interactive=True)
        self.refresh_path()
        self.environment.refresh(self.runner)

    def _winget(self, package: str, upgrade: bool = False) -> None:
        if not self.environment.has("winget"):
            raise ToolchainError(tr("нужен winget (App Installer из Microsoft Store), чтобы поставить недостающие программы"))
        self.runner.run([self.environment.tools["winget"], "upgrade" if upgrade else "install", "--id", package, "-e",
                         "--source", "winget", "--accept-package-agreements", "--accept-source-agreements"])

    def refresh_path(self) -> None:
        extend_path(self.layout)

    def github_mcp_server(self, journal) -> Path:
        """The github-mcp-server binary: Homebrew on macOS, the verified release asset elsewhere (recorded in the
        ledger as created by the setup, so uninstall removes it)."""
        found = shutil.which("github-mcp-server") or shutil.which("github-mcp-server", path=str(self.layout.data_dir / "bin"))
        if found:
            return Path(found)
        if self.layout.is_macos:
            self._ensure_brew()
            self.runner.run([self.environment.tools.get("brew", "brew"), "install", "github-mcp-server"])
            return Path(shutil.which("github-mcp-server") or "/opt/homebrew/bin/github-mcp-server")
        # On record before it exists: a killed run's binary is the setup's, and uninstall removes it.
        journal.ledger.created(self._github_mcp_target())
        journal.save()
        return self._github_mcp_release()

    def _github_mcp_target(self) -> Path:
        return self.layout.data_dir / "bin" / ("github-mcp-server.exe" if self.layout.is_windows else "github-mcp-server")

    def _github_mcp_release(self) -> Path:
        system = "Windows" if self.layout.is_windows else "Linux"
        machine = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
        if machine is None:
            raise ToolchainError(tr("нет сборки github-mcp-server для {machine}", machine=platform.machine()))
        asset = f"github-mcp-server_{system}_{machine}.{'zip' if self.layout.is_windows else 'tar.gz'}"
        target = self._github_mcp_target()
        if self.runner.dry_run:
            self.runner.planned.append(f"download {asset} from {GITHUB_MCP_REPO}")
            return target
        gh = self.environment.tools.get("gh", "gh")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.runner.run([gh, "release", "download", "--repo", GITHUB_MCP_REPO, "--pattern", asset,
                             "--pattern", "*checksums.txt", "--dir", str(directory)], timeout=DOWNLOAD)
            listed = next(directory.glob("*checksums.txt"), None)
            if listed is None or not (directory / asset).is_file():
                raise ToolchainError(tr("релиз {github_mcp_repo} не дал {asset} и контрольные суммы; файл не установлен", github_mcp_repo=GITHUB_MCP_REPO, asset=asset))
            checksums = listed.read_text(encoding="utf-8")
            expected = next((line.split()[0] for line in checksums.splitlines() if line.endswith(asset)), None)
            actual = hashlib.sha256((directory / asset).read_bytes()).hexdigest()
            if expected != actual:
                raise ToolchainError(tr("контрольная сумма {asset} не совпала с опубликованной; файл не установлен", asset=asset))
            name = target.name
            if asset.endswith(".zip"):
                with zipfile.ZipFile(directory / asset) as archive:
                    data = archive.read(name)
            else:
                with tarfile.open(directory / asset) as archive:
                    member = archive.extractfile(name)
                    if member is None:
                        raise ToolchainError(tr("в {asset} нет {name}", asset=asset, name=name))
                    data = member.read()
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".part")  # a binary cut short must not pass for a whole one
            partial.write_bytes(data)
            partial.chmod(0o755)
            os.replace(partial, target)
        return target

    def ensure_codex_security(self) -> str | None:
        """OpenAI codex-security from npm, for the security reviewer's `cs scan --diff`. It needs Node 22.13+ within
        22.x, or 24+; with another Node it is left out and the returned warning says so (the reviewer works without)."""
        if self.environment.has("codex-security"):
            return None
        version = self.node_version()
        if version is None or not any(low <= version < high for low, high in CODEX_SECURITY_NODE):
            shown = ".".join(map(str, version)) if version else tr("нет")
            return tr("codex-security не поставлен: нужен Node.js 22.13+, 24 или 26, а на PATH {shown}; ревьюер безопасности "
                      "работает без его отчета", shown=shown)
        npm = shutil.which("npm") or "npm"
        prefix = [] if self.layout.is_windows else ["--prefix", str(self.layout.home / ".local")]
        self.prompter.show(tr("Ставлю {tool}…", tool="codex-security"))
        self.runner.run([npm, "install", "-g", *prefix, CODEX_SECURITY])
        if self.runner.dry_run:
            self.runner.planned_tools.add("codex-security")
        self.refresh_path()
        self.environment.refresh(self.runner)
        if not self.environment.has("codex-security") and not self.runner.dry_run:
            raise ToolchainError(tr("{tool} установлен, но не найден в PATH; открой новый терминал и запусти setup еще раз",
                                    tool="codex-security"))
        return None

    def login(self, agent: str) -> None:
        commands = {"claude": [self.environment.tools.get("claude", "claude"), "auth", "login"],
                    "codex": [self.environment.tools.get("codex", "codex"), "login"],
                    "codex-security": [self.environment.tools.get("codex-security", "codex-security"), "login"],
                    "gh": [self.environment.tools.get("gh", "gh"), "auth", "login"]}
        try:
            self.runner.run(commands[agent], interactive=True)
        except CommandError as error:
            raise ToolchainError(tr("вход в {agent} не выполнен: {error}", agent=agent, error=error)) from error
        self.environment.refresh(self.runner)
