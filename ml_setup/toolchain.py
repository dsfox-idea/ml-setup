"""Installing the programs the setup needs, with each operating system's usual installer."""

from __future__ import annotations

import http.client
import hashlib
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
from .ledger import Journal, Ledger
from .linux_packages import LinuxPackages, ToolchainError
from .prompter import Prompter
from .runner import DOWNLOAD, CommandError, CommandRunner

log = logging.getLogger("ml_setup")

CLAUDE_UNIX = ["bash", "-c", "set -o pipefail; curl -fsSL https://claude.ai/install.sh | bash"]
CLAUDE_WINDOWS = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "irm https://claude.ai/install.ps1 | iex"]
# CODEX_NON_INTERACTIVE: at a terminal it would ask whether to start Codex now.
CODEX_UNIX = ["bash", "-c", "set -o pipefail; curl -fsSL https://chatgpt.com/codex/install.sh | CODEX_NON_INTERACTIVE=1 sh"]
CODEX_WINDOWS = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "irm https://chatgpt.com/codex/install.ps1 | iex"]


def windows_powershell_env() -> dict[str, str]:
    """Windows PowerShell started from a PowerShell 7 session inherits its PSModulePath and then cannot load its own
    modules (Get-FileHash is missing and the official installers stop); without the variable it rebuilds the default."""
    return {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
BREW_INSTALL = ["/bin/bash", "-c", "set -o pipefail; curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh | /bin/bash"]
WINGET_IDS = {"git": "Git.Git", "node": "OpenJS.NodeJS.LTS", "gh": "GitHub.cli"}
BREW_NAMES = {"git": ["git"], "node": ["node"], "gh": ["gh"], "codex": ["--cask", "codex"], "github-mcp-server": ["github-mcp-server"]}
GITHUB_MCP_REPO = "github/github-mcp-server"
NODE_MINIMUM = (20, 19)
NODESOURCE = "set -o pipefail; curl -fsSL https://deb.nodesource.com/setup_22.x | "
SANDBOX_HELP = "https://code.claude.com/docs/en/sandbox-troubleshooting"


def download(opener, url: str, target: Path, algorithm: str):
    """The file at `url` in `target`; returns its finished hash object."""
    digest = hashlib.new(algorithm)
    with opener(url, timeout=DOWNLOAD) as response, target.open("wb") as output:
        for chunk in iter(lambda: response.read(1 << 20), b""):
            digest.update(chunk)
            output.write(chunk)
    return digest


class ClaudeFromNpm:
    """The Claude Code binary from its npm platform package. The official installer downloads from
    downloads.claude.ai, which some networks block (HTTP 403) while an npm registry stays reachable. The package
    holds only the binary. npm itself downloads it: from the registry, through the proxy and with the certificates and
    the sign-in the person has in .npmrc, and checks it against the checksum the registry publishes."""

    PACKAGE = "@anthropic-ai/claude-code-{platform}@stable"
    MACHINES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}

    def __init__(self, layout, runner: CommandRunner):
        self.layout, self.runner = layout, runner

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
        self.layout.data_dir.mkdir(parents=True, exist_ok=True)
        # Under the home folder: npm takes the .npmrc, and so the registry, of the nearest folder above that has a
        # package.json, and in /tmp anybody can put one. (--prefix would also hide npm's machine-wide settings.)
        with tempfile.TemporaryDirectory(dir=self.layout.data_dir, prefix="claude.") as temporary:
            self.runner.run([shutil.which("npm") or "npm", "pack", "--loglevel=error", self.PACKAGE.format(platform=self.platform())],
                            cwd=Path(temporary))
            with tarfile.open(next(Path(temporary).glob("*.tgz"), Path(temporary) / "claude.tgz")) as archive:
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


