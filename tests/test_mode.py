"""Classic and native modes, switched independently for Claude Code and Codex."""

from __future__ import annotations

import contextlib
import dataclasses
import fnmatch
import io
import json
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installer import FOREIGN_RULES, REPOSITORY, InstallerBase  # noqa: E402
from test_support import HermeticTest  # noqa: E402

import main_push  # noqa: E402

from ml_setup import cli, installer  # noqa: E402
from ml_setup import profile as profile_module  # noqa: E402
from ml_setup.installer import Installer  # noqa: E402
from ml_setup.layers import Layer, LayerError, LayerStack  # noqa: E402
from ml_setup.ledger import Journal, Ledger  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.runner import CommandError  # noqa: E402
from ml_setup.steps import SetupStopped  # noqa: E402

NATIVE_SETTINGS = json.loads((REPOSITORY / "native" / "settings.json").read_text(encoding="utf-8"))
NATIVE_DENY = NATIVE_SETTINGS["permissions"]["deny"]


class ModeInstallTest(InstallerBase):
    def setUp(self):
        super().setUp()
        self.classic = self.profile(["claude", "codex"], workplace=False)
        self.native = dataclasses.replace(self.classic, mode="native")

    def files(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()
                and ".config/ml-setup/backups" not in str(path) and path.name != "ledger.json"}

    def setup_hooks(self) -> list[str]:
        """The setup's hooks that depend on the mode: typed_command.py stands in every one."""
        found = [command for command in self.hook_commands(self.settings()) if "/.claude/hooks/" in command]
        self.assertEqual(sum("typed_command.py" in command for command in found), 1, found)
        return [command for command in found if "typed_command.py" not in command]

    def test_an_install_without_a_mode_is_native(self):
        profile = dataclasses.replace(self.classic, mode=Profile().mode, codex_mode=Profile().codex_mode)
        self.install(profile)
        self.assertIn("(plan mode)", self.read(".claude/CLAUDE.md"))
        self.assertEqual(self.setup_hooks(), [])
        self.assertIn("NAT-", self.read(".codex/AGENTS.md"))

    def test_native_swaps_rules_hooks_permissions_and_plugins_and_classic_brings_them_back(self):
        self.install(self.classic)
        rules, settings, agents = self.read(".claude/CLAUDE.md"), self.settings(), self.read(".codex/AGENTS.md")
        self.assertTrue(self.setup_hooks())

        self.install(self.native)
        native = self.read(".claude/CLAUDE.md")
        self.assertIn("(plan mode)", native)
        self.assertNotIn("phase_context.py", native)
        self.assertIn("Ann", native, "the git identity of the person comes with the native rules")
        self.assertIn("в женском роде", native)
        self.assertEqual(self.setup_hooks(), [])
        self.assertIn("their-stop-hook", self.hook_commands(self.settings()))
        for rule in NATIVE_DENY:
            self.assertIn(rule, self.settings()["permissions"]["deny"])
        self.assertEqual(self.settings()["enabledPlugins"]["task-pane@ml-setup"], True)
        self.assertEqual(self.settings()["enabledPlugins"]["bg-watch@ml-setup"], False)
        self.assertFalse(self.runner.ran("plugin", "uninstall"), "turned off, not removed")
        self.assertEqual(self.read(".codex/AGENTS.md"), agents, "Codex stays classic")

        self.install(self.classic)
        self.assertEqual(self.read(".claude/CLAUDE.md"), rules)
        self.assertEqual(self.settings(), settings)

    def test_the_same_mode_again_changes_nothing(self):
        self.install(self.native)
        before = self.files()
        self.install(self.native)
        self.assertEqual(self.files(), before)

    def test_native_tells_auto_mode_what_needs_a_request_and_classic_takes_it_back(self):
        settings = json.loads(self.read(".claude/settings.json"))
        settings["autoMode"] = {"environment": ["$defaults", "Source control: my org"]}
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.classic)
        before = self.settings()["autoMode"]
        self.install(self.native)
        auto_mode = self.settings()["autoMode"]
        self.assertNotIn("hard_deny", auto_mode, "no request of the person clears a hard_deny")
        self.assertEqual(auto_mode["soft_deny"], NATIVE_SETTINGS["autoMode"]["soft_deny"])
        self.assertEqual(auto_mode["soft_deny"][0], "$defaults", "Claude Code's built-in rules stay")
        self.assertTrue(any("main" in line and "master" in line for line in auto_mode["soft_deny"]))
        self.assertTrue(any(line.startswith("Merging a pull request") for line in auto_mode["soft_deny"]))
        self.assertTrue(any(line.startswith("Discarding uncommitted changes") for line in auto_mode["soft_deny"]))
        self.assertEqual(auto_mode["environment"], ["$defaults", "Source control: my org"])
        self.install(self.classic)
        self.assertEqual(self.settings()["autoMode"], before)

    def write_direct_push_repos(self, repos: list) -> None:
        path = self.home / ".config/ml-setup/hooks.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["direct_push_repos"] = repos
        path.write_text(json.dumps(data), encoding="utf-8")

    def push_rules(self) -> list[str]:
        return [line for line in self.settings()["autoMode"]["soft_deny"] if line.startswith(NATIVE_SETTINGS["directPush"]["rule"])]

    def test_the_repositories_of_the_person_that_push_to_main_get_an_exception_in_native_only(self):
        keep = {"conflict:hooks.json": "keep"}
        self.install(self.native)
        self.assertEqual(self.push_rules(), [NATIVE_SETTINGS["directPush"]["rule"]], "no list, no exception")
        self.write_direct_push_repos(["Acme/Legacy ", "o/r", 7, ""])
        self.install(self.native, keep)
        [rule] = self.push_rules()
        self.assertIn("Exception: the repositories acme/legacy, o/r ", rule)
        for line in NATIVE_SETTINGS["permissions"]["ask"]:
            self.assertIn(line, self.settings()["permissions"]["ask"], "the ask patterns stay")
        self.write_direct_push_repos(["o/r"])
        self.install(self.native, keep)
        [rule] = self.push_rules()
        self.assertIn("the repositories o/r ", rule)
        self.assertNotIn("acme/legacy", json.dumps(self.settings()), "the old exception goes")
        self.install(self.classic, keep)
        self.assertNotIn("soft_deny", self.settings().get("autoMode", {}))

    def test_the_exception_extends_the_rule_of_the_native_settings(self):
        self.assertIn(NATIVE_SETTINGS["directPush"]["rule"], NATIVE_SETTINGS["autoMode"]["soft_deny"])
        self.assertIn("{repos}", NATIVE_SETTINGS["directPush"]["exception"])

    def test_an_empty_list_of_the_person_means_the_defaults(self):
        settings = json.loads(self.read(".claude/settings.json"))
        settings["autoMode"] = {"soft_deny": []}
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.native)
        self.assertEqual(self.settings()["autoMode"]["soft_deny"][0], "$defaults")

    def test_a_line_the_person_adds_in_native_keeps_the_defaults_after_classic(self):
        self.install(self.native)
        settings = self.settings()
        settings["autoMode"]["soft_deny"].append("Deploys need a request")
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.classic)
        self.assertEqual(self.settings()["autoMode"]["soft_deny"], ["$defaults", "Deploys need a request"])
        self.assertNotIn("hard_deny", self.settings()["autoMode"])

    def test_a_soft_deny_of_the_person_without_defaults_keeps_its_meaning(self):
        settings = json.loads(self.read(".claude/settings.json"))
        settings["autoMode"] = {"soft_deny": ["Deploys need a request"]}
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.native)
        soft_deny = self.settings()["autoMode"]["soft_deny"]
        self.assertNotIn("$defaults", soft_deny)
        self.assertEqual(soft_deny[0], "Deploys need a request")
        self.assertEqual(len(soft_deny), 4)
        self.install(self.native)
        self.assertEqual(self.settings()["autoMode"]["soft_deny"], soft_deny)

    def test_a_hook_of_the_person_the_setup_replaced_stays_out_in_native(self):
        """It runs the setup's own script: in native it would bring back a classic gate."""
        theirs = {"type": "command", "command": f"/usr/bin/python3 {self.home}/.claude/hooks/statem_stop.py"}
        settings = json.loads(self.read(".claude/settings.json"))
        settings["hooks"]["Stop"].append({"hooks": [theirs]})
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.classic)
        self.assertNotIn(theirs["command"], self.hook_commands(self.settings()))
        self.install(self.native)
        self.assertNotIn(theirs["command"], self.hook_commands(self.settings()))
        self.uninstall()
        self.assertIn(theirs["command"], self.hook_commands(self.settings()))

    def add_hooks(self, file: str, *commands: str) -> None:
        """The person's hooks on Stop, one group each."""
        settings = json.loads(self.read(file))
        settings.setdefault("hooks", {}).setdefault("Stop", []).extend(
            {"hooks": [{"type": "command", "command": command}]} for command in commands)
        (self.home / file).write_text(json.dumps(settings), encoding="utf-8")

    def test_a_replaced_hook_is_known_by_every_way_to_write_the_home_folder(self):
        ways = ("~/{}", "$HOME/{}", "${{HOME}}/{}", '"$HOME"/{}', '"$HOME/{}"', '"${{HOME}}/{}"')
        for file, script, modes in ((".claude/settings.json", ".claude/hooks/statem_stop.py", (self.classic, self.native)),
                                    (".codex/hooks.json", ".codex/hooks/task_gate.py", (self.classic,))):
            theirs = [f"/usr/bin/python3 {way.format(script)}" for way in ways]
            self.install(self.classic)
            self.add_hooks(file, *theirs)
            for profile in modes:
                self.install(profile)
                left = self.hook_commands(json.loads(self.read(file)))
                with self.subTest(file=file, mode=profile.mode):
                    self.assertEqual([command for command in theirs if command in left], [])
            self.uninstall()
            left = self.hook_commands(json.loads(self.read(file)))
            with self.subTest(file=file, mode="uninstalled"):
                self.assertEqual([command for command in theirs if command not in left], [])

    def test_a_replaced_hook_is_known_by_every_way_to_start_the_script(self):
        script = "~/.claude/hooks/statem_stop.py"
        theirs = [script, f"python3 -u {script}", f"python3 -W ignore {script}", f"DEBUG=1 pypy3 {script}",
                  f"/usr/bin/env -u VAR ~/.pyenv/shims/python3.12 {script}", f"uv run --python 3.12 --env-file .env {script}",
                  f"timeout 10 python3 {script}", f'bash -c "python3 {script}"', f"/opt/My\\ Python/bin/python3 {script}",
                  f"python3 \\\n  {script}", f'& "C:\\Program Files\\python.exe" "{self.home}/.claude/hooks/statem_stop.py"']
        self.add_hooks(".claude/settings.json", *theirs)
        for profile in (self.classic, self.native):
            self.install(profile)
            left = self.hook_commands(self.settings())
            with self.subTest(mode=profile.mode):
                self.assertEqual([command for command in theirs if command in left], [])

    def test_a_command_of_the_person_that_only_names_the_script_stays(self):
        script = "~/.claude/hooks/statem_stop.py"
        theirs = [f"guard.sh && python3 {script}", f"guard.sh; python3 {script}", f"guard.sh | python3 {script}",
                  f"guard.sh\npython3 {script}", f"guard.py --protect {script}", f"python3 guard.py --protect {script}",
                  f"python3 ~/mine/guard.py {script}", f"python3 -m guard {script}", f"bash -x guard.sh {script}",
                  f"bash -lc 'guard.sh && python3 {script}'", f"SCRIPT={self.home}/.claude/hooks/statem_stop.py python3 guard.py"]
        self.add_hooks(".claude/settings.json", *theirs)
        for profile in (self.classic, self.native):
            self.install(profile)
            left = self.hook_commands(self.settings())
            with self.subTest(mode=profile.mode):
                self.assertEqual([command for command in theirs if command not in left], [])

    def test_a_script_of_the_same_name_in_another_folder_stays(self):
        theirs = ["python3 ~/mine/.claude/hooks/statem_stop.py", "python3 $HOME/mine/hooks/statem_stop.py",
                  "python3 /srv~/.claude/hooks/statem_stop.py", "python3 $HOMEWORK/.claude/hooks/statem_stop.py",
                  "python3 /mnt/$HOME/.claude/hooks/statem_stop.py", 'python3 /mnt"$HOME"/.claude/hooks/statem_stop.py',
                  "python3 '~/.claude/hooks/statem_stop.py'", "python3 '$HOME/.claude/hooks/statem_stop.py'"]
        self.add_hooks(".claude/settings.json", *theirs)
        for profile in (self.classic, self.native):
            self.install(profile)
            left = self.hook_commands(self.settings())
            with self.subTest(mode=profile.mode):
                self.assertEqual([command for command in theirs if command not in left], [])

    def test_a_ban_that_became_a_question_leaves_an_installed_native_and_the_persons_own_stays(self):
        with tempfile.TemporaryDirectory() as folder:
            before = json.loads(json.dumps(NATIVE_SETTINGS))
            before["permissions"]["deny"] += [rule for rule in before["permissions"]["ask"] if "gh pr" not in rule]
            before["autoMode"]["hard_deny"] = ["$defaults", "Pushing to main is never done by the agent"]
            before["permissions"]["ask"] = [rule for rule in before["permissions"]["ask"] if "gh pr" in rule]
            (Path(folder) / "settings.json").write_text(json.dumps(before), encoding="utf-8")
            with mock.patch("ml_setup.installer.NATIVE", Path(folder)):
                self.install(dataclasses.replace(self.native, agents=["claude"]))
        rule, own = "Bash(git reset *--hard*)", "Bash(git push * release)"
        settings = self.settings()
        self.assertIn(rule, settings["permissions"]["deny"])
        settings["permissions"]["deny"].append(own)
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(dataclasses.replace(self.native, agents=["claude"]))
        permissions = self.settings()["permissions"]
        for rule in (rule, "Bash(git push * main)", "PowerShell(git push * main)", "Bash(git clean *f*)"):
            self.assertNotIn(rule, permissions["deny"], "a deny would win over the question")
            self.assertIn(rule, permissions["ask"])
        self.assertNotIn("hard_deny", self.settings()["autoMode"], "no request clears a hard_deny")
        self.assertIn(own, permissions["deny"])

    def test_fast_is_native_with_the_push_hook_in_place_of_the_push_ban(self):
        self.install(self.native)
        native, rules = self.settings(), self.read(".claude/CLAUDE.md")
        self.install(dataclasses.replace(self.classic, mode="fast"))
        fast = self.settings()
        [hook] = self.setup_hooks()
        self.assertIn("main_push.py", hook)
        lost = set(native["permissions"]["ask"]) - set(fast["permissions"]["ask"])
        self.assertEqual(lost, {line for line in NATIVE_SETTINGS["permissions"]["ask"] if "main" in line or "master" in line})
        self.assertTrue(lost)
        self.assertEqual(set(fast["permissions"]["ask"]) - set(native["permissions"]["ask"]), set())
        self.assertEqual(sorted(fast["permissions"]["deny"]), sorted(native["permissions"]["deny"]))
        for command in ("git push --force", "git push origin +main", "git reset --hard"):  # the hook refuses the pushes itself
            self.assertTrue(any(fnmatch.fnmatchcase(f"Bash({command})", line) for line in fast["permissions"]["ask"]), command)
        self.assertNotIn(NATIVE_SETTINGS["directPush"]["rule"], str(fast["autoMode"]))
        self.assertIn(NATIVE_SETTINGS["directPush"]["fast"], fast["autoMode"]["hard_deny"], "other ways to main stay closed")
        self.assertEqual(fast["autoMode"]["soft_deny"],
                         [line for line in native["autoMode"]["soft_deny"] if line != NATIVE_SETTINGS["directPush"]["rule"]])
        self.assertEqual(fast["enabledPlugins"], native["enabledPlugins"])
        self.assertIn("FAST-1. ", self.read(".claude/CLAUDE.md"))
        self.assertIn("their-stop-hook", self.hook_commands(fast))
        self.install(self.native)
        again = self.settings()
        for settings in (native, again):
            settings["permissions"]["ask"].sort()  # what comes back stands after the lines that stayed
            settings["autoMode"]["soft_deny"].sort()
        self.assertEqual((again, self.read(".claude/CLAUDE.md")), (native, rules))

    def test_fast_leaves_nothing_after_classic_and_after_uninstall(self):
        before = self.files()
        self.install(self.classic)
        classic = self.settings()
        self.install(dataclasses.replace(self.classic, mode="fast", codex_mode="fast"))
        self.assertIn("main_push.py", self.read(".codex/hooks.json"))
        self.install(self.classic)
        self.assertEqual(self.settings(), classic)
        self.assertNotIn("main_push.py", self.read(".codex/hooks.json"))
        self.install(dataclasses.replace(self.classic, mode="fast", codex_mode="fast"))
        self.uninstall()
        after = self.files()
        for path in (".claude/CLAUDE.md", ".claude/settings.json", ".codex/AGENTS.md", ".codex/hooks.json"):
            left = [files.get(self.home / path) for files in (before, after)]
            # The hooks.json of Codex stays as an empty table, as after classic.
            self.assertEqual(*[json.loads(data or b"{}") if path.endswith(".json") else data for data in left], path)
        self.assertFalse((self.home / ".codex/rules/ml-setup.rules").exists())

    def test_a_layer_hook_may_name_its_modes(self):
        folder = self.home / "team"
        (folder / "hooks").mkdir(parents=True)
        (folder / "hooks/own.py").write_text("", encoding="utf-8")
        manifest = {"name": "team", "hooks": [{"agent": "claude", "event": "Stop", "script": "own.py", "modes": ["native"]}]}
        (folder / "layer.json").write_text(json.dumps(manifest), encoding="utf-8")
        installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        stack = LayerStack([Layer.load(folder)], "ru")
        for mode, registered in (("classic", 0), ("native", 1), ("fast", 0)):
            self.assertEqual(len(installer._hook_entries(dataclasses.replace(self.classic, mode=mode), stack, "claude")), registered, mode)
        manifest["hooks"][0]["modes"] = ["faster"]
        (folder / "layer.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(LayerError):
            Layer.load(folder)

    def test_native_keeps_the_hooks_of_the_layers_and_drops_the_core_ones(self):
        """A layer's guard (a search guard, a publish gate) has no Claude Code feature in its place."""
        workplace = self.profile(["claude"], workplace=True)
        self.install(dataclasses.replace(workplace, mode="native"))
        hooks = self.setup_hooks()
        self.assertTrue(any(command.endswith('workplace_gate.py"') for command in hooks), hooks)
        self.assertEqual([command for command in hooks if "workplace_gate.py" not in command], [])
        self.install(workplace)
        self.assertGreater(len(self.setup_hooks()), 1, "classic brings the core hooks back beside it")

    def test_a_hook_a_layer_supersedes_stays_out_in_native(self):
        """An old copy of a superseded script breaks against today's modules (it blocked every PR)."""
        old = {"type": "command", "command": f"/usr/bin/python3 -I -S {self.home}/.claude/hooks/old_workplace_guard.py"}
        settings = json.loads(self.read(".claude/settings.json"))
        settings["hooks"]["PreToolUse"] = [{"matcher": "", "hooks": [old]}]
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        workplace = self.profile(["claude"], workplace=True)
        self.install(workplace)
        self.assertNotIn(old["command"], self.hook_commands(self.settings()))
        self.install(dataclasses.replace(workplace, mode="native"))
        self.assertNotIn(old["command"], self.hook_commands(self.settings()))
        self.uninstall()
        self.assertIn(old["command"], self.hook_commands(self.settings()))

    def test_a_switch_killed_at_the_settings_write_is_finished_by_the_next_run(self):
        self.install(self.classic)
        real = Journal.write_text

        def killed(journal, path, text):
            if path.name == "settings.json":
                raise KeyboardInterrupt
            real(journal, path, text)

        with mock.patch.object(Journal, "write_text", killed), self.assertRaises((SetupStopped, KeyboardInterrupt)):
            self.install(self.native)
        self.ledger = Ledger.load(self.layout.config_dir)
        self.install(self.native)
        self.assertEqual(self.setup_hooks(), [])
        self.install(self.classic)
        self.ledger = Ledger.load(self.layout.config_dir)
        with mock.patch.object(Journal, "write_text", killed), self.assertRaises((SetupStopped, KeyboardInterrupt)):
            self.install(self.native)
        self.ledger = Ledger.load(self.layout.config_dir)
        self.install(self.classic)
        self.assertFalse(set(NATIVE_DENY) & set(self.settings()["permissions"]["deny"]), "the native denies are still on record")

    def test_native_turns_the_plugins_off_also_when_the_plugin_step_is_skipped(self):
        self.install(self.classic)
        self.install(dataclasses.replace(self.native, skipped_steps=["plugins"]))
        self.assertEqual(self.settings()["enabledPlugins"]["bg-watch@ml-setup"], False)

    def set_plugin(self, plugin: str, enabled: bool) -> None:
        settings = self.settings()
        settings.setdefault("enabledPlugins", {})[plugin] = enabled
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")

    def test_a_native_install_brings_the_step_pane_only(self):
        self.install(self.native)
        enabled = self.settings().get("enabledPlugins", {})
        self.assertIs(enabled.get("task-pane@ml-setup"), True, enabled)
        self.assertNotIn("bg-watch@ml-setup", enabled)

    def test_native_turns_the_step_pane_an_earlier_setup_turned_off_on_again(self):
        self.install(self.native)
        # What native left before it used the pane: off, with the person's value on record.
        self.set_plugin("task-pane@ml-setup", False)
        if "task-pane@ml-setup" not in self.ledger.plugins:
            self.ledger.plugins.append("task-pane@ml-setup")
        self.ledger.settings["claude"]["set"]["enabledPlugins.task-pane@ml-setup"] = {
            "previous": True, "had": True, "value": False}
        self.install(self.native)
        self.assertIs(self.settings()["enabledPlugins"]["task-pane@ml-setup"], True)

    def test_a_step_pane_the_person_turned_off_stays_off_in_native(self):
        self.install(self.native)
        self.set_plugin("task-pane@ml-setup", False)
        self.install(self.native)
        self.assertIs(self.settings()["enabledPlugins"]["task-pane@ml-setup"], False)

    def test_plan_pane_from_elsewhere_is_off_in_both_modes_until_uninstall(self):
        # It denies ExitPlanMode and shows the plan in a pane of its own, so the approval form never opens.
        pane = "plan-pane@claude-plan-pane"
        self.set_plugin(pane, True)
        [warning] = [warning for warning in self.install(self.native).warnings if pane in warning]
        self.assertIn("/reload-plugins", warning, "windows already open keep the plugin")
        self.assertIs(self.settings()["enabledPlugins"][pane], False)
        self.assertFalse([warning for warning in self.install(self.classic).warnings if pane in warning], "said once")
        self.assertIs(self.settings()["enabledPlugins"][pane], False)
        self.uninstall()
        self.assertIs(self.settings()["enabledPlugins"][pane], True)

    def test_the_built_in_plan_sidebar_is_off_in_every_mode_until_uninstall(self):
        for profile in (self.native, self.classic, dataclasses.replace(self.native, mode="fast")):
            with self.subTest(mode=profile.mode):
                self.install(profile)
                self.assertIs(self.settings()["enabledPlugins"]["cc-plugin-plan@builtin"], False)
        self.uninstall()
        self.assertNotIn("cc-plugin-plan@builtin", self.settings().get("enabledPlugins", {}))

    def test_a_plan_pane_the_person_turned_on_between_installs_comes_back_on(self):
        pane = "plan-pane@claude-plan-pane"
        self.set_plugin(pane, False)
        self.install(self.native)
        self.set_plugin(pane, True)
        self.install(self.native)
        self.assertIs(self.settings()["enabledPlugins"][pane], False)
        self.uninstall()
        self.assertIs(self.settings()["enabledPlugins"][pane], True)

    def test_a_plan_pane_a_layer_turns_on_is_off_from_the_first_install(self):
        pane, layer = "plan-pane@claude-plan-pane", self.home / "work-layer"
        layer.mkdir()
        (layer / "layer.json").write_text(json.dumps({"name": "work", "settings": {"claude": {"enabledPlugins": {pane: True}}}}))
        profile = dataclasses.replace(self.native, layers=[str(layer)])
        for run in ("first", "second"):
            with self.subTest(run=run):
                self.install(profile)
                self.assertIs(self.settings()["enabledPlugins"][pane], False)
        self.uninstall()
        self.assertNotIn(pane, self.settings().get("enabledPlugins", {}))

    def left_by_a_failed_removal(self, remove) -> None:
        """A native install whose `remove` could not uninstall bg-watch: off, on record, its marketplace kept."""
        self.install(self.classic)
        self.install(self.native)
        self.runner.fail_on = ("plugin", "uninstall", "bg-watch@ml-setup")
        self.assertTrue([warning for warning in remove().warnings if "bg-watch" in warning])
        self.assertIs(self.settings()["enabledPlugins"].get("bg-watch@ml-setup"), False)
        self.assertEqual((self.ledger.plugins, self.ledger.marketplaces), (["bg-watch@ml-setup"], ["ml-setup"]))
        self.assertIn("ml-setup", self.runner.marketplaces)

    def test_a_plugin_uninstall_could_not_remove_stays_off_and_goes_with_the_next_one(self):
        self.left_by_a_failed_removal(self.uninstall)
        self.uninstall()
        self.assertNotIn("bg-watch@ml-setup", self.settings().get("enabledPlugins", {}))
        self.assertEqual((self.ledger.plugins, self.ledger.marketplaces), ([], []))
        self.assertNotIn("ml-setup", self.runner.marketplaces)
        self.assertEqual(self.ledger.settings.get("claude", {}), {})

    def test_classic_turns_a_plugin_uninstall_could_not_remove_on_again(self):
        self.left_by_a_failed_removal(self.uninstall)
        self.install(self.classic)
        self.assertIs(self.settings()["enabledPlugins"]["bg-watch@ml-setup"], True)

    def test_a_plugin_that_stays_when_claude_is_deselected_stays_off(self):
        codex = dataclasses.replace(self.native, agents=["codex"])
        self.left_by_a_failed_removal(lambda: self.install(codex))
        self.install(codex)
        self.assertNotIn("bg-watch@ml-setup", self.settings().get("enabledPlugins", {}))
        self.assertEqual((self.ledger.plugins, self.ledger.marketplaces), ([], []))
        # Nothing left on record: the next run without Claude does not read its settings, broken or not.
        (self.home / ".claude/settings.json").write_text("{broken", encoding="utf-8")
        self.install(codex)

    def test_a_plugin_the_person_removed_does_not_keep_the_setup_on_record(self):
        codex = dataclasses.replace(self.native, agents=["codex"])
        for remove in (self.uninstall, lambda: self.install(codex)):
            with self.subTest(remove=remove):
                self.install(self.classic)
                self.runner.run(["claude", "plugin", "uninstall", "bg-watch@ml-setup"])
                self.install(self.native)  # writes the key of every plugin on record
                self.runner.fail_on = ("plugin", "uninstall", "bg-watch@ml-setup")  # Claude Code does not know it
                self.assertFalse([warning for warning in remove().warnings if "bg-watch" in warning])
                self.runner.fail_on = None
                self.assertNotIn("bg-watch@ml-setup", self.settings().get("enabledPlugins", {}))
                self.assertEqual((self.ledger.plugins, self.ledger.marketplaces), ([], []))

    def test_uninstall_puts_back_a_plugin_the_person_had_before_the_setup(self):
        self.set_plugin("bg-watch@ml-setup", True)
        self.install(self.classic)
        self.install(self.native)
        self.assertIs(self.settings()["enabledPlugins"]["bg-watch@ml-setup"], False)
        self.uninstall()
        self.assertIs(self.settings()["enabledPlugins"]["bg-watch@ml-setup"], True)
        self.assertEqual(self.ledger.plugins, [])

    def test_classic_puts_back_a_plugin_the_person_turned_off(self):
        self.install(self.classic)
        settings = self.settings()
        settings["enabledPlugins"]["bg-watch@ml-setup"] = False
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.native)
        self.install(self.classic)
        self.assertEqual(self.settings()["enabledPlugins"]["bg-watch@ml-setup"], False)
        self.assertEqual(self.settings()["enabledPlugins"]["task-pane@ml-setup"], True)

    def test_secret_files_are_closed_to_reads_in_both_modes(self):
        settings = json.loads(self.read(".claude/settings.json"))
        settings["permissions"] = {"deny": ["Read(./private/**)"]}
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        for profile in (self.classic, self.native):
            self.install(profile)
            deny = self.settings()["permissions"]["deny"]
            for rule in ("Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.netrc)", "Read(~/.config/gh/hosts.yml)",
                         "Read(.env)", "Read(.env.local)", "Read(.env.*.local)", "Read(.env.production)"):
                self.assertIn(rule, deny, profile.mode)
            self.assertNotIn("Read(.env.example)", deny)
        self.uninstall()
        self.assertEqual(self.settings()["permissions"]["deny"], ["Read(./private/**)"], "the person's own rule stays")

    def test_uninstall_after_native_leaves_nothing_of_it(self):
        self.install(self.native)
        self.uninstall()
        self.assertEqual(self.read(".claude/CLAUDE.md"), FOREIGN_RULES)
        self.assertNotIn("permissions", self.settings())

    def test_an_english_setup_gets_the_english_native_rules(self):
        self.install(dataclasses.replace(self.native, language="en"))
        native = self.read(".claude/CLAUDE.md")
        self.assertIn("plan mode", native)
        self.assertNotIn("Работа агента", native)
        self.assertIn("All Git operations use the name Ann", native)

    def test_a_codex_only_install_has_its_own_mode_skill(self):
        self.install(self.profile(["codex"], workplace=False))
        self.assertFalse((self.home / ".claude/skills/mode").exists())

    def test_the_mode_skill_is_installed_for_claude_with_this_setup_command(self):
        self.install(self.classic)
        skill = self.read(".claude/skills/mode/SKILL.md")
        self.assertIn(profile_module.setup_command(), skill)
        self.assertNotIn("{{", skill)
        self.assertIn("--agent codex", self.read(".codex/skills/mode/SKILL.md"))


