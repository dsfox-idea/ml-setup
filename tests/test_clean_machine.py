"""A machine that has nothing yet: which agents the wizard offers, and how the missing programs are installed."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from ml_setup.detect import AgentLogin, Environment  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.runner import CommandError, CommandRunner  # noqa: E402
from ml_setup.toolchain import Toolchain, ToolchainError  # noqa: E402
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

    def which(self, name: str) -> str | None:
        return f"/usr/bin/{name}" if name in self.tools else None

    def probe(self, argv, timeout=30):
        if argv[1:] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, "v22.12.0\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def run(self, argv, **_options) -> str:
        command = " ".join(argv)
        self.commands.append(command)
        for word in self.broken:
            if word in command:
                raise CommandError(f"{command}: 403", command, "403")
        for tool, marks in {"codex": ("codex/install.sh", "@openai/codex", "--cask codex"), "claude": ("claude.ai/install.sh",),
                            "git": ("-y git", "install git"), "curl": ("-y curl",), "node": ("-y nodejs",),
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
                commands = self.ensure("codex", system, Programs({"curl", "apt-get"}))
                self.assertEqual(len(commands), 1, commands)
                self.assertIn("https://chatgpt.com/codex/install.sh", commands[0])
                self.assertIn("CODEX_NON_INTERACTIVE=1", commands[0])

    def test_where_that_installer_is_blocked_the_package_manager_brings_codex(self):
        blocked = ("chatgpt.com",)
        self.assertIn("brew install --cask codex", self.ensure("codex", "darwin", Programs({"curl"}, blocked))[-1])
        self.assertIn("@openai/codex", self.ensure("codex", "linux", Programs({"curl", "node"}, blocked))[-1])
        self.assertIn("npm", "\n".join(self.prompter.shown))

    def test_an_installed_codex_stays_as_it_is(self):
        self.assertEqual(self.ensure("codex", "darwin", Programs({"codex"})), [])

    def test_a_linux_without_curl_gets_it_before_the_first_download(self):
        for tool in ("claude", "codex"):
            with self.subTest(tool=tool):
                commands = self.ensure(tool, "linux", Programs({"apt-get"}))
                self.assertIn("curl ca-certificates", commands[1])
                self.assertIn("install.sh", commands[2])
        commands = self.ensure("codex", "linux", Programs({"curl"}))
        self.assertEqual(len(commands), 1, "curl is there: nothing asks for a password")

    def test_without_curl_and_apt_claude_still_comes_from_the_npm_registry(self):
        runner = Programs(set())
        toolchain = Toolchain(Environment(OsLayout(self.test_home, "linux")), runner, Questions())
        with mock.patch.object(toolchain, "refresh_path"), \
                mock.patch.object(toolchain.claude_npm, "install", side_effect=lambda: runner.tools.add("claude")):
            toolchain.ensure("claude")
        with mock.patch.object(toolchain, "refresh_path"), self.assertRaises(ToolchainError):
            toolchain.ensure("git")


class MacGitTest(HermeticTest):
    def tools(self, git: str, selected: int, system: str = "darwin") -> dict[str, str]:
        runner = Programs(set())
        runner.which = lambda name: git if name == "git" else None
        self.probed = []

        def probe(argv, timeout=30):
            self.probed.append(argv)
            return subprocess.CompletedProcess(argv, selected if argv[0] == "xcode-select" else 0, "", "")

        runner.probe = probe
        environment = Environment(OsLayout(self.test_home, system))
        environment.refresh(runner)
        return environment.tools

    def test_the_stub_of_a_mac_without_the_command_line_tools_is_not_git(self):
        self.assertNotIn("git", self.tools("/usr/bin/git", selected=2))
        self.assertFalse([argv for argv in self.probed if argv[0].endswith("git")], "it would open a system window")
        self.assertIn("git", self.tools("/usr/bin/git", selected=0))
        self.assertIn("git", self.tools("/opt/homebrew/bin/git", selected=2))

    def test_a_git_behind_the_stub_on_path_is_taken_for_every_command(self):
        brew = self.test_home / "brew"
        brew.mkdir()
        (brew / "git").write_text("#!/bin/sh\n")
        (brew / "git").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"/usr/bin:/bin:{brew}"}):
            self.assertEqual(self.tools("/usr/bin/git", selected=2)["git"], str(brew / "git"))
            self.assertTrue(os.environ["PATH"].startswith(f"{brew}{os.pathsep}"))

    def test_the_stub_is_known_on_macos_only(self):
        self.assertIn("git", self.tools("/usr/bin/git", selected=2, system="linux"))


if __name__ == "__main__":
    unittest.main()