class NodeFromOfficial:
    """The Node.js build of nodejs.org in the person's own folder: no administrator needed. Checked against the sha256
    list published next to it. Built for glibc: Alpine takes its own package. NVM_NODEJS_ORG_MIRROR, the variable of nvm,
    names another server with the same folders."""

    PROGRAMS = ("npm", "npx", "node")  # linked in this order: where there is a node, the others are there too

    def __init__(self, layout, opener=urllib.request.urlopen):
        self.layout, self.opener = layout, opener
        self.folder = layout.data_dir / "node"

    @property
    def release(self) -> str:
        mirror = os.environ.get("NVM_NODEJS_ORG_MIRROR") or "https://nodejs.org/dist"
        if "@" in mirror:  # urllib cannot use a password there, and its error would show it
            raise ToolchainError(tr("в NVM_NODEJS_ORG_MIRROR имя и пароль не поддерживаются: убери их из адреса"))
        return mirror.rstrip("/") + "/latest-v22.x"

    def install(self, journal) -> None:
        machine = ClaudeFromNpm.MACHINES.get(platform.machine().lower())
        with self.opener(f"{self.release}/SHASUMS256.txt", timeout=60) as response:
            listed = re.search(rf"^([0-9a-f]{{64}})  (node-v[\d.]+-linux-{machine})\.tar\.gz$", response.read().decode(), re.M)
        if listed is None:
            raise ToolchainError(tr("нет сборки Node.js для {machine}", machine=platform.machine()))
        expected, name = listed.groups()
        self.folder.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.folder.parent, prefix="node.") as temporary:
            archive = Path(temporary) / "node.tar.gz"
            if download(self.opener, f"{self.release}/{name}.tar.gz", archive, "sha256").hexdigest() != expected:
                raise ToolchainError(tr("контрольная сумма Node.js не совпала с опубликованной; Node.js не установлен"))
            with tarfile.open(archive) as unpacked:
                unpacked.extractall(temporary, filter="data")
            # `npm install -g` would put packages into this folder, which an upgrade and uninstall remove whole.
            (Path(temporary) / name / "lib" / "node_modules" / "npm" / "npmrc").write_text("prefix=${HOME}/.local\n", encoding="utf-8")
            # Each path is on record right before it exists: a killed run's Node is the setup's, and after a failed
            # download a Node the person puts there is not.
            journal.ledger.created(self.folder)
            journal.save()
            if self.folder.exists():
                shutil.rmtree(self.folder)
            os.replace(Path(temporary) / name, self.folder)
        self.layout.bin_dir.mkdir(parents=True, exist_ok=True)
        for link in (self.layout.bin_dir / program for program in self.PROGRAMS):
            if not os.path.lexists(link):  # a file of the person's stays
                journal.ledger.created(link)
                journal.save()
                link.symlink_to(self.folder / "bin" / link.name)

    def owns(self, node: str) -> bool:
        return Path(os.path.realpath(node)).is_relative_to(Path(os.path.realpath(self.folder)))

    def replaced(self, path: Path) -> bool:
        """The person put something of their own in place of a link: uninstall leaves it."""
        return (path.parent == self.layout.bin_dir and path.name in self.PROGRAMS and os.path.lexists(path)
                and not (path.is_symlink() and os.readlink(path) == str(self.folder / "bin" / path.name)))


