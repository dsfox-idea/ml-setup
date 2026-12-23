"""Commands a layer runs at the end of an install (`commands` in layer.json): parsed with the layer, run in order as
one optional step, a failure a warning that does not stop the setup."""

from __future__ import annotations

import json
import sys
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installer import REPOSITORY, InstallerBase  # noqa: E402

from ml_setup.installer import Installer  # noqa: E402
from ml_setup.layers import Layer, LayerCommand, LayerError, LayerStack  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.i18n import tr  # noqa: E402
from ml_setup.runner import CommandError, CommandRunner  # noqa: E402
from ml_setup.steps import describe  # noqa: E402

# Short real programs a test command stands for: what they print and how they end.
PROGRAMS = {
    "ok2": "print('almost done'); raise SystemExit(2)",
    "fails": "print('line one'); print('the last line'); raise SystemExit(3)",
    "hangs": "import time; print('started', flush=True); time.sleep(30)",
    "fine": "print('fine')",
}


def real(argv, options):
    """Runs the program a `tool NAME` command stands for, through the real runner."""
    program = [sys.executable, "-c", textwrap.dedent(PROGRAMS[argv[1]])] if argv[1] in PROGRAMS else ["/nonexistent/tool"]
    return CommandRunner(heartbeat=0.2).run(program, **options)


