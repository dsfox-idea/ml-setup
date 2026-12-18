"""The two modes of the setup for Claude Code: classic (rules, hooks, StateM, plugins) and native (Claude Code's
own tooling, native/), switched by `setup.sh mode` and the /mode skill."""

from __future__ import annotations

import dataclasses
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installer import FOREIGN_RULES, REPOSITORY, InstallerBase  # noqa: E402
from test_support import HermeticTest  # noqa: E402

from ml_setup import cli  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402

NATIVE_DENY = json.loads((REPOSITORY / "native" / "settings.json").read_text(encoding="utf-8"))["permissions"]["deny"]


class ModeInstallTest(InstallerBase):
    def setUp(self):
        super().setUp()
        self.classic = self.profile(["claude", "codex"], workplace=False)
        self.native = dataclasses.replace(self.classic, mode="native")

    def files(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()
                and ".config/ml-setup/backups" not in str(path) and path.name != "ledger.json"}

    def setup_hooks(self) -> list[str]:
        return [command for command in self.hook_commands(self.settings()) if "/.claude/hooks/" in command]

    def test_native_swaps_rules_hooks_permissions_and_plugins_and_classic_brings_them_back(self):
        self.install(self.classic)
        rules, settings, agents = self.read(".claude/CLAUDE.md"), self.settings(), self.read(".codex/AGENTS.md")
        self.assertTrue(self.setup_hooks())

        self.install(self.native)
        native = self.read(".claude/CLAUDE.md")
        self.assertIn("встроенные средства Claude Code", native)
        self.assertNotIn("phase_context.py", native)
        self.assertIn("Ann", native, "the git identity of the person comes with the native rules")
        self.assertIn("в женском роде", native)
        self.assertEqual(self.setup_hooks(), [])
        self.assertIn("their-stop-hook", self.hook_commands(self.settings()))
        for rule in NATIVE_DENY:
            self.assertIn(rule, self.settings()["permissions"]["deny"])
        self.assertTrue(self.runner.ran("plugin", "uninstall", "task-pane@ml-setup"))
        self.assertTrue(self.runner.ran("plugin", "uninstall", "bg-watch@ml-setup"))
        self.assertEqual(self.read(".codex/AGENTS.md"), agents, "Codex stays classic")

        self.install(self.classic)
        self.assertEqual(self.read(".claude/CLAUDE.md"), rules)
        self.assertEqual(self.settings(), settings)

    def test_the_same_mode_again_changes_nothing(self):
        self.install(self.native)
        before = self.files()
        self.install(self.native)
        self.assertEqual(self.files(), before)

    def test_a_hook_of_the_person_the_setup_replaced_comes_back_in_native(self):
        theirs = {"type": "command", "command": f"/usr/bin/python3 {self.home}/.claude/hooks/statem_stop.py"}
        settings = json.loads(self.read(".claude/settings.json"))
        settings["hooks"]["Stop"].append({"hooks": [theirs]})
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.classic)
        self.assertNotIn(theirs["command"], self.hook_commands(self.settings()))
        self.install(self.native)
        self.assertIn(theirs["command"], self.hook_commands(self.settings()))

    def test_uninstall_after_native_leaves_nothing_of_it(self):
        self.install(self.native)
        self.uninstall()
        self.assertEqual(self.read(".claude/CLAUDE.md"), FOREIGN_RULES)
        self.assertNotIn("permissions", self.settings())

    def test_an_english_setup_gets_the_english_native_rules(self):
        self.install(dataclasses.replace(self.native, language="en"))
        native = self.read(".claude/CLAUDE.md")
        self.assertIn("Claude Code's own tooling", native)
        self.assertNotIn("встроенные", native)
        self.assertIn("All Git operations use the name Ann", native)

    def test_the_mode_skill_is_installed_for_claude_with_this_setup_command(self):
        self.install(self.classic)
        skill = self.read(".claude/skills/mode/SKILL.md")
        self.assertIn(str(REPOSITORY / "setup.sh"), skill)
        self.assertNotIn("{{", skill)
        self.assertFalse((self.home / ".codex/skills/mode").exists())


class ModeProfileTest(HermeticTest):
    def test_a_profile_saved_before_modes_is_classic(self):
        with mock.patch("pathlib.Path.is_file", return_value=True), \
                mock.patch("pathlib.Path.read_text", return_value=json.dumps({"agents": ["claude"], "name": "Ann",
                                                                              "personal_email": "a@example.org"})):
            self.assertEqual(Profile.load(Path("/nowhere")).mode, "classic")

    def test_an_unknown_mode_is_refused(self):
        profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org", mode="fast")
        with self.assertRaises(ValueError):
            profile.validate()


class ModeRulesTest(HermeticTest):
    NUMBER = re.compile(r"^(\d+)\. ", re.M)

    def test_the_english_native_rules_carry_the_same_rules(self):
        russian = (REPOSITORY / "native" / "CLAUDE.md").read_text(encoding="utf-8")
        english = (REPOSITORY / "native" / "CLAUDE.en.md").read_text(encoding="utf-8")
        self.assertEqual(self.NUMBER.findall(english), self.NUMBER.findall(russian))


class ModeCommandTest(InstallerBase):
    def command(self, *arguments: str) -> cli.SetupCommand:
        options = cli.parse(["mode", *arguments])
        with mock.patch.object(cli.OsLayout, "current", return_value=self.layout):
            return cli.SetupCommand(options)

    def test_the_command_takes_only_the_two_modes(self):
        self.assertEqual(cli.parse(["mode", "native"]).target, "native")
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            cli.parse(["mode", "fast"])

    def test_without_a_setup_it_refuses_and_writes_nothing(self):
        command = self.command("native")
        with mock.patch.object(command.prompter, "show") as show:
            self.assertEqual(command.mode(), 1)
        self.assertIn("еще не ставился", show.call_args.args[0])
        self.assertFalse((self.layout.config_dir / Profile.FILE).exists())

    def test_it_keeps_the_mode_and_applies_the_setup_without_questions(self):
        self.profile(["claude"], workplace=False).save(self.layout.config_dir)
        command = self.command("native")
        with mock.patch.object(cli.SetupCommand, "install", autospec=True, return_value=0) as install:
            self.assertEqual(command.mode(), 0)
        self.assertEqual(Profile.load(self.layout.config_dir).mode, "native")
        applied = install.call_args.args[0]
        self.assertTrue(applied.options.yes)
        self.assertIsInstance(applied.prompter, cli.AnswersPrompter)
        self.assertEqual(applied.previous.mode, "native")

    def test_a_dry_run_keeps_the_profile_as_it_is(self):
        self.profile(["claude"], workplace=False).save(self.layout.config_dir)
        command = self.command("native", "--dry-run")
        with mock.patch.object(cli.SetupCommand, "install", autospec=True, return_value=0):
            command.mode()
        self.assertEqual(Profile.load(self.layout.config_dir).mode, "classic")


if __name__ == "__main__":
    unittest.main()