class SetupCommandTest(HermeticTest):
    def test_each_system_calls_its_own_script(self):
        with mock.patch.object(profile_module.sys, "platform", "win32"):
            self.assertIn("powershell", profile_module.setup_command())
            self.assertIn("/setup.ps1", profile_module.setup_command())
        with mock.patch.object(profile_module.sys, "platform", "darwin"):
            self.assertTrue(profile_module.setup_command().endswith("/setup.sh"))


class NativePermissionsTest(HermeticTest):
    @staticmethod
    def matched(command: str, kind: str) -> bool:
        return any(fnmatch.fnmatchcase(command, rule[len("Bash("):-1]) for rule in NATIVE_SETTINGS["permissions"][kind]
                   if rule.startswith("Bash("))

    def denied(self, command: str) -> bool:
        return self.matched(command, "deny")

    def test_powershell_has_every_rule_of_bash(self):
        """A Bash deny without a PowerShell rule makes Claude Code on Windows turn its PowerShell tool off."""
        core = json.loads((REPOSITORY / "layers/core/layer.json").read_text(encoding="utf-8"))["settings"]["claude"]["permissions"]
        for permissions in (NATIVE_SETTINGS["permissions"], core):
            for kind, rules in permissions.items():
                inner = {tool: [rule.partition("(")[2] for rule in rules if rule.startswith(f"{tool}(")] for tool in ("Bash", "PowerShell")}
                self.assertEqual(inner["Bash"], inner["PowerShell"], kind)

    def test_pushes_to_main_ask_the_person_forced_ones_too(self):
        """A deny left a new repository without main until the person typed the push."""
        for command in ("git push origin main", "git push -u origin main", "git push origin main --tags",
                        "git push origin HEAD:main", "git push --force origin main", "git push origin main --force",
                        "git push origin HEAD:main --force", "git push -f origin HEAD:main", "git push origin +main",
                        "git push origin +main --no-verify", "git push origin +HEAD:main", "git push --force origin master",
                        "git push origin +HEAD:refs/heads/main", "git push origin HEAD:refs/heads/main -f",
                        'git push origin "+main"', "git push origin '+HEAD:main' --no-verify",
                        'git push origin "+HEAD:refs/heads/master"', 'git push --force origin "main"', "git push -f origin 'main'",
                        'git push --force origin "HEAD:main"', 'git push --force origin "refs/heads/main"',
                        "git push -f origin HEAD:heads/main", "git push origin +heads/main", 'git push origin +HEAD:"main"'):
            self.assertTrue(self.matched(command, "ask"), command)
            self.assertFalse(self.denied(command), command)
        for command in ("git push -u origin topic", "git push origin feature/main-menu", "git push", "git push origin feature+main",
                        "git push -u origin feature/c++", "git push origin c++:c++", "git push origin fix-f", "git push -u origin half-f x"):
            self.assertFalse(self.denied(command) or self.matched(command, "ask"), command)

    def test_rewriting_history_asks_the_person_every_time(self):
        """A deny left the person to run the command themselves; an ask rule shows its prompt in auto mode too."""
        for command in ("git push origin topic --force-with-lease", "git push -f origin topic", "git push --force",
                        "git push origin topic -f", "git push -fu origin topic", "git push -uf origin topic", "git push origin topic -fu",
                        "git push origin -qf topic", "git push -vf", "git push origin +topic", "git push origin '+a:b'", 'git push origin "+a:b"',
                        "git push --force origin feature/main-menu", "git push origin '+feature/domain'",
                        'git push origin "+x:feature/domain"', "git push origin +feature/main", "git reset --hard", "git -C x reset --hard HEAD~1",
                        "git -c core.hooksPath=/dev/null reset --hard", "git reset -q --hard HEAD~1",
                        "git submodule foreach --recursive git reset --hard", "git submodule foreach 'git reset --hard'"):
            self.assertTrue(self.matched(command, "ask"), command)
            self.assertFalse(self.denied(command), command)
        for command in ('git commit -m "Document git reset --hard"', 'git grep -e "git reset --hard"', "git log --grep=--hard"):
            self.assertFalse(self.matched(command, "ask"), command)

    def test_github_tools_that_cannot_be_undone_are_held_in_every_mode(self):
        """The person's own GitHub MCP server has them all: only the setup's wrapper leaves the write tools out."""
        core = json.loads((REPOSITORY / "layers/core/layer.json").read_text(encoding="utf-8"))["settings"]["claude"]["permissions"]
        held = {kind: {rule.removeprefix("mcp__github__") for rule in core[kind] if rule.startswith("mcp__")} for kind in core}
        self.assertEqual(held, {"allow": set(), "ask": {"merge_pull_request"},
                                "deny": {"delete_repository", "delete_file", "push_files", "create_or_update_file"}})
        wrapper = (REPOSITORY / "mcp/github_mcp.py").read_text(encoding="utf-8")
        excluded = next(line for line in wrapper.splitlines() if line.startswith("EXCLUDED_TOOLS")).split('"')[1]
        self.assertEqual(set(excluded.split(",")), held["ask"] | held["deny"])

    def test_the_codex_policy_asks_for_every_push(self):
        rules = []
        policy = (REPOSITORY / "native/codex.rules").read_text(encoding="utf-8")
        exec(policy, {"prefix_rule": lambda pattern, decision: rules.append((pattern, decision))})  # the file reads as Python

        def decision(command: str) -> str:
            words = command.split()
            found = [decided for pattern, decided in rules if len(words) >= len(pattern) and all(
                word == part or word in part and isinstance(part, list) for word, part in zip(words, pattern))]
            return "forbidden" if "forbidden" in found else found[0] if found else "allow"
        for name in ("main", "master", "heads/main", "refs/heads/main", "HEAD:main", "HEAD:refs/heads/main",
                     "HEAD:refs/heads/master", "main:main"):
            for command in (f"git push origin {name}", f"git push origin +{name}", f"git push --force origin {name}",
                            f"git push origin -f {name}", f"git push --force-with-lease origin {name}", f"git push origin {name} -f",
                            f"git push -f origin +{name}", f"git push --force -u origin {name}", f"git push origin -f --no-verify {name}"):
                self.assertEqual(decision(command), "prompt", command)
        for command in ("git push --force origin topic", "git push origin +topic", "git push -f", "git push", "gh pr merge 1"):
            self.assertEqual(decision(command), "prompt", command)

    def test_dropped_work_asks_and_a_merge_through_the_api_is_denied(self):
        for command in ("git checkout -- a.py",
                        "git -C x checkout -- a.py", "git stash drop", "git -C x stash drop", "git stash clear",
                        "git -C x stash clear", "git clean -fd", "git clean -df", "git clean -xfd", "git clean -d -f",
                        "git -C x clean -fd", "git clean --force", "git clean -qfd", "git clean -q -df", "git -C x clean -x -df",
                        "git clean -e .env -xdf", "gh api repos/o/r/merge-upstream -f branch=main",
                        "gh api -X PUT repos/o/r/pulls/1/merge", "gh api repos/o/r/pulls/1/merge --method PUT",
                        "gh api --method=PUT repos/o/r/pulls/1/merge", "gh api repos/o/r/merges -f base=main -f head=topic",
                        "gh api --hostname github.com graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
                        "gh api -X put repos/o/r/pulls/1/merge", "gh api graphql -F query=@merge.graphql",
                        "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { enablePullRequestAutoMerge(input: {}) { clientMutationId } }'"):
            api = command.startswith("gh api")
            self.assertEqual((self.denied(command), self.matched(command, "ask")), (api, not api), command)
        for command in ("git stash", "git stash pop", "git clean -n", "git checkout main", "git reset HEAD a.py",
                        'git commit -m "Document git reset --hard"', 'git grep -e "git reset --hard"', "git log --grep=--hard",
                        "gh api repos/o/r/pulls/1 --jq .mergeable", "gh api repos/o/r/pulls/1 --jq .merged",
                        "gh api graphql -f query='query { repository { pullRequest { mergeStateStatus } } }'"):
            self.assertFalse(self.denied(command) or self.matched(command, "ask"), command)