class LayerCommandsTest(InstallerBase):
    def layer(self, commands, name: str = "extra", questions=()) -> Path:
        root = self.home / name
        root.mkdir(exist_ok=True)
        data = {"name": name, "questions": [{"key": "login", "text": "Login", "default": "ann"}, *questions],
                "commands": commands}
        (root / "layer.json").write_text(json.dumps(data), encoding="utf-8")
        return root

    def run_install(self, commands, agents=("claude",), runs=None, skipped=(), questions=(),
                    answers=None, prompter=None) -> tuple[Installer, list]:
        """The installer (its `warnings` hold each failed command's reason) and the step results."""
        folder = self.layer(commands, questions=questions)
        profile = self.profile(list(agents), workplace=False)
        profile.layer_answers = {"extra": {"login": "ann", **(answers or {})}}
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
        installer = Installer(self.environment(), self.runner, prompter or AnswersPrompter({}), self.ledger)
        results = installer.install(profile, stack)
        return installer, results

    def test_a_command_is_parsed_with_its_defaults(self):
        layer = Layer.load(self.layer([{"title": "Tool", "run": ["tool", "--x"]}]))
        self.assertEqual(layer.commands, [LayerCommand("Tool", ("tool", "--x"), 1800, (0,), ())])

    def test_a_malformed_command_is_refused(self):
        for bad in ({"run": ["tool"]}, {"title": "T"}, {"title": "T", "run": "tool x"}, {"title": "T", "run": []},
                    {"title": "T", "run": ["tool"], "ok": ["0"]}, {"title": "T", "run": ["tool"], "timeout": 0},
                    {"title": "T", "run": ["tool"], "requires_agents": "claude"},
                    {"title": "T", "run": ["tool"], "requires_agents": None},
                    {"title": "T", "run": ["tool"], "requires_agents": [1]}):
            with self.subTest(bad=bad), self.assertRaises(LayerError):
                Layer.load(self.layer([bad]))

    def test_the_command_runs_with_the_layer_values_and_the_hook_python(self):
        installer, _ = self.run_install(
            [{"title": "Tool", "run": ["python", "{{layer}}/x.py", "--login", "{{login}}", "--agents", "{{agents}}"],
              "timeout": 60, "ok": [0, 2]}],
            agents=("claude", "codex"))
        script = f"{(self.home / 'extra').as_posix()}/x.py"
        command = next(argv for argv in self.runner.commands if argv[1:2] == [script])
        self.assertEqual(command, [str(installer.hook_python), script, "--login", "ann", "--agents", "claude,codex"])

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
        installer, results = self.run_install(
            [{"title": name, "run": ["tool", name]} for name in ("First", "Second", "Third")], runs=runs)
        summary = {step.key: result for step, result in results}["layer_commands"].summary
        self.assertIn("First, Second, Third", summary)
        for name in ("First", "Second", "Third"):
            self.assertTrue(any(f"«{name}»" in warning and "code 1" in warning for warning in installer.warnings))

    def results(self, commands, **options) -> dict:
        """The step results by key, and under "notes" the step's line with the installer's warnings."""
        installer, results = self.run_install(commands, runs=real, **options)
        steps = {step.key: result for step, result in results}
        steps["notes"] = "\n".join([steps["layer_commands"].summary, *installer.warnings])
        return steps

    def ran(self, name: str) -> bool:
        return ["tool", name] in self.runner.commands

    def test_a_real_exit_code_in_ok_passes(self):
        step = self.results([{"title": "Fine", "run": ["tool", "ok2"], "ok": [0, 2]}])["layer_commands"]
        self.assertEqual(step.status.value, "done")

    def test_a_failure_shows_its_code_and_last_lines_and_the_next_command_runs(self):
        steps = self.results([{"title": "Broken", "run": ["tool", "fails"]}, {"title": "Next", "run": ["tool", "fine"]}])
        summary = steps["notes"]
        self.assertEqual(steps["layer_commands"].status.value, "skipped_after_failure")
        for part in ("Broken", "3", "the last line"):
            self.assertIn(part, summary)
        self.assertNotIn("Next", summary)
        self.assertTrue(self.ran("fine"))
        self.assertIn("logins", steps, "the setup goes on after it")

    def test_a_command_past_its_timeout_is_stopped_with_its_output_in_the_report(self):
        steps = self.results([{"title": "Slow", "run": ["tool", "hangs"], "timeout": 1},
                              {"title": "Next", "run": ["tool", "fine"]}])
        summary = steps["notes"]
        self.assertEqual(steps["layer_commands"].status.value, "skipped_after_failure")
        for part in ("Slow", tr("не ответила за {timeout} с, остановлена", timeout=1), "started"):
            self.assertIn(part, summary)
        self.assertTrue(self.ran("fine"))
        self.assertIn("logins", steps)

    def test_a_missing_program_is_named_with_the_reason(self):
        summary = self.results([{"title": "Gone", "run": ["tool", "missing"]}])["notes"]
        self.assertIn("Gone", summary)
        self.assertIn("/nonexistent/tool", summary)

    def test_a_missing_program_is_named_when_the_system_does_not_name_it(self):
        with mock.patch("subprocess.Popen", side_effect=FileNotFoundError(2, "The system cannot find the file specified")):
            self.assertIn("/nonexistent/tool", self.results([{"title": "Gone", "run": ["tool", "missing"]}])["notes"])

    def test_a_long_output_is_cut_to_its_end(self):
        PROGRAMS["noisy"] = "print('x' * 2000); print('the end'); raise SystemExit(1)"
        self.addCleanup(PROGRAMS.pop, "noisy")
        notes = self.results([{"title": "Noisy", "run": ["tool", "noisy"]}])["notes"].splitlines()
        self.assertIn("the end", notes[-1])
        self.assertLess(len(notes[-1]), 400)

    def test_every_failure_keeps_its_reason_however_many_fail(self):
        PROGRAMS["noisy"] = "print('x' * 2000); print('the end'); raise SystemExit(1)"
        self.addCleanup(PROGRAMS.pop, "noisy")
        names = ["One", "Two", "Three", "Four", "Five"]
        notes = self.results([{"title": name, "run": ["tool", "noisy"]} for name in names])["notes"]
        for name in names:
            self.assertTrue(any(f"«{name}»" in line and line.endswith("the end") for line in notes.splitlines()), name)

    def test_a_timeout_after_many_lines_still_says_it_was_stopped(self):
        PROGRAMS["chatty"] = "import time; print(1, 2, 3, 4, 5, sep=chr(10), flush=True); time.sleep(30)"
        self.addCleanup(PROGRAMS.pop, "chatty")
        with self.assertRaises(CommandError) as caught:
            real(["tool", "chatty"], {"timeout": 1})
        self.assertIn(tr("не ответила за {timeout} с, остановлена", timeout=1), describe(caught.exception))

    def test_a_timeout_after_one_very_long_line_still_says_it_was_stopped(self):
        PROGRAMS["wide"] = "import time; print('x' * 2000, flush=True); time.sleep(30)"
        self.addCleanup(PROGRAMS.pop, "wide")
        with self.assertRaises(CommandError) as caught:
            real(["tool", "wide"], {"timeout": 1})
        text = describe(caught.exception)
        self.assertIn(tr("не ответила за {timeout} с, остановлена", timeout=1), text)
        self.assertLessEqual(len(text), 300)

    def retried(self, failures: int, *choices: str) -> tuple[Installer, dict, list[str]]:
        """An install whose command fails `failures` times, each failure answered with the next of `choices`: the
        installer, the results by key and what the terminal showed, the questions included."""
        shown, answers, attempts = [], iter(choices), []

        class Terminal(AnswersPrompter):
            def show(self, text):
                shown.append(text)

            def choose(self, key, question, options, default):
                shown.append(f"? {key}")
                return next(answers)

        def runs(argv, options):
            attempts.append(argv)
            if len(attempts) <= failures:
                raise CommandError("tool failed", " ".join(argv), "code 7: no space left")
            return ""
        installer, results = self.run_install([{"title": "Tool", "run": ["tool", "x"]}], runs=runs,
                                              prompter=Terminal({"failure:layer_commands": "asked"}))
        return installer, {step.key: result for step, result in results}, shown

    def test_a_retry_that_passes_leaves_no_warning_of_the_failure(self):
        installer, steps, _ = self.retried(1, "retry")
        self.assertEqual(steps["layer_commands"].status.value, "done")
        self.assertFalse([warning for warning in installer.warnings if "«Tool»" in warning])

    def test_a_retry_that_fails_again_is_reported_once(self):
        installer, steps, _ = self.retried(2, "retry", "skip")
        self.assertEqual(steps["layer_commands"].status.value, "skipped_after_failure")
        self.assertEqual(len([warning for warning in installer.warnings if "«Tool»" in warning]), 1)

    def test_the_reason_is_shown_before_the_question(self):
        _, _, shown = self.retried(2, "retry", "skip")
        reason = next((index for index, line in enumerate(shown) if "«Tool»" in line and "no space left" in line), None)
        self.assertIsNotNone(reason, shown)
        self.assertLess(reason, shown.index("? failure:layer_commands"))

    def test_a_typo_in_one_command_fails_it_alone(self):
        steps = self.results([{"title": "Typo", "run": ["tool", "{{nope}}"]}, {"title": "Next", "run": ["tool", "fine"]}])
        summary = steps["notes"]
        self.assertIn("Typo", summary)
        self.assertIn("nope", summary)
        self.assertTrue(self.ran("fine"))

    def test_the_agents_value_is_whole_beside_a_list_question_of_that_name(self):
        self.run_install([{"title": "Tool", "run": ["tool", "{{agents}}", "{{layer}}"]}], agents=("claude", "codex"),
                         runs=lambda argv, options: "", questions=[{"key": "agents", "text": "A", "list": True},
                                                                   {"key": "layer", "text": "L", "list": True}],
                         answers={"agents": "x,y", "layer": "p,q"})
        self.assertIn(["tool", "claude,codex", (self.home / "extra").as_posix()], self.runner.commands)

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