class Toolchain:
    def __init__(self, environment: Environment, runner: CommandRunner, prompter: Prompter):
        self.environment, self.runner, self.prompter = environment, runner, prompter
        self.layout = environment.layout
        self.packages = LinuxPackages(environment, runner, prompter)
        self.claude_npm = ClaudeFromNpm(self.layout, runner)
        self.node_official = NodeFromOfficial(self.layout)
        self.journal = Journal(Ledger(), None, dry_run=True)  # the installer gives its own: what is created is on record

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
        if self.node_official.owns(str(node)):
            return True
        installed = self.runner.probe(["dpkg", "-s", "nodejs"])
        return node == Path("/usr/bin/node") and bool(installed and installed.returncode == 0)

    def ensure_node(self) -> str | None:
        """Node.js NODE_MINIMUM or newer for the MCP servers that run through npx.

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
        else:
            try:
                self._linux_node(version is not None)
            except (CommandError, ToolchainError) as error:
                if version is None:
                    raise
                return tr("Node.js {major}.{minor} старше {shown}, а обновить его не удалось, MCP-серверы через npx не запустятся: {error}",
                          major=version[0], minor=version[1], shown=shown, error=getattr(error, "reason", "") or error)
        self.refresh_path()
        self.environment.refresh(self.runner)
        version = self.node_version()
        if self.runner.dry_run or (version is not None and version >= NODE_MINIMUM):
            return None
        if version is None:
            raise ToolchainError(tr("Node.js установлен, но не найден в PATH; открой новый терминал и запусти setup еще раз"))
        return (tr("Node.js {major}.{minor} все еще первый на PATH (другой источник, например nvm): переключи его на "
                   "{shown}+, иначе MCP-серверы через npx не запустятся", major=version[0], minor=version[1], shown=shown))

    def _linux_node(self, upgrade: bool) -> None:
        """NodeSource on Debian and Ubuntu, the distribution's package on Alpine, elsewhere (and where those need an
        administrator nobody has) the official build in the person's folder."""
        own = upgrade and self.node_official.owns(self.environment.tools["node"])
        if self.packages.manager == "apk":
            self.packages.install("node")
            return
        if upgrade and not own and not self.packages.allowed:
            raise self.packages.refusal(f"{NODESOURCE}bash - && apt-get install -y nodejs".removeprefix("set -o pipefail; "))
        if self.packages.manager == "apt-get" and self.packages.allowed and not own:
            try:
                self._ensure_downloader()
                shell = " ".join(self.packages.as_root(["bash", "-"])).replace("sudo ", "sudo -E ")
                self.runner.run(["bash", "-c", NODESOURCE + shell], interactive=True)
                self.runner.run(self.packages.as_root(["apt-get", "install", "-y", "nodejs"]), interactive=True)
                return
            except (CommandError, ToolchainError) as error:
                if upgrade:  # the system's Node is before the person's folder on PATH: a build there would change nothing
                    raise
                log.warning("Node.js from NodeSource failed, taking the official build: %s", error)
        if self.runner.dry_run:
            self.runner.planned.append(f"download Node.js from {self.node_official.release}")
            return
        try:
            self.node_official.install(self.journal)
        except (OSError, ValueError, tarfile.TarError, http.client.HTTPException) as error:
            raise ToolchainError(tr("Node.js не установлен: {error}", error=error)) from error

    def ensure_sandbox(self) -> str | None:
        """What both agents' command sandboxes need on Linux. The setup goes on without them: a warning is returned."""
        missing = [tool for tool in ("bwrap", "socat") if not self.environment.has(tool)]
        if missing:
            self.prompter.show(tr("Ставлю {tool}…", tool=", ".join(missing)))
            try:
                self.packages.install(*missing)
            except (CommandError, ToolchainError) as error:
                return tr("Песочница для команд агентов не работает, не поставлены {tools}: {error}",
                          tools=", ".join(missing), error=getattr(error, "reason", "") or error)
            self.runner.planned_tools.update(missing)
            self.environment.refresh(self.runner)
        return None if self.runner.dry_run or not self.environment.has("bwrap") else self.sandbox_refusal()

    def sandbox_refusal(self) -> str | None:
        """Why bubblewrap does not start here; None when it does."""
        started = self.runner.probe([self.environment.tools["bwrap"], "--unshare-user", "--unshare-net", "--ro-bind", "/", "/", "true"])
        if started is None or started.returncode == 0:
            return None
        return tr("Песочница для команд агентов не запускается, система запрещает bubblewrap: {error}. Что сделать: {help}",
                  error=started.stderr.strip().rstrip(".").splitlines()[-1] if started.stderr.strip() else started.returncode, help=SANDBOX_HELP)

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
                    self._ensure_downloader()
                    self.runner.run(CLAUDE_UNIX)
            except (CommandError, ToolchainError) as official:
                log.warning("official Claude installer failed, trying the npm registry: %s", official)
                self.prompter.show(tr("Официальный установщик Claude не сработал, ставлю Claude из npm-реестра…"))
                if self.runner.dry_run:
                    self.runner.planned.append("download Claude Code from the npm registry")
                    return
                try:
                    if self.layout.is_linux and not shutil.which("npm"):
                        self.packages.install("node")  # Debian and others package npm apart from Node.js
                    self.claude_npm.install()
                except (OSError, KeyError, tarfile.TarError, CommandError, ToolchainError) as error:
                    raise ToolchainError(tr("Claude не установлен: официальный установщик ({official}) и npm-реестр ({error}) недоступны",
                                            official=getattr(official, "reason", "") or official,
                                            error=getattr(error, "reason", "") or error)) from error
            return
        if tool == "codex" and self._codex_official():
            return
        if self.layout.is_macos:
            self._ensure_brew()
            self.runner.run([self.environment.tools.get("brew", "brew"), "install", *BREW_NAMES[tool]])
        elif self.layout.is_windows:
            self._winget(WINGET_IDS[tool])
        else:
            if tool == "codex":
                self.ensure_node()
                npm = shutil.which("npm") or "npm"
                self.runner.run([npm, "install", "-g", "--prefix", str(self.layout.home / ".local"), "@openai/codex"])
            else:
                self.packages.install(tool)

    def _codex_official(self) -> bool:
        """Codex by its own installer. False: it did not work, and Homebrew (macOS) or npm (Linux) has Codex too."""
        if self.layout.is_windows:
            self.runner.run(CODEX_WINDOWS, env=windows_powershell_env())
            return True
        try:
            self._ensure_downloader()
            self.runner.run(CODEX_UNIX)
            return True
        except (CommandError, ToolchainError) as official:
            log.warning("official Codex installer failed, trying the package manager: %s", official)
            self.prompter.show(tr("Официальный установщик Codex не сработал, ставлю Codex через {manager}…",
                                  manager="Homebrew" if self.layout.is_macos else "npm"))
            return False

    def _ensure_downloader(self) -> None:
        """The official installers are bash scripts downloaded with curl; macOS has both, a clean Linux may not."""
        if self.layout.is_macos:
            return
        for tool in ("bash", "curl"):
            self.ensure(tool)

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
            # On Windows `which` spells the suffix as PATHEXT does (.EXE): the same file keeps the path it was registered
            # with, or every run would register the server again.
            target = self._github_mcp_target()
            return target if Path(found) == target else Path(found)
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

    def login(self, agent: str) -> None:
        commands = {"claude": [self.environment.tools.get("claude", "claude"), "auth", "login"],
                    "codex": [self.environment.tools.get("codex", "codex"), "login"],
                    "gh": [self.environment.tools.get("gh", "gh"), "auth", "login"]}
        try:
            self.runner.run(commands[agent], interactive=True)
        except CommandError as error:
            raise ToolchainError(tr("вход в {agent} не выполнен: {error}", agent=agent, error=error)) from error
        self.environment.refresh(self.runner)
