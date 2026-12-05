"""Steps on their own: what a failure asks, what it skips or stops, and what the report says about it."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

from ml_setup.changes import Change, ChangeKind  # noqa: E402
from ml_setup.prompter import Prompter  # noqa: E402
from ml_setup.report import EXIT_DONE, EXIT_INTERRUPTED, EXIT_PARTIAL, EXIT_STOPPED, Report  # noqa: E402
from ml_setup.runner import CommandError  # noqa: E402
from ml_setup.steps import MAX_ATTEMPTS, SetupStopped, Status, Step, StepResult, StepRunner, describe  # noqa: E402


class ScriptedPrompter(Prompter):
    """Answers failure questions from a list, in order; records each question and the options it offered."""

    def __init__(self, answers: list[str] | None = None):
        self.answers, self.asked, self.shown = list(answers or []), [], []

    def choose(self, key, question, options, default):
        self.asked.append((key, [value for value, _label in options]))
        return self.answers.pop(0) if self.answers else default

    def show(self, text):
        self.shown.append(text)


class Flaky:
    """An action that fails `failures` times with `error`, then reports a change."""

    def __init__(self, failures: int, error: BaseException | None = None):
        self.failures, self.calls = failures, 0
        self.error = error or CommandError("npx context7 завершилась с кодом 1: network down")

    def __call__(self) -> StepResult:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return StepResult(Status.DONE, "сделано", [Change(ChangeKind.ADDED, "файл записан")])


def steps(first: Flaky, optional: bool = False) -> list[Step]:
    return [Step("first", "Первый", first, optional=optional), Step("second", "Второй", Flaky(0))]


class StepRunnerTest(HermeticTest):
    def test_a_retried_step_goes_on_and_a_required_one_offers_no_skip(self):
        prompter, first = ScriptedPrompter(["retry"]), Flaky(1)
        results = StepRunner(prompter, ask=True).run_all(steps(first))
        self.assertEqual([result.status for _step, result in results], [Status.DONE, Status.DONE])
        self.assertEqual(first.calls, 2)
        self.assertEqual(prompter.asked, [("failure:first", ["retry", "stop"])])

    def test_a_skipped_optional_step_lets_the_rest_run_and_the_report_says_partial(self):
        prompter = ScriptedPrompter(["skip"])
        results = StepRunner(prompter, ask=True).run_all(steps(Flaky(1), optional=True))
        self.assertEqual(prompter.asked, [("failure:first", ["retry", "skip", "stop"])])
        self.assertEqual([result.status for _step, result in results], [Status.SKIPPED_AFTER_FAILURE, Status.DONE])
        report = Report(results, Path("setup.log"))
        self.assertEqual(report.exit_code, EXIT_PARTIAL)
        self.assertTrue(report.text().startswith("⚠ Сетап установлен частично"))
        self.assertIn("network down", report.text())

    def test_stop_keeps_what_was_done_marks_the_rest_not_run_and_explains(self):
        with self.assertRaises(SetupStopped) as caught:
            StepRunner(ScriptedPrompter(["stop"]), ask=True).run_all(steps(Flaky(1)))
        statuses = [result.status for _step, result in caught.exception.results]
        self.assertEqual(statuses, [Status.FAILED, Status.NOT_RUN])
        report = Report(caught.exception.results, Path("setup.log"), caught.exception)
        self.assertEqual(report.exit_code, EXIT_STOPPED)
        text = report.text()
        self.assertTrue(text.startswith("✖ Сетап остановлен на шаге «Первый»"))
        self.assertIn("повторный запуск продолжит", text)
        self.assertIn("Сделай вручную:", text)
        self.assertNotIn("Traceback", text)

    def test_without_a_person_optional_failures_are_skipped_and_required_ones_stop(self):
        prompter = ScriptedPrompter()
        results = StepRunner(prompter, ask=False).run_all(steps(Flaky(1), optional=True))
        self.assertEqual(results[0][1].status, Status.SKIPPED_AFTER_FAILURE)
        with self.assertRaises(SetupStopped):
            StepRunner(prompter, ask=False).run_all(steps(Flaky(1)))
        self.assertEqual(prompter.asked, [])

    def test_ctrl_c_in_a_step_stops_with_a_report(self):
        with self.assertRaises(SetupStopped) as caught:
            StepRunner(ScriptedPrompter(), ask=True).run_all(steps(Flaky(1, KeyboardInterrupt())))
        report = Report(caught.exception.results, Path("setup.log"), caught.exception)
        self.assertEqual(report.exit_code, EXIT_INTERRUPTED)
        self.assertIn("прерван на шаге «Первый»", report.text())

    def test_a_step_unticked_by_the_person_does_not_run(self):
        first = Flaky(0)
        results = StepRunner(ScriptedPrompter(), ask=True, skipped={"first"}).run_all(steps(first, optional=True))
        self.assertEqual(first.calls, 0)
        self.assertEqual(results[0][1].status, Status.SKIPPED_BY_CHOICE)
        self.assertEqual(Report(results, Path("setup.log")).exit_code, EXIT_DONE)

    def test_a_bug_of_the_setup_is_not_taken_for_a_failed_step(self):
        with self.assertRaises(KeyError):
            StepRunner(ScriptedPrompter(), ask=True).run_all(steps(Flaky(1, KeyError("oops"))))

    def test_retry_is_offered_a_limited_number_of_times(self):
        prompter = ScriptedPrompter(["retry"] * 10)
        with self.assertRaises(SetupStopped):
            StepRunner(prompter, ask=True).run_all(steps(Flaky(100)))
        self.assertEqual(len(prompter.asked), MAX_ATTEMPTS)
        self.assertNotIn("retry", prompter.asked[-1][1])


class ReportTest(HermeticTest):
    def test_reasons_are_one_readable_line(self):
        self.assertEqual(describe(PermissionError(13, "Permission denied", "/home/ann/.claude")),
                         "Permission denied: /home/ann/.claude")
        error = CommandError("git clone x завершилась с кодом 128: line1\nline2\nfatal: could not resolve host\n")
        self.assertEqual(describe(error), "git clone x завершилась с кодом 128: line1 / line2 / fatal: could not resolve host")

    def test_nothing_changed_is_said_plainly(self):
        results = [(Step("rules", "Правила", Flaky(0)), StepResult(Status.UNCHANGED, "уже актуальны"))]
        text = Report(results, Path("setup.log")).text()
        self.assertIn("✔ Сетап установлен: 1 из 1 шагов", text)
        self.assertIn("Изменено: ничего, все уже было настроено", text)

    def test_changes_are_counted_by_kind_and_kept_items_are_not_changes(self):
        results = [
            (Step("files", "Файлы", Flaky(0)), StepResult(Status.DONE, "", [Change(ChangeKind.ADDED, "a"), Change(ChangeKind.UPDATED, "b")])),
            (Step("mcp", "MCP", Flaky(0), kind="mcp"), StepResult(Status.DONE, "", [Change(ChangeKind.ADDED, "claude: MCP x добавлен"),
                                                                     Change(ChangeKind.KEPT, "claude: MCP y оставлен твой")])),
        ]
        self.assertIn("Изменено: 2 файла, 1 MCP", Report(results, Path("setup.log")).text())


class ReviewFindingsTest(HermeticTest):
    def test_a_command_failure_shows_the_reason_before_the_command(self):
        error = CommandError("full message", f"/usr/bin/git clone https://example.org/x {Path.home()}/y",
                             "код 128: fatal: could not resolve host")
        self.assertEqual(describe(error), "код 128: fatal: could not resolve host (git clone https://example.org/x)")

    def test_a_note_alone_leaves_the_step_unchanged_and_is_not_counted(self):
        result = StepResult.from_changes([Change(ChangeKind.KEPT, "блок правил оставлен с твоими правками: ~/.claude/CLAUDE.md")],
                                         "уже актуальны")
        self.assertEqual(result.status, Status.UNCHANGED)
        report = Report([(Step("rules", "Правила", Flaky(0)), result)], Path("setup.log"))
        self.assertIn("Изменено: ничего", report.text())

    def test_an_answers_file_can_answer_a_failure_question(self):
        from ml_setup.prompter import AnswersPrompter
        first = Flaky(1)
        results = StepRunner(AnswersPrompter({"failure:first": "retry"}), ask=False).run_all(steps(first))
        self.assertEqual(results[0][1].status, Status.DONE)
        self.assertEqual(first.calls, 2)


class SecondReviewStepsTest(HermeticTest):
    def test_an_answer_the_question_does_not_offer_falls_back_instead_of_crashing(self):
        from ml_setup.prompter import AnswersPrompter
        for answers in ({"failure:first": "retry"}, {"failure": "skip"}):
            with self.subTest(answers=answers), self.assertRaises(SetupStopped):
                StepRunner(AnswersPrompter(answers), ask=False).run_all(steps(Flaky(100)))


class ThirdReviewStepsTest(HermeticTest):
    def test_ctrl_c_keeps_what_the_step_did_before_it(self):
        step = Step("mcp", "MCP", Flaky(1, KeyboardInterrupt()), progress=lambda: ["claude: MCP context7 добавлен"], kind="mcp")
        with self.assertRaises(SetupStopped) as caught:
            StepRunner(ScriptedPrompter(), ask=True).run_all([step])
        self.assertEqual(caught.exception.results[0][1].changes, ["claude: MCP context7 добавлен"])


class FourthReviewStepsTest(HermeticTest):
    def test_an_installed_program_is_a_change_and_a_kept_one_is_not(self):
        from ml_setup.changes import Change, ChangeKind
        from ml_setup.steps import is_change
        installed = Change(ChangeKind.ADDED, "поставлен gh")  # "поставлен" contains "оставлен": words cannot decide
        self.assertTrue(is_change(installed))
        self.assertFalse(is_change(Change(ChangeKind.KEPT, "claude: MCP x оставлен твой")))
        self.assertEqual(StepResult.from_changes([installed], "уже стоит").status, Status.DONE)

    def test_a_change_without_a_kind_is_refused(self):
        from ml_setup.steps import is_change
        with self.assertRaisesRegex(TypeError, "Change"):
            is_change("поставлен gh")


class LinuxFindingsTest(HermeticTest):
    real_programs = ("bash",)

    def test_a_failed_piped_installer_shows_curl_and_its_url(self):
        error = CommandError("x", "bash -c set -o pipefail; curl -fsSL https://claude.ai/install.sh | bash",
                             "код 6: curl: (6) Could not resolve host: claude.ai")
        text = describe(error)
        self.assertIn("Could not resolve host: claude.ai", text)
        self.assertIn("(curl -fsSL https://claude.ai/install.sh | bash)", text)

    def test_a_piped_installer_fails_when_its_download_fails(self):
        import shutil
        from ml_setup.runner import CommandRunner
        if not shutil.which("bash"):
            self.skipTest("no bash")
        from ml_setup.toolchain import CLAUDE_UNIX
        script = CLAUDE_UNIX[2].replace("curl -fsSL https://claude.ai/install.sh", "false")
        with self.assertRaises(CommandError):
            CommandRunner().run(["bash", "-c", script], timeout=20)

    def test_each_dry_run_writes_its_own_log(self):
        import tempfile
        from ml_setup.cli import close_logging, configure_logging
        from ml_setup.oslayout import OsLayout
        layout = OsLayout(Path(tempfile.gettempdir()), "linux")
        first, second = configure_logging(layout, False, True), configure_logging(layout, False, True)
        self.assertNotEqual(first, second)
        close_logging()  # Windows refuses to delete a file a handler still holds
        for path in (first, second):
            path.unlink(missing_ok=True)

    def test_apple_double_files_of_a_layer_are_skipped(self):
        from ml_setup.layers import ALWAYS_EXCLUDED
        import fnmatch
        self.assertTrue(any(fnmatch.fnmatch("._plan.md", pattern) for pattern in ALWAYS_EXCLUDED))


if __name__ == "__main__":
    unittest.main()
