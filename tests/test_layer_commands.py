"""Commands a layer runs at the end of an install (`commands` in layer.json): parsed with the layer, run in order as
one optional step, a failure a warning that does not stop the setup."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installer import REPOSITORY, InstallerBase  # noqa: E402

from ml_setup.installer import Installer  # noqa: E402
from ml_setup.layers import Layer, LayerCommand, LayerError, LayerStack  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.runner import CommandError  # noqa: E402


class LayerCommandsTest(InstallerBase):
    def layer(self, commands, name: str = "extra") -> Path:
        root = self.home / name
        root.mkdir(exist_ok=True)
        data = {"name": name, "questions": [{"key": "login", "text": "Login", "default": "ann"}], "commands": commands}
        (root / "layer.json").write_text(json.dumps(data), encoding="utf-8")
        return root

    def run_install(self, commands, agents=("claude",), runs=None, skipped=()) -> tuple[Installer, list]:
        folder = self.layer(commands)
        profile = self.profile(list(agents), workplace=False)
        profile.layer_answers = {"extra": {"login": "ann"}}
        profile.skipped_steps = list(skipped)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), Layer.load(folder)], profile.language)
        if runs is not None:
            real = self.runner.run

            def run(argv, **options):
                if argv[:1] == ["tool"]:
                    self.runner.commands.append(list(argv))
                    return runs(argv, options)
                return real(argv, **options)
            self.runner.run = run
        installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        results = installer.install(profile, stack)
        return installer, results

    def test_a_command_is_parsed_with_its_defaults(self):
        layer = Layer.load(self.layer([{"title": "Tool", "run": ["tool", "--x"]}]))
        self.assertEqual(layer.commands, [LayerCommand("Tool", ("tool", "--x"), 1800, (0,), ())])

    def test_a_malformed_command_is_refused(self):
        for bad in ({"run": ["tool"]}, {"title": "T"}, {"title": "T", "run": "tool x"}, {"title": "T", "run": []},
                    {"title": "T", "run": ["tool"], "ok": ["0"]}, {"title": "T", "run": ["tool"], "timeout": 0}):
            with self.subTest(bad=bad), self.assertRaises(LayerError):
                Layer.load(self.layer([bad]))

    def test_the_command_runs_with_the_layer_values_and_the_hook_python(self):
        installer, _ = self.run_install(
            [{"title": "Tool", "run": ["python", "{{layer}}/x.py", "--login", "{{login}}", "--agents", "{{agents}}"],
              "timeout": 60, "ok": [0, 2]}],
            agents=("claude", "codex"))
        command = next(argv for argv in self.runner.commands if argv[1:2] == [f"{self.home / 'extra'}/x.py"])
        self.assertEqual(command, [str(installer.hook_python), f"{self.home / 'extra'}/x.py", "--login", "ann",
                                   "--agents", "claude,codex"])

    def test_an_exit_code_in_ok_passes_and_another_warns_without_stopping(self):
        def runs(argv, options):
            if options.get("ok") == (0, 2):
                return ""
            raise CommandError("tool exited with 3", " ".join(argv), "code 3")
        _, results = self.run_install([{"title": "Fine", "run": ["tool", "a"], "ok": [0, 2]},
                                       {"title": "Broken", "run": ["tool", "b"]}], runs=runs)
        step = {step.key: result for step, result in results}["layer_commands"]
        self.assertEqual(step.status.value, "skipped_after_failure")
        self.assertIn("Broken", step.summary)
        self.assertIn("logins", {step.key for step, _ in results}, "the setup goes on after it")

    def test_each_failed_command_is_named_in_the_report(self):
        def runs(argv, options):
            raise CommandError(f"{argv[1]} failed", " ".join(argv), "code 1: line one\nline two\n" + "x" * 400)
        _, results = self.run_install([{"title": name, "run": ["tool", name]} for name in ("First", "Second", "Third")],
                                      runs=runs)
        summary = {step.key: result for step, result in results}["layer_commands"].summary
        for name in ("First", "Second", "Third"):
            self.assertIn(f"{name} (code 1: line one)", summary)

    def test_the_person_can_leave_the_step_out(self):
        _, results = self.run_install([{"title": "Tool", "run": ["tool", "x"]}], runs=lambda argv, options: "",
                                      skipped=["layer_commands"])
        self.assertEqual({step.key: result for step, result in results}["layer_commands"].status.value,
                         "skipped_by_choice")
        self.assertFalse([argv for argv in self.runner.commands if argv[:1] == ["tool"]])

    def test_the_timeout_is_passed_on(self):
        seen = {}

        def runs(argv, options):
            seen.update(options)
            return ""
        self.run_install([{"title": "Slow", "run": ["tool"], "timeout": 42}], runs=runs)
        self.assertEqual(seen["timeout"], 42)

    def test_a_command_for_an_agent_not_chosen_is_left_out(self):
        self.run_install([{"title": "Codex only", "run": ["tool", "codex"], "requires_agents": ["codex"]}],
                         agents=("claude",), runs=lambda argv, options: "")
        self.assertFalse([argv for argv in self.runner.commands if argv[:1] == ["tool"]])

    def test_a_setup_without_layer_commands_has_no_such_step(self):
        profile = self.profile(["claude"], workplace=False)
        results = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger).install(
            profile, LayerStack([Layer.load(REPOSITORY / "layers" / "core")], profile.language))
        self.assertNotIn("layer_commands", {step.key for step, _ in results})

    def test_uninstall_runs_no_layer_command(self):
        self.run_install([{"title": "Tool", "run": ["tool", "x"]}], runs=lambda argv, options: "")
        before = len(self.runner.commands)
        self.uninstall()
        self.assertFalse([argv for argv in self.runner.commands[before:] if argv[:1] == ["tool"]])


if __name__ == "__main__":
    unittest.main()