class ModeProfileTest(HermeticTest):
    def test_a_new_profile_is_native_for_both_agents(self):
        for profile in (Profile(), Profile.from_answers({"agents": ["claude", "codex"], "name": "Ann",
                                                          "personal_email": "a@example.org"})):
            self.assertEqual((profile.mode, profile.codex_mode), ("native", "native"))

    def test_a_saved_profile_keeps_its_modes(self):
        saved = {"agents": ["claude", "codex"], "name": "Ann", "personal_email": "a@example.org", "mode": "classic",
                 "codex_mode": "native"}
        with mock.patch("pathlib.Path.is_file", return_value=True), \
                mock.patch("pathlib.Path.read_text", return_value=json.dumps(saved)):
            loaded = Profile.load(Path("/nowhere"))
        self.assertEqual((loaded.mode, loaded.codex_mode), ("classic", "native"))

    def test_a_profile_saved_before_modes_is_classic(self):
        with mock.patch("pathlib.Path.is_file", return_value=True), \
                mock.patch("pathlib.Path.read_text", return_value=json.dumps({"agents": ["claude"], "name": "Ann",
                                                                              "personal_email": "a@example.org"})):
            self.assertEqual(Profile.load(Path("/nowhere")).mode, "classic")

    def test_an_unknown_mode_is_refused(self):
        profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org", mode="faster")
        with self.assertRaises(ValueError):
            profile.validate()


