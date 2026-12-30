"""A machine that has nothing yet: which agents the wizard offers, and how the missing programs are installed."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from ml_setup.detect import AgentLogin, Environment  # noqa: E402
from ml_setup.ledger import Journal, Ledger  # noqa: E402
from ml_setup.linux_packages import LinuxPackages  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.runner import CommandError, CommandRunner  # noqa: E402
from ml_setup.toolchain import SANDBOX_HELP, NodeFromOfficial, Toolchain, ToolchainError  # noqa: E402
from ml_setup.wizard import Wizard  # noqa: E402
from test_support import HermeticTest  # noqa: E402

MISSING, INSTALLED, SIGNED_IN = AgentLogin(False, False), AgentLogin(True, False), AgentLogin(True, True)


class Questions(AnswersPrompter):
    """Takes every default and remembers what the person was shown."""

    def __init__(self, answers: dict | None = None):
        super().__init__(answers or {})
        self.asked: dict[str, tuple[list, list]] = {}
        self.shown: list[str] = []

    def choose_many(self, key, question, options, defaults):
        self.asked[key] = (options, list(defaults))
        return super().choose_many(key, question, options, defaults)

    def show(self, text: str) -> None:
        self.shown.append(text)


class AgentChoiceTest(HermeticTest):
    def wizard(self, claude: AgentLogin, codex: AgentLogin, previous: list[str] | None = None) -> Wizard:
        environment = Environment(OsLayout(self.test_home, "linux"), claude=claude, codex=codex)
        profile = Profile(agents=previous, name="Ann", personal_email="a@example.org") if previous else None
        return Wizard(environment, Questions(), profile)

    def test_a_first_run_ticks_both_agents_whatever_is_installed(self):
        for claude, codex in ((MISSING, MISSING), (SIGNED_IN, MISSING), (MISSING, SIGNED_IN), (INSTALLED, MISSING)):
            with self.subTest(claude=claude, codex=codex):
                wizard = self.wizard(claude, codex)
                self.assertEqual(wizard.agents(), ["claude", "codex"])
                labels = dict(wizard.prompter.asked["agents"][0])
                for agent, login in (("claude", claude), ("codex", codex)):
                    self.assertEqual("сетап поставит" in labels[agent], not login.installed, labels[agent])

    def test_two_signed_in_agents_need_no_question(self):
        wizard = self.wizard(SIGNED_IN, SIGNED_IN)
        self.assertEqual(wizard.agents(), ["claude", "codex"])
        self.assertEqual(wizard.prompter.asked, {})

    def test_a_later_run_keeps_the_choice_and_says_how_to_add_the_other(self):
        wizard = self.wizard(SIGNED_IN, MISSING, previous=["claude"])
        sections = wizard.sections()
        self.assertEqual(wizard.build(sections, []).agents, ["claude"])
        self.assertNotIn("agents", wizard.prompter.asked)
        self.assertIn("не подключен: Codex", "\n".join(wizard.prompter.shown))
        self.assertEqual(wizard.agents(always_ask=True), ["claude"], "the ticks are the person's own")
        self.assertNotIn("не подключен", wizard.summary(Profile(agents=["claude", "codex"])))


class Programs(CommandRunner):
    """Programs appear when their installer runs; an installer whose command holds a word of `broken` fails."""

    def __init__(self, tools: set[str], broken: tuple[str, ...] = ()):
        super().__init__()
        self.tools, self.broken, self.commands = set(tools), broken, []
        self.broken_once = ""

    def which(self, name: str) -> str | None:
        return f"/usr/bin/{name}" if name in self.tools else None

    def probe(self, argv, timeout=30, **_options):
        if argv[1:] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, "v22.12.0\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def run(self, argv, **_options) -> str:
        command = " ".join(argv)
        self.commands.append(command)
        once, self.broken_once = self.broken_once, ""
        for word in (*self.broken, *([once] if once else [])):
            if word in command:
                raise CommandError(f"{command}: 403", command, "403")
        for tool, marks in {"codex": ("codex/install.sh", "@openai/codex", "--cask codex"), "claude": ("claude.ai/install.sh",),
                            "git": ("-y git", "install git"), "curl": ("-y curl",), "node": ("-y nodejs", "add nodejs"),
                            "bash": ("-y bash", "add bash"), "bwrap": ("bubblewrap",), "socat": ("socat",),
                            "brew": ("Homebrew/install",)}.items():
            if any(mark in command for mark in marks):
                self.tools.add(tool)
        return ""


class InstallationTest(HermeticTest):
    def ensure(self, tool: str, system: str, runner: Programs) -> list[str]:
        environment = Environment(OsLayout(self.test_home, system))
        environment.refresh(runner)
        self.prompter = Questions({"install_homebrew": "yes"})
        toolchain = Toolchain(environment, runner, self.prompter)
        with mock.patch.object(toolchain, "refresh_path"):
            toolchain.ensure(tool)
        self.assertTrue(environment.has(tool))
        return runner.commands

    def test_codex_comes_from_its_own_installer_without_homebrew_or_npm(self):
        for system in ("darwin", "linux"):
            with self.subTest(system=system):
                commands = self.ensure("codex", system, Programs({"bash", "curl", "apt-get"}))
                self.assertEqual(len(commands), 1, commands)
                self.assertIn("https://chatgpt.com/codex/install.sh", commands[0])
                self.assertIn("CODEX_NON_INTERACTIVE=1", commands[0])

    def test_where_that_installer_is_blocked_the_package_manager_brings_codex(self):
        blocked = ("chatgpt.com",)
        self.assertIn("brew install --cask codex", self.ensure("codex", "darwin", Programs({"curl"}, blocked))[-1])
        self.assertIn("@openai/codex", self.ensure("codex", "linux", Programs({"bash", "curl", "node"}, blocked))[-1])
        self.assertIn("npm", "\n".join(self.prompter.shown))

    def test_an_installed_codex_stays_as_it_is(self):
        self.assertEqual(self.ensure("codex", "darwin", Programs({"codex"})), [])

    def test_a_linux_without_curl_gets_it_before_the_first_download(self):
        for tool in ("claude", "codex"):
            with self.subTest(tool=tool):
                commands = self.ensure(tool, "linux", Programs({"bash", "apt-get", "sudo"}))
                self.assertIn("curl ca-certificates", commands[1])
                self.assertIn("install.sh", commands[2])
        commands = self.ensure("codex", "linux", Programs({"bash", "curl"}))
        self.assertEqual(len(commands), 1, "curl is there: nothing asks for a password")

    def test_without_curl_and_apt_claude_still_comes_from_the_npm_registry(self):
        runner = Programs(set())
        toolchain = Toolchain(Environment(OsLayout(self.test_home, "linux")), runner, Questions())
        with mock.patch.object(toolchain, "refresh_path"), mock.patch("ml_setup.toolchain.shutil.which", return_value="/opt/node/bin/npm"), \
                mock.patch.object(toolchain.claude_npm, "install", side_effect=lambda: runner.tools.add("claude")):
            toolchain.ensure("claude")
        with mock.patch.object(toolchain, "refresh_path"), self.assertRaises(ToolchainError):
            toolchain.ensure("git")


class LinuxTest(HermeticTest):
    """Every distribution of the table, with root, with sudo and with neither."""

    def toolchain(self, *tools: str, broken: tuple[str, ...] = (), root: bool = False) -> Toolchain:
        self.runner = Programs(set(tools), broken)
        environment = Environment(OsLayout(self.test_home, "linux"))
        environment.refresh(self.runner)
        patcher = mock.patch.object(LinuxPackages, "is_root", staticmethod(lambda: root))
        patcher.start()
        self.addCleanup(patcher.stop)
        toolchain = Toolchain(environment, self.runner, Questions())
        toolchain.refresh_path = lambda: None
        toolchain.node_official.install = lambda journal: self.runner.tools.add("node")
        return toolchain

    def test_each_distribution_installs_with_its_own_package_manager(self):
        for manager, git, gh, refreshes in (
                ("apt-get", "apt-get install -y git", "apt-get install -y gh", True),
                ("dnf", "dnf install -y git", "dnf install -y gh", False),
                ("pacman", "pacman -S --needed --noconfirm git", "pacman -S --needed --noconfirm github-cli", True),
                ("zypper", "zypper --non-interactive install git", "zypper --non-interactive install gh", False),
                ("apk", "apk add git", "apk add github-cli", True)):
            for root in (True, False):
                with self.subTest(manager=manager, root=root), mock.patch("pathlib.Path.glob", return_value=iter(())):
                    toolchain = self.toolchain(manager, *([] if root else ["sudo"]), root=root)
                    toolchain.packages.install("git")
                    toolchain.packages.install("gh")
                    commands = self.runner.commands
                    self.assertEqual(all(command.startswith("sudo ") for command in commands), not root, commands)
                    plain = [command.removeprefix("sudo ") for command in commands]
                    self.assertEqual(plain[-2:], [git, gh])
                    self.assertEqual(len(plain), 3 if refreshes else 2, "the lists are fetched once")

    def test_a_red_hat_without_gh_gets_it_from_the_repository_of_gh(self):
        toolchain = self.toolchain("dnf", root=True)
        self.runner.broken_once = "dnf install -y gh"
        with mock.patch.object(Path, "exists", return_value=False):
            toolchain.packages.install("gh")
        self.assertEqual([command.split()[1] for command in self.runner.commands], ["install", "install", "config-manager", "install"])
        toolchain = self.toolchain("dnf", root=True, broken=("-y gh",))
        with mock.patch.object(Path, "exists", return_value=True), self.assertRaises(CommandError):
            toolchain.packages.install("gh")
        self.assertEqual(len(self.runner.commands), 1, "Fedora has gh: no repository is added")
        self.runner.broken = ("-y git",)
        with self.assertRaises(CommandError):
            toolchain.packages.install("git")

    def test_an_arch_with_package_lists_is_not_upgraded_in_part(self):
        with mock.patch("pathlib.Path.glob", return_value=iter([Path("core.db")])):
            self.toolchain("pacman", root=True).packages.install("git")
        self.assertEqual(self.runner.commands, ["pacman -S --needed --noconfirm git"])

    def test_without_root_and_sudo_the_error_names_the_command(self):
        with self.assertRaisesRegex(ToolchainError, "Попроси администратора выполнить: dnf install -y git "):
            self.toolchain("dnf").ensure("git")
        with self.assertRaisesRegex(ToolchainError, "apt-get update && apt-get install -y git "):
            self.toolchain("apt-get").ensure("git")
        with mock.patch.object(Path, "exists", return_value=False), self.assertRaisesRegex(ToolchainError, "gh-cli.repo && dnf install -y gh "):
            self.toolchain("dnf").packages.install("gh")
        self.assertEqual(self.runner.commands, [])

    def test_an_unknown_distribution_says_what_it_looked_for(self):
        with self.assertRaisesRegex(ToolchainError, "apt-get, dnf, pacman, zypper, apk"):
            self.toolchain("emerge", root=True).ensure("git")

    def test_node_comes_from_where_the_machine_allows(self):
        for tools, root, broken, commands in (
                ({"dnf"}, True, (), 0), ({"pacman", "sudo"}, False, (), 0), ({"apt-get", "bash", "curl"}, False, (), 0),
                ({"apk"}, True, (), 2), ({"apt-get", "bash", "curl", "sudo"}, False, (), 2),
                ({"apt-get", "bash", "curl"}, True, ("nodesource",), 1)):
            with self.subTest(tools=tools, root=root, broken=broken):
                self.assertIsNone(self.toolchain(*tools, broken=broken, root=root).ensure_node())
                self.assertEqual(len(self.runner.commands), commands, self.runner.commands)
        with self.assertNoLogs("ml_setup", "WARNING"):
            self.toolchain("apt-get", "bash", "curl").ensure_node()

    @unittest.skipIf(os.name == "nt", "the folder of the system's programs is a path of Linux")
    def test_an_old_node_of_the_system_is_upgraded_there_or_the_report_says_how(self):
        old = subprocess.CompletedProcess([], 0, "v18.1.0\n", "")
        for tools, broken, said in (({"sudo"}, ("nodesource",), "403"), (set(), (), "setup_22.x | bash - && apt-get install -y nodejs")):
            with self.subTest(tools=tools):
                toolchain = self.toolchain("apt-get", "bash", "curl", "node", *tools, broken=broken)
                self.runner.probe = lambda argv, **_options: old
                toolchain.node_official.folder.mkdir(parents=True, exist_ok=True)  # left by an earlier run
                toolchain.node_official.install = lambda journal: self.fail("a second Node behind the first changes nothing")
                self.assertIn(said, toolchain.ensure_node())

    def test_nodesource_runs_without_sudo_for_root(self):
        self.toolchain("apt-get", "bash", "curl", root=True).ensure_node()
        self.assertNotIn("sudo", " ".join(self.runner.commands))
        self.toolchain("apt-get", "bash", "curl", "sudo").ensure_node()
        self.assertIn("| sudo -E bash -", self.runner.commands[0])

    def test_alpine_gets_bash_before_the_installer_of_claude(self):
        self.toolchain("apk", "curl", root=True).ensure("claude")
        self.assertIn("apk add bash", self.runner.commands)
        self.assertIn("claude.ai/install.sh", self.runner.commands[-1])

    def test_the_sandbox_programs_are_installed_together(self):
        self.assertIsNone(self.toolchain("dnf", root=True).ensure_sandbox())
        self.assertEqual(self.runner.commands, ["dnf install -y bubblewrap socat"])
        self.assertIsNone(self.toolchain("dnf", "bwrap", "socat").ensure_sandbox())
        self.assertEqual(self.runner.commands, [])

    def test_without_the_sandbox_the_setup_goes_on_with_a_warning(self):
        self.assertIn("dnf install -y bubblewrap socat", self.toolchain("dnf").ensure_sandbox())
        self.assertIn("403", self.toolchain("dnf", root=True, broken=("socat",)).ensure_sandbox())
        toolchain = self.toolchain("bwrap", "socat")
        self.runner.probe = lambda argv, **_options: subprocess.CompletedProcess(argv, 1, "", "bwrap: setting up uid map: Permission denied\n")
        warning = toolchain.ensure_sandbox()
        self.assertIn("setting up uid map: Permission denied", warning)
        self.assertIn(SANDBOX_HELP, warning)


class OfficialNodeTest(HermeticTest):
    NAME = "node-v22.99.0-linux-x64"

    def node(self, content: bytes = b"node", checksum: str | None = None) -> NodeFromOfficial:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as packed:
            for name in (*(f"bin/{program}" for program in NodeFromOfficial.PROGRAMS), "lib/node_modules/npm/index.js"):
                member = tarfile.TarInfo(f"{self.NAME}/{name}")
                member.size, member.mode = len(content), 0o755
                packed.addfile(member, io.BytesIO(content))
        checksum = checksum or hashlib.sha256(archive.getvalue()).hexdigest()
        listing = f"{'0' * 64}  {self.NAME}.tar.xz\n{checksum}  {self.NAME}.tar.gz\n".encode()
        served = {"SHASUMS256.txt": listing, f"{self.NAME}.tar.gz": archive.getvalue()}
        patcher = mock.patch("platform.machine", return_value="x86_64")
        patcher.start()
        self.addCleanup(patcher.stop)
        return NodeFromOfficial(OsLayout(self.test_home, "linux"), lambda url, timeout: io.BytesIO(served[url.rpartition("/")[2]]))

    def journal(self) -> Journal:
        return Journal(Ledger(), self.test_home / "config", dry_run=False)

    def test_the_checked_build_is_linked_and_on_record(self):
        journal, bin_dir = self.journal(), self.test_home / ".local" / "bin"
        self.node().install(journal)
        self.assertEqual((bin_dir / "node").read_bytes(), b"node")
        self.assertEqual(len(Ledger.load(self.test_home / "config").created_paths), 4)
        self.node(b"newer").install(journal)
        self.assertEqual((bin_dir / "npx").read_bytes(), b"newer")
        self.assertEqual([path.name for path in (self.test_home / ".local" / "share" / "ml-setup").iterdir()], ["node"])

    def test_the_folder_is_on_record_before_it_is_there(self):
        real, recorded = os.replace, {}

        def replace(source, target):
            recorded[str(target)] = Ledger.load(self.test_home / "config").created_paths
            return real(source, target)

        node = self.node()
        with mock.patch.object(os, "replace", replace):
            node.install(self.journal())
        self.assertEqual(recorded[str(node.folder)], [str(node.folder)])

    def test_a_wrong_checksum_installs_nothing_and_claims_nothing(self):
        journal = self.journal()
        with self.assertRaisesRegex(ToolchainError, "контрольная сумма"):
            self.node(checksum="1" * 64).install(journal)
        self.assertFalse(os.path.lexists(self.test_home / ".local" / "bin" / "node"))
        self.assertEqual(journal.ledger.created_paths, [], "a Node the person puts there later is theirs")

    def test_a_run_killed_between_the_links_leaves_no_node_to_take_for_a_whole_one(self):
        real = Path.symlink_to

        def once(path, target):
            real(path, target)
            raise KeyboardInterrupt

        with mock.patch.object(Path, "symlink_to", once), self.assertRaises(KeyboardInterrupt):
            self.node().install(self.journal())
        self.assertFalse(os.path.lexists(self.test_home / ".local" / "bin" / "node"))

    @unittest.skipIf(os.name == "nt", "Windows writes the target of a link in another way")
    def test_a_node_put_in_place_of_the_link_is_the_persons(self):
        node, bin_dir = self.node(), self.test_home / ".local" / "bin"
        node.install(self.journal())
        (bin_dir / "node").unlink()
        (bin_dir / "node").write_text("mine")
        self.assertEqual([node.replaced(bin_dir / name) for name in ("node", "npx")], [True, False])

    def test_a_file_of_the_persons_is_neither_replaced_nor_recorded(self):
        npm = self.test_home / ".local" / "bin" / "npm"
        npm.parent.mkdir(parents=True)
        npm.write_text("mine")
        journal = self.journal()
        self.node().install(journal)
        self.assertEqual(npm.read_text(), "mine")
        self.assertNotIn(str(npm), journal.ledger.created_paths)


class DryRunFallbackTest(HermeticTest):
    def test_a_dry_run_does_not_download_claude_when_the_official_way_is_closed(self):
        runner = Programs({"curl"})
        runner.dry_run = True
        environment = Environment(OsLayout(self.test_home, "linux"))
        environment.refresh(runner)
        toolchain = Toolchain(environment, runner, Questions())
        toolchain.claude_npm.install = lambda: self.fail("a dry run installs nothing")
        with mock.patch.object(toolchain, "refresh_path"):
            toolchain.ensure("claude")
        self.assertIn("npm registry", runner.planned[-1])


@unittest.skipIf(os.name == "nt", "the paths and PATH of macOS")
class MacGitTest(HermeticTest):
    def tools(self, git: str, selected: int, system: str = "darwin") -> dict[str, str]:
        runner = Programs(set())
        runner.which = lambda name: git if name == "git" else None
        self.probed = []

        def probe(argv, timeout=30, **_options):
            self.probed.append(argv)
            return subprocess.CompletedProcess(argv, selected if argv[0] == "xcode-select" else 0, "", "")

        runner.probe = probe
        environment = Environment(OsLayout(self.test_home, system))
        environment.refresh(runner)
        return environment.tools

    def test_the_stub_of_a_mac_without_the_command_line_tools_is_not_git(self):
        self.enterContext(mock.patch.dict(os.environ, {"PATH": "/usr/bin"}))  # /bin has a git where it links to /usr/bin
        self.assertNotIn("git", self.tools("/usr/bin/git", selected=2))
        self.assertFalse([argv for argv in self.probed if argv[0].endswith("git")], "it would open a system window")
        self.assertIn("git", self.tools("/usr/bin/git", selected=0))
        self.assertIn("git", self.tools("/opt/homebrew/bin/git", selected=2))

    def test_a_git_behind_the_stub_on_path_is_taken_for_every_command(self):
        brew = self.test_home / "brew"
        brew.mkdir()
        (brew / "git").write_text("#!/bin/sh\n")
        (brew / "git").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"/usr/bin:{brew}"}):
            self.assertEqual(self.tools("/usr/bin/git", selected=2)["git"], str(brew / "git"))
            self.assertTrue(os.environ["PATH"].startswith(f"{brew}{os.pathsep}"))

    def test_the_stub_is_known_on_macos_only(self):
        self.assertIn("git", self.tools("/usr/bin/git", selected=2, system="linux"))


if __name__ == "__main__":
    unittest.main()