class ModeRulesTest(HermeticTest):
    def test_rule_12_reads_key_names_through_the_helper_everywhere(self):
        for path in ("layers/core/rules/core.md", "layers/core/rules/core.en.md", "layers/core/rules/codex.md",
                     "layers/core/rules/codex.en.md"):
            rule = next(line for line in (REPOSITORY / path).read_text(encoding="utf-8").splitlines() if line.startswith("12. "))
            with self.subTest(path=path):
                self.assertIn("env_keys.py", rule)
                self.assertIn("/.codex/hooks/" if "codex" in path else "/.claude/hooks/", rule)

    def test_the_first_review_round_is_codex_when_it_is_signed_in(self):
        commands = []
        for path in ("layers/core/rules/mode-native.md", "layers/core/rules/mode-native.en.md"):
            rule = next(line for line in (REPOSITORY / path).read_text(encoding="utf-8").splitlines() if line.startswith("NAT-4. "))
            with self.subTest(path=path):
                self.assertIn("`codex login status`", rule)
                self.assertIn("`/code-review high`", rule, "the first round without Codex, and the second one")
                self.assertRegex(rule, r"30 (минут|minutes)", "a Codex that hangs must not hold the publication")
                command = re.search(r"`(codex exec review [^`]+)`", rule)
                self.assertIsNotNone(command, "the rule names the command")
                for option in ("-c model_reasoning_effort=medium", "-c sandbox_mode=read-only"):
                    self.assertIn(option, command.group(1))
                commands.append(re.sub(r"<[^>]+>", "<>", command.group(1)))
                # Codex refuses a prompt next to --base: only options with a value may follow.
                arguments = shlex.split(re.sub(r"<[^>]+>", "<>", command.group(1)))[3:]
                self.assertEqual([item for item in arguments[::2] if not item.startswith("-")], [])
                self.assertEqual(len(arguments) % 2, 0, "an argument without its option")
                self.assertTrue(any(item.startswith("developer_instructions=") for item in arguments),
                                "without it Codex opens its review skill and starts a second reviewer")
        self.assertEqual(len(set(commands)), 1, "both languages run the same command")

    def test_a_used_up_limit_changes_the_reviewer_and_tells_the_person(self):
        for path, limit, both in (("layers/core/rules/mode-native.md", "лимит", "у обоих"),
                                  ("layers/core/rules/mode-native.en.md", "limit", "both")):
            rule = next(line for line in (REPOSITORY / path).read_text(encoding="utf-8").splitlines() if line.startswith("NAT-4. "))
            with self.subTest(path=path):
                for part in (limit, both, "PushNotification"):
                    self.assertIn(part, rule)
        for path, limit in (("layers/core/phases/review.md", "лимит"), ("layers/core/phases.en/review.md", "limit"),
                            ("layers/core/rules/codex-classic.md", "лимит"), ("layers/core/rules/codex-classic.en.md", "limit")):
            rule = next(line for line in (REPOSITORY / path).read_text(encoding="utf-8").splitlines() if line.startswith("REV-2. "))
            with self.subTest(path=path):
                self.assertIn(limit, rule)

    def test_rule_41_names_the_exceptions_for_small_work(self):
        marks = {"ru": ("документац", "игнорир", "дорог", "спросив меня", "обратной связи", "нового поведения",
                        "полный план"),
                 "en": ("documentation", "ignores", "costly", "asking me", "feedback", "no new behaviour",
                        "full plan")}
        for mode in ("classic", "native"):
            for language, suffix in (("ru", ".md"), ("en", ".en.md")):
                text = (REPOSITORY / "layers/core/rules" / f"mode-{mode}{suffix}").read_text(encoding="utf-8")
                rule = next(line for line in text.splitlines() if line.startswith("41. "))
                with self.subTest(mode=mode, language=language):
                    for mark in marks[language]:
                        self.assertIn(mark, rule)

    def test_documentation_needs_no_run_and_new_behaviour_updates_the_plan_in_every_mode(self):
        marks = {
            ("ru", "classic"): ("Без ТЗ, запуска StateM и `no-spec` можно: правку документации",
                                "новое поведение сначала допиши в `spec.md` и `plan.md`, затем",
                                "кроме правок, для которых по правилу 41 ТЗ не нужно, веди через StateM"),
            ("en", "classic"): ("Without a spec, a StateM run and `no-spec`: edits of documentation",
                                "write new behaviour into `spec.md` and `plan.md` first, then",
                                "except the edits rule 41 frees from a spec, through StateM"),
            ("ru", "native"): ("новое поведение сначала допиши в план, затем",),
            ("en", "native"): ("write new behaviour into the plan first, then",)}
        linked = {"ru": "`AGENTS.md` и всё, куда ведут их символьные ссылки", "en": "`AGENTS.md` and whatever their symbolic links lead to"}
        published = {"ru": "команда принимает и без запуска StateM; если рядом есть утвержденный запуск, ревьюер получает и описание, и ТЗ",
                     "en": "is accepted without a StateM run too; beside an approved run the reviewer gets both the description and the spec"}
        for language in ("ru", "en"):
            profile = Profile(language=language)
            stack = LayerStack([Layer.load(REPOSITORY / "layers/core")], language)
            texts = {(agent, mode): stack.rules_text(stack.renderer(profile.template_vars(), {}), agent, mode)
                     for agent in ("claude", "codex") for mode in ("classic", "native")}
            for (agent, mode), text in texts.items():
                for mark in (*marks[language, mode], linked[language]):
                    with self.subTest(language=language, agent=agent, mode=mode, mark=mark):
                        self.assertIn(mark, text)
            phases = REPOSITORY / "layers/core" / ("phases" if language == "ru" else "phases.en")
            for text in (texts["codex", "classic"], (phases / "review.md").read_text(encoding="utf-8")):
                self.assertIn(published[language], text)

    def test_all_installed_modes_ask_for_approval_after_the_full_plan(self):
        """Native Claude asks through plan mode's own form, whose options Claude Code names; the others offer two."""
        for language, full, choices, replies in (
                ("ru", "полный план", ("Утвердить", "Отклонить"), ("«утверждаю план»", "«отклоняю план»")),
                ("en", "full plan", ("Approve", "Reject"), ('"approve plan"', '"reject plan"'))):
            profile = Profile(language=language)
            stack = LayerStack([Layer.load(REPOSITORY / "layers/core")], language)
            for agent in ("claude", "codex"):
                for mode in ("classic", "native"):
                    with self.subTest(language=language, agent=agent, mode=mode):
                        text = stack.rules_text(stack.renderer(profile.template_vars(), {}), agent, mode)
                        rule = next(line for line in text.splitlines() if line.startswith("41. "))
                        own_form = (agent, mode) == ("claude", "native")
                        for word in (full, *(("`ExitPlanMode`", *replies) if own_form else choices)):
                            self.assertIn(word, rule)
                        if own_form:
                            self.assertNotIn(choices[0], rule)
                        if agent == "codex":
                            self.assertIn("итоговом сообщении" if language == "ru" else "final chat response", rule)
                            self.assertIn("Утвердить? (y/yes) / Отклонить (n/no)" if language == "ru"
                                          else "Approve? (y/yes) / Reject (n/no)", rule)
                        else:
                            self.assertNotIn("y/yes", rule)

    def test_the_english_mode_rules_carry_the_same_rules(self):
        ids = re.compile(r"^((?:NAT-|FAST-)?\d+)\. ", re.M)
        for mode in ("classic", "native", "fast"):
            russian = (REPOSITORY / "layers/core/rules" / f"mode-{mode}.md").read_text(encoding="utf-8")
            english = (REPOSITORY / "layers/core/rules" / f"mode-{mode}.en.md").read_text(encoding="utf-8")
            with self.subTest(mode=mode):
                self.assertTrue(ids.findall(russian))
                self.assertEqual(ids.findall(english), ids.findall(russian))
                codex = [(REPOSITORY / "layers/core/rules" / f"codex-{mode}{suffix}").read_text(encoding="utf-8") for suffix in (".md", ".en.md")]
                self.assertEqual(*[re.findall(r"^([A-Z]+-\d+)\. ", text, re.M) for text in codex])

    def test_fast_is_native_and_what_differs(self):
        for language, suffix in (("ru", ".md"), ("en", ".en.md")):
            profile = Profile(language=language)
            stack = LayerStack([Layer.load(REPOSITORY / "layers/core")], language)
            for agent, prefix in (("claude", "mode"), ("codex", "codex")):
                with self.subTest(language=language, agent=agent):
                    renderer = stack.renderer(profile.template_vars(), {})
                    fast = stack.rules_text(renderer, agent, "fast")
                    own = renderer.render((REPOSITORY / "layers/core/rules" / f"{prefix}-fast{suffix}").read_text(encoding="utf-8").strip(), "fast")
                    self.assertIn(own, fast)
                    self.assertEqual(fast.replace("\n" + own, ""), stack.rules_text(renderer, agent, "native"))

    def test_a_layer_with_native_rules_only_keeps_them_in_fast(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "rules").mkdir()
            for name, text in (("team.md", "T1.\n{{mode_rules}}"), ("mode-classic.md", "classic"), ("mode-native.md", "native")):
                (folder / "rules" / name).write_text(text, encoding="utf-8")
            (folder / "layer.json").write_text(json.dumps({"name": "team", "rules": "rules/team.md"}), encoding="utf-8")
            stack = LayerStack([Layer.load(folder)], "ru")
            self.assertEqual(stack.rules_text(stack.renderer({}, {}), "claude", "fast"), "T1.\nnative\n")

    def test_the_header_of_a_skill_is_plain_yaml(self):
        """An unquoted value with ": " or " #" in it is no YAML: the agent would not load the skill."""
        for path in (REPOSITORY / "layers").glob("*/skills/*/SKILL.md"):
            for line in path.read_text(encoding="utf-8").split("---")[1].strip().splitlines():
                key, _, value = line.partition(": ")
                with self.subTest(skill=path.parent.name, key=key):
                    self.assertFalse(value[:1] not in ('"', "'", "") and re.search(r": | #", value), value)

    def test_the_fast_rules_name_the_limit_and_the_commands_of_the_hook(self):
        for name in ("mode-fast", "codex-fast"):
            for suffix in (".md", ".en.md"):
                text = (REPOSITORY / "layers/core/rules" / f"{name}{suffix}").read_text(encoding="utf-8")
                with self.subTest(name=name, suffix=suffix):
                    self.assertIn(f" {main_push.MAX_LINES} ", text)
                    self.assertRegex(text, main_push.REASON.pattern.lstrip("^"))
                    for command in ("review`", 'reviewed "'):
                        self.assertIn(f"python3 ~/.claude/hooks/main_push.py {command}", text)

    def test_both_modes_share_every_rule_but_the_tools_part(self):
        for language in ("ru", "en"):
            profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org", address_form="male",
                              language=language)
            stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")], language)
            renderer = stack.renderer(profile.template_vars(), {})
            suffix = ".en.md" if language == "en" else ".md"
            texts = {}
            for mode in ("classic", "native"):
                mode_text = renderer.render((REPOSITORY / "layers/core/rules" / f"mode-{mode}{suffix}").read_text(encoding="utf-8"), mode)
                full = stack.rules_text(renderer, "claude", mode)
                self.assertIn(mode_text.strip(), full)
                texts[mode] = full.replace(mode_text.strip(), "<tools>")
            with self.subTest(language=language):
                self.assertEqual(texts["classic"], texts["native"])
                native = stack.rules_text(renderer, "claude", "native")
                for classic_only in ("StateM", "phase_context"):
                    self.assertNotIn(classic_only, native)
                # review_evidence.py is named only where NAT-7 sends a phase rule's publish to NAT-4
                self.assertEqual([line[:6] for line in native.splitlines() if "review_evidence" in line], ["NAT-7."])

    def test_native_reads_the_phase_rules_a_layer_points_to(self):
        from test_rule_references import SCENARIOS, Rendered, RuleText  # noqa: PLC0415 - helpers of another test file
        for name in ("core + workplace", "core + workplace, English"):
            profile, extra = SCENARIOS[name]
            stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(path) for path in extra]], profile.language)
            native = RuleText(Path("CLAUDE.md"), stack.rules_text(stack.renderer(profile.template_vars(), profile.layer_answers),
                                                                  "claude", "native"))
            phases = Rendered(profile, extra).phases
            known = set(native.definitions()) | {rule for text in phases.values() for rule in text.definitions()}
            with self.subTest(scenario=name):
                self.assertTrue(any("PUB-" in rule or "CORP-" in rule for _line, rule in native.references()),
                                "the workplace layer points to phase rules")
                self.assertEqual(native.dangling(known), [])
                self.assertIn("~/.claude/phases/", native.text, "with no phase hook native reads them itself")

    def test_running_the_rule_references_file_runs_all_its_tests(self):
        result = subprocess.run([sys.executable, str(REPOSITORY / "tests" / "test_rule_references.py"), "-v"],
                                capture_output=True, text=True, timeout=300, cwd=REPOSITORY)
        self.assertIn("test_the_rules_carry_no_outdated_prompting", result.stderr)

    def test_no_rules_file_claude_code_would_load_by_itself_below_the_root(self):
        nested = [path for path in REPOSITORY.rglob("CLAUDE.md")
                  if path.parent != REPOSITORY and ".git" not in path.parts and "results" not in path.parts]
        self.assertEqual(nested, [])


class ModeCommandTest(InstallerBase):
    """`setup.sh mode` through cli.main, with the fake runner and environment of the installer tests."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(cli.OsLayout, "current", return_value=self.layout))
        self.enterContext(mock.patch.object(cli.Environment, "detect", return_value=self.environment()))
        self.enterContext(mock.patch.object(cli, "CommandRunner", return_value=self.runner))
        self.addCleanup(cli.close_logging)

    def setup(self, profile: Profile) -> None:
        self.install(profile)
        profile.save(self.layout.config_dir)
        self.ledger.save(self.layout.config_dir)

    def mode(self, *arguments: str) -> int:
        with mock.patch("builtins.print"), mock.patch.object(cli.ConsolePrompter, "show") as show:
            code = cli.main(["mode", *arguments])
        self.shown = "\n".join(str(call.args[0]) for call in show.call_args_list)
        return code

    def test_classic_after_a_native_install_brings_the_classic_plugins(self):
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), mode="native"))
        self.assertNotIn("bg-watch@ml-setup", self.settings().get("enabledPlugins", {}))
        self.assertEqual(self.mode("classic"), 0)
        enabled = self.settings().get("enabledPlugins", {})
        for plugin in ("task-pane@ml-setup", "bg-watch@ml-setup"):
            self.assertIs(enabled.get(plugin), True, enabled)
            self.assertIn(plugin, self.ledger_now().plugins)

    def test_a_switch_leaves_a_plan_pane_turned_on_again_and_an_install_turns_it_off(self):
        pane, profile = "plan-pane@claude-plan-pane", self.profile(["claude"], workplace=False)
        self.runner._plugin(pane, True)
        self.setup(profile)
        self.runner._plugin(pane, True)
        self.assertEqual(self.mode("native"), 0)
        self.assertIs(self.settings()["enabledPlugins"][pane], True)
        self.ledger = self.ledger_now()
        self.install(dataclasses.replace(profile, mode="native"))
        self.assertIs(self.settings()["enabledPlugins"][pane], False)

    def test_classic_keeps_the_language_plugins_a_shell_without_their_server_does_not_see(self):
        self.runner.which = lambda name: "/usr/bin/gopls" if name == "gopls" else None
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), mode="native"))
        gopls = "gopls-lsp@claude-plugins-official"
        self.assertIn(gopls, self.ledger_now().plugins)
        self.runner.which = lambda name: None  # the Claude Code that switches has no gopls on PATH
        self.runner.commands.clear()
        self.assertEqual(self.mode("classic"), 0)
        self.assertFalse([argv for argv in self.runner.commands if "uninstall" in argv], self.runner.commands)
        self.assertIn(gopls, self.ledger_now().plugins)
        self.assertIn("task-pane@ml-setup", self.ledger_now().plugins)

    def test_classic_does_not_bring_back_a_language_plugin_the_person_removed(self):
        self.runner.which = lambda name: "/usr/bin/gopls" if name == "gopls" else None
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), mode="native"))
        gopls = "gopls-lsp@claude-plugins-official"
        self.runner.run(["claude", "plugin", "uninstall", gopls])  # the person's own uninstall
        self.runner.which = lambda name: None
        self.runner.commands.clear()
        self.assertEqual(self.mode("classic"), 0)
        self.assertFalse([argv for argv in self.runner.commands if gopls in argv], self.runner.commands)

    def ledger_now(self):
        return cli.Ledger.load(self.layout.config_dir)

    def test_codex_switch_round_trip(self):
        self.setup(self.profile(["codex"], workplace=False))
        self.assertIn("--agent codex", self.read(".codex/skills/mode/SKILL.md"))
        policy = self.home / ".codex/rules/ml-setup.rules"
        classic = self.read(".codex/AGENTS.md")
        hooks = json.loads(self.read(".codex/hooks.json"))
        self.assertIn("task_gate.py", str(hooks))
        self.assertIn("task_gate.py", str(hooks["hooks"]["Stop"]))
        with mock.patch.object(self.runner, "dry_run", True):
            self.assertEqual(self.mode("native", "--dry-run"), 0)
        self.assertEqual(self.read(".codex/AGENTS.md"), classic)
        self.assertFalse(policy.exists())
        for _ in range(2):
            self.assertEqual(self.mode("native"), 0)
            rules = self.read(".codex/AGENTS.md")
            self.assertIn("codex review", rules)
            self.assertNotIn("StateM", rules)
            self.assertNotIn("task_gate.py", self.read(".codex/hooks.json"))
            self.assertTrue(policy.is_file())
        self.ledger = Ledger.load(self.layout.config_dir)
        self.setup(Profile.load(self.layout.config_dir))
        self.assertEqual(self.read(".codex/AGENTS.md"), rules)
        self.assertEqual(self.mode("classic"), 0)
        self.assertFalse(policy.exists())
        self.assertEqual(self.read(".codex/AGENTS.md"), classic)
        self.assertEqual(json.loads(self.read(".codex/hooks.json")), hooks)

    def test_codex_switches_between_native_and_fast(self):
        self.setup(self.profile(["codex"], workplace=False))
        policy = self.home / ".codex/rules/ml-setup.rules"
        self.assertEqual(self.mode("native"), 0)
        native = policy.read_text()
        self.assertEqual(self.mode("fast"), 0)
        self.assertIn("FAST-1. ", self.read(".codex/AGENTS.md"))
        self.assertIn("main_push.py", self.read(".codex/hooks.json"))
        self.assertNotIn("task_gate.py", self.read(".codex/hooks.json"))
        self.assertNotIn('"main"', policy.read_text())
        self.assertIn("/hooks", self.shown, "until the hook is trusted nothing checks a push to main")
        self.assertIn('"--force"', policy.read_text())
        self.assertEqual(self.mode("native"), 0)
        self.assertEqual(policy.read_text(), native)
        self.assertNotIn("main_push.py", self.read(".codex/hooks.json"))
        self.assertEqual(self.mode("fast"), 0)
        self.assertEqual(self.mode("classic"), 0)
        self.assertFalse(policy.exists())

    def test_a_switch_to_fast_killed_at_the_settings_write_is_finished_by_the_same_command(self):
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), mode="native"))
        with self.killed_at_settings():
            self.assertNotEqual(self.mode("fast"), 0)
        self.assertEqual(self.mode("fast"), 0)
        self.assertIn("main_push.py", str(self.settings()["hooks"]))
        self.assertNotIn("Bash(git push * main)", self.settings()["permissions"]["deny"])

    def test_codex_switch_recovers_and_restores_foreign_files(self):
        policy = self.home / ".codex/rules/ml-setup.rules"
        policy.parent.mkdir(parents=True)
        self.setup(self.profile(["codex"], workplace=True))
        write = Journal.write_text

        def interrupt(journal, path, text):
            if path.name == "hooks.json":
                raise KeyboardInterrupt
            write(journal, path, text)

        with mock.patch.object(Journal, "write_text", interrupt):
            self.assertNotEqual(self.mode("native"), 0)
        self.assertEqual(self.mode("native"), 0)
        self.assertIn("PUB-4.", self.read(".codex/AGENTS.md"))
        self.assertNotIn("review_gate.py", self.read(".codex/hooks.json"))
        self.assertIn("prefix_rule", policy.read_text())
        self.ledger = Ledger.load(self.layout.config_dir)
        self.uninstall()
        self.assertFalse(policy.exists())
        self.assertFalse((self.home / ".codex/skills/mode").exists())

    def test_codex_native_keeps_custom_denials(self):
        self.setup(self.profile(["codex"], workplace=False))
        self.assertEqual(self.mode("native"), 0)
        policy = self.home / ".codex/rules/ml-setup.rules"
        custom = policy.read_text() + 'prefix_rule(pattern = ["custom"], decision = "forbidden")'
        policy.write_text(custom)
        self.assertNotEqual(self.mode("native"), 0)
        self.assertEqual(policy.read_text(), custom)
        self.assertEqual(self.mode("classic"), 0)
        self.assertNotEqual(self.mode("native"), 0)
        self.assertEqual(Profile.load(self.layout.config_dir).codex_mode, "classic")
        self.assertEqual(policy.read_text(), custom)

    def test_status_reports_an_incomplete_switch_until_the_retry(self):
        self.setup(self.profile(["codex"], workplace=False))
        self.assertEqual(self.mode("native"), 0)
        with mock.patch.object(Journal, "write_text", side_effect=KeyboardInterrupt):
            self.assertNotEqual(self.mode("classic"), 0)
        with mock.patch.object(cli.ConsolePrompter, "show") as show:
            self.assertNotEqual(cli.main(["status"]), 0)
            self.assertIn("mode classic --agent codex", str(show.call_args_list))
            self.assertEqual(self.mode("classic"), 0)
            self.assertEqual(cli.main(["status"]), 0)

    def test_old_profile_keeps_claude_mode_and_defaults_codex_to_classic(self):
        self.setup(dataclasses.replace(self.profile(["claude", "codex"], workplace=False), mode="native"))
        path = self.layout.config_dir / Profile.FILE
        data = json.loads(path.read_text())
        del data["codex_mode"]
        path.write_text(json.dumps(data))
        loaded = Profile.load(self.layout.config_dir)
        self.assertEqual((loaded.mode, loaded.codex_mode), ("native", "classic"))

    def test_codex_switch_keeps_claude_intact(self):
        self.setup(self.profile(["claude", "codex"], workplace=False))
        paths = (".claude/CLAUDE.md", ".claude/settings.json")
        before = [self.read(path) for path in paths]
        self.assertEqual(self.mode("native", "--agent", "codex"), 0)
        self.assertEqual([self.read(path) for path in paths], before)
        self.assertEqual(Profile.load(self.layout.config_dir).codex_mode, "native")

    def test_the_command_takes_only_the_known_modes(self):
        for mode in ("classic", "native", "fast"):
            self.assertEqual(cli.parse(["mode", mode]).target, mode)
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            cli.parse(["mode", "faster"])
        self.assertNotEqual(self.mode(), 0, "mode needs a target")

    def test_without_a_setup_it_refuses_and_writes_no_profile(self):
        self.assertEqual(self.mode("native"), 1)
        self.assertFalse((self.layout.config_dir / Profile.FILE).exists())

    def test_it_switches_the_mode_and_keeps_the_rest_as_it_was(self):
        self.runner.which = lambda name: "/usr/bin/gopls" if name == "gopls" else None
        self.setup(self.profile(["claude", "codex"], workplace=False))
        self.runner.which = lambda name: None  # Claude Code's own PATH may not see gopls
        skill = self.home / ".codex/skills/review-pr/SKILL.md"
        skill.write_text("my own notes", encoding="utf-8")
        settings = self.settings()
        settings["modelSettings"]["claude-opus-5-5"]["effortLevel"] = "medium"
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")

        self.assertEqual(self.mode("native"), 0)
        self.assertEqual(Profile.load(self.layout.config_dir).mode, "native")
        self.assertIn("(plan mode)", self.read(".claude/CLAUDE.md"))
        self.assertEqual(skill.read_text(encoding="utf-8"), "my own notes")
        self.assertEqual(self.settings()["modelSettings"]["claude-opus-5-5"]["effortLevel"], "medium")
        self.assertIn("gopls-lsp@claude-plugins-official", self.settings()["enabledPlugins"])
        self.assertFalse(self.runner.ran("plugin", "uninstall"))

        self.assertEqual(self.mode("classic"), 0)
        self.assertIn("phase_context.py", self.read(".claude/CLAUDE.md"))
        self.assertEqual(self.settings()["modelSettings"]["claude-opus-5-5"]["effortLevel"], "medium")

    def killed_at_settings(self):
        real = Journal.write_text

        def write(journal, path, text):
            if path.name == "settings.json":
                raise KeyboardInterrupt
            real(journal, path, text)

        return mock.patch.object(Journal, "write_text", write)

    def test_a_switch_killed_at_the_settings_write_is_finished_by_the_same_command(self):
        self.setup(self.profile(["claude"], workplace=False))
        with self.killed_at_settings():
            self.assertNotEqual(self.mode("native"), 0)
        self.assertEqual(self.mode("native"), 0)
        self.assertEqual(self.settings()["enabledPlugins"]["task-pane@ml-setup"], True)
        self.assertEqual(self.settings()["enabledPlugins"]["bg-watch@ml-setup"], False)
        self.assertEqual(self.setup_hooks(), [])

    def test_uninstall_after_a_killed_switch_leaves_the_plugins_as_before(self):
        self.setup(self.profile(["claude"], workplace=False))
        with self.killed_at_settings():
            self.mode("native")
        self.ledger = Ledger.load(self.layout.config_dir)
        self.uninstall()
        self.assertNotIn("permissions", self.settings())
        self.assertFalse(any(value is False for value in self.settings().get("enabledPlugins", {}).values()))

    def test_uninstall_after_a_switch_killed_right_after_the_write_takes_back_the_new_value(self):
        layer = self.home / "work-layer"
        layer.mkdir()
        key = "typescript-lsp@work"

        def turns(on: bool) -> None:
            (layer / "layer.json").write_text(json.dumps({"name": "work", "settings": {"claude": {"enabledPlugins": {key: on}}}}))

        turns(False)
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), layers=[str(layer)]))
        turns(True)
        real = Journal.write_text

        def written_then_killed(journal, path, text):
            real(journal, path, text)
            if path.name == "settings.json":
                raise KeyboardInterrupt

        # The layer as installed now: what the switch writes over is the point here, not the refusal of an updated one.
        with mock.patch.object(Journal, "write_text", written_then_killed), \
                mock.patch.object(cli, "package_digest", return_value=self.ledger.package):
            self.assertEqual(self.mode("native"), cli.EXIT_INTERRUPTED)
        self.assertIs(self.settings()["enabledPlugins"][key], True, "killed after the new value was written")
        self.ledger = Ledger.load(self.layout.config_dir)
        self.uninstall()
        self.assertNotIn(key, self.settings().get("enabledPlugins", {}))

    def test_native_keeps_the_plugins_a_layer_turns_on(self):
        layer = self.home / "work-layer"
        layer.mkdir()
        key = "typescript-lsp@work"
        (layer / "layer.json").write_text(json.dumps({"name": "work", "settings": {"claude": {"enabledPlugins": {key: True}}}}))
        profile = dataclasses.replace(self.profile(["claude"], workplace=False), layers=[str(layer)])
        self.setup(profile)
        self.assertEqual(self.mode("native"), 0)
        self.assertEqual(self.settings()["enabledPlugins"][key], True)
        self.assertEqual(self.settings()["enabledPlugins"]["bg-watch@ml-setup"], False)

    def setup_hooks(self) -> list[str]:
        """The setup's hooks that depend on the mode: typed_command.py stands in every one."""
        found = [command for command in self.hook_commands(self.settings()) if "/.claude/hooks/" in command]
        self.assertEqual(sum("typed_command.py" in command for command in found), 1, found)
        return [command for command in found if "typed_command.py" not in command]

    def test_a_package_updated_since_the_install_is_installed_first(self):
        self.setup(self.profile(["claude"], workplace=False))
        rules = self.read(".claude/CLAUDE.md")
        self.assertTrue(self.ledger.package, "an install records the package it came from")
        self.ledger.package = "an older package"
        self.ledger.save(self.layout.config_dir)
        self.assertEqual(self.mode("native"), 1)
        self.assertEqual(Profile.load(self.layout.config_dir).mode, "classic")
        self.assertEqual(self.read(".claude/CLAUDE.md"), rules)

    def test_the_git_folder_of_a_layer_is_no_part_of_the_package(self):
        layer = self.home / "work-layer"
        (layer / ".git").mkdir(parents=True)
        (layer / "layer.json").write_text(json.dumps({"name": "work", "hook_config": {"review_effort": "medium"}}))
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), layers=[str(layer)]))
        (layer / ".git/FETCH_HEAD").write_text("fetched\n")
        (layer / ".DS_Store").write_bytes(b"Finder")
        self.assertEqual(self.mode("native"), 0, "nothing of the layer changed")

    def test_a_marketplace_that_cannot_be_added_does_not_stop_the_switch_to_classic(self):
        """The rules are classic by then: without the rest nothing would hold them."""
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), mode="native"))
        self.runner.marketplaces.clear()
        self.runner.fail_on = ("plugin", "marketplace", "add")
        self.assertEqual(self.mode("classic"), 0)
        self.assertTrue(self.setup_hooks())
        self.assertNotIn("Bash(git push * main)", self.settings()["permissions"]["deny"])
        self.assertIn("simulated failure", self.shown)
        self.assertEqual(self.mode("classic"), 0)
        self.assertIn("ml-setup", self.runner.marketplaces, "the same command again finishes it")

    def test_a_switch_shows_the_warnings_of_the_plugins(self):
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), mode="native"))
        self.runner.fail_on = ("plugin", "install", "bg-watch@ml-setup")
        self.assertEqual(self.mode("classic"), 0)
        self.assertIn("установить плагин bg-watch@ml-setup", self.shown)

    def test_an_updated_layer_outside_the_package_is_installed_first(self):
        layer = self.home / "work-layer"
        layer.mkdir()
        (layer / "layer.json").write_text(json.dumps({"name": "work", "hook_config": {"review_effort": "medium"}}))
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), layers=[str(layer)]))
        (layer / "layer.json").write_text(json.dumps({"name": "work", "hook_config": {"review_effort": "high"}}))
        self.assertEqual(self.mode("native"), 1)

    def install_with_an_update(self, moment: str) -> int:
        """`setup install` while the package (or the layer, for a step) is updated at `moment`: the questions or a step."""
        layer = self.home / "work-layer"
        layer.mkdir(exist_ok=True)
        (layer / "layer.json").write_text(json.dumps({"name": "work", "hook_config": {"review_effort": "medium"}}))
        dataclasses.replace(self.profile(["claude"], workplace=False), layers=[str(layer)]).save(self.layout.config_dir)
        version = ["old"]

        def updating(real):
            def updated(*arguments, **options):
                if moment.startswith("_step"):
                    (layer / "layer.json").write_text(json.dumps({"name": "work", "hook_config": {"review_effort": "high"}}))
                else:
                    version[0] = "new"
                return real(*arguments, **options)
            return updated

        owner, name = (Installer, moment) if moment.startswith("_step") else (cli.Wizard, "sections")
        update = mock.patch.object(owner, name, updating(getattr(owner, name))) if moment else contextlib.nullcontext()
        digest = installer.package_digest

        def package_digest(stack=None):
            return version[0] + (digest(stack) if stack else "")

        answers = self.home / "answers.json"
        answers.write_text("{}", encoding="utf-8")
        shown = []
        with update, mock.patch.object(cli, "package_digest", package_digest), \
                mock.patch.object(installer, "package_digest", package_digest), \
                mock.patch("builtins.print", lambda *words, **_options: shown.append(" ".join(map(str, words)))):
            code = cli.main(["install", "--answers", str(answers), "--yes"])
        self.shown = "\n".join(shown)
        return code

    def test_a_package_updated_while_the_install_ran_is_not_recorded_as_installed(self):
        for moment in ("questions", "_step_files", "_step_logins"):
            with self.subTest(moment):
                self.assertEqual(self.install_with_an_update(moment), 0)
                self.assertEqual(self.ledger_now().package, "")
                self.assertIn("Пакет сетапа обновился во время установки", self.shown)
                self.assertEqual(self.mode("native"), 1)

    def test_an_install_of_a_package_that_stayed_records_it(self):
        self.assertEqual(self.install_with_an_update(""), 0)
        self.assertTrue(self.ledger_now().package)
        self.assertNotIn("Пакет сетапа обновился", self.shown)

    def test_a_layer_whose_command_writes_into_its_own_folder_is_no_update(self):
        layer = self.home / "work-layer"
        layer.mkdir()
        (layer / "layer.json").write_text(json.dumps({"name": "work", "commands": [{"title": "Tool", "run": ["tool", "{{layer}}"]}]}))
        profile = dataclasses.replace(self.profile(["claude"], workplace=False), layers=[str(layer)])
        real, digest, updated = self.runner.run, installer.package_digest, []

        def run(argv, **options):
            if argv[0] != "tool":
                return real(argv, **options)
            (layer / "stamp").write_text(f"{len(list(layer.iterdir()))} {updated}")
            if "fails" in updated:
                raise CommandError("tool: simulated failure")
            return ""

        def package_digest(stack=None):  # the package itself changes while the command runs, or it does not
            return digest(stack) + ("new" if "package" in updated and (layer / "stamp").exists() else "")

        with mock.patch.object(self.runner, "run", run), mock.patch.object(installer, "package_digest", package_digest):
            for case in ("", "fails", "package"):
                with self.subTest(case):
                    (layer / "stamp").unlink(missing_ok=True)
                    updated[:] = [case]
                    self.setup(profile)
                    self.assertEqual(bool(self.ledger.package), case != "package")
                    if case == "":
                        self.assertEqual(self.mode("native"), 0)

    def test_an_install_that_stopped_leaves_no_package_to_switch_from(self):
        self.setup(self.profile(["claude"], workplace=False))
        # a required step of the next install fails midway
        with mock.patch.object(Installer, "_step_settings", side_effect=OSError("disk full")), \
                contextlib.suppress(SetupStopped):
            self.install(self.profile(["claude"], workplace=False))
        self.ledger.save(self.layout.config_dir)
        self.assertEqual(self.ledger.package, "")
        self.assertEqual(self.mode("native"), 1)

    def test_uninstall_forgets_the_package(self):
        self.setup(self.profile(["claude"], workplace=False))
        self.uninstall()
        self.assertEqual(self.ledger.package, "")

    def test_a_ledger_from_before_the_package_digest_asks_for_an_install(self):
        self.setup(self.profile(["claude"], workplace=False))
        path = self.layout.config_dir / "ledger.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("package")
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.mode("native"), 1)
        self.assertEqual(Profile.load(self.layout.config_dir).mode, "classic")

    def test_a_file_edited_by_hand_does_not_stop_the_switch(self):
        self.setup(self.profile(["claude"], workplace=False))
        (self.home / ".claude/hooks/env_keys.py").write_text("# mine\n", encoding="utf-8")
        self.assertEqual(self.mode("native"), 0)

    def test_the_rules_command_prints_the_installed_native_rules(self):
        native = dataclasses.replace(self.profile(["claude"], workplace=False), mode="native")
        self.setup(native)
        block = self.read(".claude/CLAUDE.md").split("\n", 1)[1].rsplit("\n<!--", 1)[0]
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="utf-8")
        with mock.patch("sys.stdout", console):
            self.assertEqual(cli.main(["rules", "native"]), 0)
        self.assertEqual(raw.getvalue().decode("utf-8").strip(), block.strip())

    def test_the_rules_command_writes_utf8_whatever_the_console_encoding(self):
        self.setup(dataclasses.replace(self.profile(["claude"], workplace=False), mode="native"))
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp1251")  # a Russian Windows console redirected to a file
        with mock.patch("sys.stdout", console):
            self.assertEqual(cli.main(["rules", "native"]), 0)
            console.flush()
        self.assertIn("План до правок", raw.getvalue().decode("utf-8"))

    def test_rules_without_a_mode_names_the_rules_command(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertNotEqual(cli.main(["rules"]), 0)
        self.assertIn("rules classic|native", err.getvalue())
        self.assertNotIn("mode classic|native", err.getvalue())

    def test_a_dry_run_changes_nothing(self):
        self.setup(self.profile(["claude"], workplace=False))
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file() and path.name != "setup.log"}
        self.runner.dry_run = True  # what cli builds for --dry-run; the patched constructor hands out this runner
        self.assertEqual(self.mode("native", "--dry-run"), 0)
        after = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file() and path.name != "setup.log"}
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
