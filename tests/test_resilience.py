"""The setup under failure: every external command fails or hangs in turn, Ctrl+C lands on every command, the
machine has broken or unwritable files. Each time the setup must end with a report instead of a crash, keep what
it did on record, and a rerun must bring the machine to the same state as a run that never failed."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

from test_installer import FOREIGN_RULES, FOREIGN_SETTINGS, REPOSITORY, FakeRunner, InstallerBase  # noqa: E402

from ml_setup.files import BLOCK_END, BLOCK_START  # noqa: E402
from ml_setup.installer import Installer  # noqa: E402
from ml_setup.layers import Layer, LayerStack  # noqa: E402
from ml_setup.ledger import Ledger, digest  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.report import EXIT_DONE, EXIT_INTERRUPTED, EXIT_PARTIAL, EXIT_STOPPED, Report  # noqa: E402
from ml_setup.runner import CommandError  # noqa: E402
from ml_setup.steps import SetupStopped, Status  # noqa: E402

FAULTS = {
    "fails": lambda argv: CommandError(f"{' '.join(argv)} завершилась с кодом 1: simulated failure"),
    "hangs": lambda argv: CommandError(f"{' '.join(argv)}: не ответила за 120 с, остановлена"),
    "ctrl+c": lambda argv: KeyboardInterrupt(),
}


def normalized(value):
    """Lists in a stable order: the order servers or plugins were recorded in does not matter."""
    if isinstance(value, dict):
        return {key: normalized(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted((normalized(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    return value


class FaultyRunner(FakeRunner):
    """The fake machine of the installer tests, with a fault on the n-th command the setup runs."""

    def __init__(self, home: Path, fault_at: int | None = None, fault: str = "fails"):
        super().__init__(home)
        self.fault_at, self.fault, self.count = fault_at, fault, 0

    def run(self, argv, **kwargs) -> str:
        self.count += 1
        if self.count == self.fault_at:
            self.commands.append(list(argv))
            raise FAULTS[self.fault](argv)
        if argv[1:2] == ["clone"]:
            (Path(argv[-1]) / ".git").mkdir(parents=True)
            (Path(argv[-1]) / "SKILL.md").write_text("---\nname: fake\n---\n")
        return super().run(argv, **kwargs)


class RecordingAnswers(AnswersPrompter):
    def __init__(self, answers: dict):
        super().__init__(answers)
        self.asked: list[str] = []

    def choose(self, key, question, options, default):
        self.asked.append(key)
        return super().choose(key, question, options, default)


class ResilienceBase(InstallerBase):
    def fresh(self) -> None:
        """A new clean machine inside the same test."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / ".config"), "CODEX_HOME": str(self.home / ".codex")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.layout = OsLayout(self.home, "linux")
        # The machine running the tests may have github-mcp-server; a clean one must not be needed.
        which = mock.patch("ml_setup.toolchain.shutil.which",
                           lambda name, path=None: "/usr/bin/github-mcp-server" if name == "github-mcp-server" else None)
        which.start()
        self.addCleanup(which.stop)
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "CLAUDE.md").write_text(FOREIGN_RULES, encoding="utf-8")
        (self.home / ".claude" / "settings.json").write_text(json.dumps(FOREIGN_SETTINGS), encoding="utf-8")
        self.ledger = Ledger()

    def full_profile(self):
        profile = self.profile(["claude", "codex"], workplace=True)
        profile.github_mcp = True
        return profile

    def run_setup(self, runner: FakeRunner, prompter=None):
        """One run the way the command line does it: the results, the stop if any, and the report."""
        profile = self.full_profile()
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in profile.layers]])
        installer = Installer(self.environment(), runner, prompter or AnswersPrompter({}), self.ledger)
        stopped = None
        try:
            results = installer.install(profile, stack)
        except SetupStopped as stop:
            stopped, results = stop, stop.results
        return results, stopped, Report(results, self.home / "setup.log", stopped, warnings=installer.warnings)

    def tilde(self, text: str) -> str:
        """The home folder as ~ in every spelling a file may hold: native, with / (hook commands), JSON-escaped."""
        for spelling in sorted({str(self.home).replace("\\", "\\\\"), str(self.home), self.home.as_posix()}, key=len, reverse=True):
            text = text.replace(spelling, "~")
        return text

    def state(self, runner: FakeRunner) -> dict:
        """What the setup leaves on the machine, with the home folder written as ~."""
        files = {}
        for path in sorted(self.home.rglob("*")):
            relative = path.relative_to(self.home).as_posix()
            # The ledger file is compared through self.ledger below; its digests depend on the home path.
            if (path.is_file() and "/backups/" not in f"/{relative}" and not relative.endswith("setup.log")
                    and not relative.endswith("ml-setup/ledger.json")):
                text = path.read_bytes().decode("utf-8", "replace")
                if path.suffix == ".json":
                    # Key order of a JSON file does not change what it means.
                    try:
                        text = json.dumps(normalized(json.loads(text)), sort_keys=True)
                    except ValueError:
                        pass
                files[relative] = self.tilde(text)
        for name, recorded in self.ledger.files.items():
            # The ledger must describe the files as they are, or the next run takes the setup's file for the person's.
            self.assertEqual(digest(Path(name).read_bytes()), recorded, f"stale ledger entry for {name}")
        ledger = normalized(dataclasses.asdict(self.ledger))
        ledger.pop("last_run", None)
        # Digests depend on the home path inside the files; the files themselves are compared above.
        text = re.sub(r'"[0-9a-f]{40,64}"', '"<digest>"', self.tilde(json.dumps(ledger, sort_keys=True)))
        return {"files": files, "ledger": text, "codex": {name: self.tilde(value) for name, value in sorted(runner.codex_servers.items())},
                "marketplaces": sorted(runner.marketplaces)}


class EveryCommandFailsTest(ResilienceBase):
    def test_each_command_failing_hanging_or_interrupted_ends_in_a_report_and_a_rerun_repairs(self):
        self.fresh()
        reference = FaultyRunner(self.home)
        _results, stopped, report = self.run_setup(reference)
        self.assertIsNone(stopped)
        self.assertEqual(report.exit_code, EXIT_DONE, report.text())
        expected = self.state(reference)
        total = reference.count
        self.assertGreater(total, 10, "the setup should run a fair number of commands")

        for fault in FAULTS:
            for index in range(1, total + 1):
                with self.subTest(fault=fault, command=index):
                    self.fresh()
                    runner = FaultyRunner(self.home, index, fault)
                    first = RecordingAnswers({})
                    results, stopped, report = self.run_setup(runner, first)
                    failed_command = " ".join(runner.commands[index - 1]) if len(runner.commands) >= index else "(none)"
                    text = report.text()
                    self.assertNotIn("Traceback", text)
                    if stopped is not None:
                        self.assertEqual(report.exit_code, EXIT_INTERRUPTED if fault == "ctrl+c" else EXIT_STOPPED, text)
                        self.assertIn(f"на шаге «{stopped.step.title}»", text)
                        after = [result.status for step, result in results][[step for step, _ in results].index(stopped.step) + 1:]
                        self.assertTrue(all(status is Status.NOT_RUN for status in after), text)
                    else:
                        # An optional step was skipped, or the step took the failure itself (a plugin it could not
                        # install becomes a warning).
                        self.assertIn(report.exit_code, (EXIT_DONE, EXIT_PARTIAL), text)

                    rerun = RecordingAnswers({})
                    runner.fault_at = None
                    _results, again, report = self.run_setup(runner, rerun)
                    self.assertIsNone(again, f"rerun after a fault on {failed_command} stopped:\n{report.text()}")
                    self.assertEqual(report.exit_code, EXIT_DONE, report.text())
                    self.assertEqual(self.state(runner), expected, f"rerun after a fault on {failed_command}")
                    again_asked = sorted(set(rerun.asked) & set(first.asked) - {key for key in first.asked if key.startswith("login")})
                    self.assertEqual(again_asked, [], f"rerun after a fault on {failed_command} asked again")


class BrokenMachineTest(ResilienceBase):
    def test_a_settings_file_that_does_not_parse_stops_with_its_name_and_stays_as_it_was(self):
        self.fresh()
        broken = "{ not json"
        (self.home / ".claude" / "settings.json").write_text(broken, encoding="utf-8")
        _results, stopped, report = self.run_setup(FaultyRunner(self.home))
        self.assertIsNotNone(stopped)
        self.assertEqual(stopped.step.key, "settings")
        self.assertIn("settings.json", report.text())
        self.assertEqual((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"), broken)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "permissions do not bind here")
    def test_a_folder_the_setup_cannot_write_stops_with_the_path(self):
        self.fresh()
        claude = self.home / ".claude"
        claude.chmod(0o500)
        self.addCleanup(claude.chmod, 0o700)
        _results, stopped, report = self.run_setup(FaultyRunner(self.home))
        self.assertIsNotNone(stopped)
        self.assertIn("Permission denied", report.text())
        self.assertIn(".claude", report.text())

    def test_unticked_optional_steps_run_no_commands(self):
        self.fresh()
        runner = FaultyRunner(self.home)
        profile = self.full_profile()
        profile.skipped_steps = ["plugins", "logins", "gh"]
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in profile.layers]])
        results = Installer(self.environment(), runner, AnswersPrompter({}), self.ledger).install(profile, stack)
        statuses = {step.key: result.status for step, result in results}
        self.assertEqual(statuses["plugins"], Status.SKIPPED_BY_CHOICE)
        self.assertEqual(statuses["logins"], Status.SKIPPED_BY_CHOICE)
        self.assertFalse(runner.ran("plugin"))
        self.assertEqual(Report(results, Path("setup.log")).exit_code, EXIT_DONE)

    def test_logins_come_last_and_a_later_one_leaves_a_hint(self):
        self.fresh()
        runner = FaultyRunner(self.home)
        environment = self.environment()
        environment.claude = dataclasses.replace(environment.claude, logged_in=False)
        profile = self.profile(["claude"], workplace=False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        prompter = RecordingAnswers({"login:claude": "later"})
        results = Installer(environment, runner, prompter, self.ledger).install(profile, stack)
        logins = dict((step.key, result) for step, result in results)["logins"]
        self.assertEqual(logins.status, Status.SKIPPED_BY_CHOICE)
        self.assertIn("claude auth login", logins.hint)
        self.assertEqual([step.key for step, _ in results][-2:], ["logins", "github_mcp"])
        self.assertIn("login:claude", prompter.asked)


class InterruptedLoginQuestion(AnswersPrompter):
    def choose(self, key, question, options, default):
        if key == "login:claude":
            raise KeyboardInterrupt
        return super().choose(key, question, options, default)


class PartialStepTest(ResilienceBase):
    def stack(self, profile):
        return LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in profile.layers]])

    def test_a_step_that_fails_halfway_reports_what_it_did(self):
        self.fresh()
        runner = FaultyRunner(self.home)
        runner.fail_on = ("mcp", "add", "playwright")
        _results, stopped, report = self.run_setup(runner)
        self.assertEqual(stopped.step.key, "mcp")
        mcp = dict((step.key, result) for step, result in stopped.results)["mcp"]
        self.assertIn("claude: MCP context7 добавлен", mcp.changes)
        self.assertIn("MCP", report.changed())

    def test_a_retried_step_keeps_the_changes_of_its_failed_attempt(self):
        self.fresh()
        runner = FaultyRunner(self.home)
        runner.fail_on = ("mcp", "add", "playwright")
        profile = self.full_profile()
        prompter = AnswersPrompter({"failure:mcp": "retry"})
        results = Installer(self.environment(), runner, prompter, self.ledger).install(profile, self.stack(profile))
        mcp = dict((step.key, result) for step, result in results)["mcp"]
        self.assertEqual(mcp.status, Status.DONE)
        self.assertIn("claude: MCP context7 добавлен", mcp.changes)

    def test_ctrl_c_on_a_sign_in_question_skips_only_that_sign_in(self):
        self.fresh()
        environment = self.environment()
        environment.claude = dataclasses.replace(environment.claude, logged_in=False)
        profile = self.profile(["claude"], workplace=False)
        results = Installer(environment, FaultyRunner(self.home), InterruptedLoginQuestion({}), self.ledger).install(profile, self.stack(profile))
        statuses = {step.key: result.status for step, result in results}
        self.assertEqual(statuses["logins"], Status.SKIPPED_BY_CHOICE)
        self.assertNotEqual(statuses["github_mcp"], Status.NOT_RUN)

    def test_a_codex_config_that_does_not_parse_is_left_as_it_was(self):
        self.fresh()
        config = self.home / ".codex" / "config.toml"
        config.parent.mkdir(parents=True)
        broken = "[mcp_servers.x\nurl = 1\n"
        config.write_text(broken, encoding="utf-8")
        runner = FaultyRunner(self.home)
        original = runner.probe

        def probe(argv, timeout=30, **_options):
            if argv[1:4] == ["mcp", "list", "--json"]:
                return mock.Mock(returncode=1, stdout="", stderr="config.toml: invalid")
            return original(argv, timeout)

        runner.probe = probe
        _results, stopped, report = self.run_setup(runner)
        self.assertEqual(stopped.step.key, "mcp")
        self.assertIn("config.toml", report.text())
        self.assertIn("TOML", report.text())
        self.assertEqual(config.read_text(encoding="utf-8"), broken)


class SecondReviewTest(ResilienceBase):
    def stack(self, profile):
        return LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in profile.layers]])

    def results(self, profile, environment=None, prompter=None, runner=None, **options):
        runner = runner or FaultyRunner(self.home)
        installer = Installer(environment or self.environment(), runner, prompter or AnswersPrompter({}), self.ledger)
        return {step.key: result for step, result in installer.install(profile, self.stack(profile), **options)}, runner

    def test_without_a_person_no_sign_in_starts_unasked(self):
        self.fresh()
        environment = self.environment()
        environment.claude = dataclasses.replace(environment.claude, logged_in=False)
        results, runner = self.results(self.profile(["claude"], workplace=False), environment)
        self.assertEqual(results["logins"].status, Status.SKIPPED_BY_CHOICE)
        self.assertFalse(runner.ran("auth", "login"))

    def test_a_second_run_says_unchanged_and_the_first_one_names_statem(self):
        self.fresh()
        profile = self.profile(["claude"], workplace=False)
        first, runner = self.results(profile)
        self.assertTrue(any("StateM скачан" in change for change in first["statem"].changes), first["statem"])
        second, _runner = self.results(profile, runner=runner)
        self.assertEqual((second["hook_python"].status, second["hook_python"].summary), (Status.UNCHANGED, "уже есть"))

    def test_plugins_are_removed_after_claude_is_dropped_even_when_the_step_was_unticked(self):
        self.fresh()
        profile = self.profile(["claude", "codex"], workplace=False)
        _first, runner = self.results(profile)
        self.assertTrue(self.ledger.plugins)
        profile = self.profile(["codex"], workplace=False)
        profile.skipped_steps = ["plugins"]
        results, runner = self.results(profile, runner=runner)
        self.assertNotEqual(results["plugins"].status, Status.SKIPPED_BY_CHOICE)
        self.assertEqual(self.ledger.plugins, [])

    def test_the_main_part_is_reported_before_the_sign_ins(self):
        self.fresh()
        environment = self.environment()
        environment.claude = dataclasses.replace(environment.claude, logged_in=False)
        prompter = RecordingAnswers({"login:claude": "later"})
        seen = []
        self.results(self.profile(["claude"], workplace=False), environment, prompter,
                     between=lambda results: seen.append(([step.key for step, _ in results], list(prompter.asked))))
        keys, asked_before = seen[0]
        self.assertNotIn("logins", keys)
        self.assertNotIn("login:claude", asked_before)
        self.assertIn("login:claude", prompter.asked)


class ThirdReviewTest(ResilienceBase):
    def test_a_codex_table_already_in_config_toml_is_found_not_added(self):
        self.fresh()
        config = self.home / ".codex" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text('[mcp_servers.context7]\nurl = "https://mcp.context7.com/mcp"\n', encoding="utf-8")
        runner = FaultyRunner(self.home)
        original = runner.probe

        def probe(argv, timeout=30, **_options):
            if argv[1:4] == ["mcp", "list", "--json"]:
                return mock.Mock(returncode=1, stdout="", stderr="busy")
            return original(argv, timeout)

        runner.probe = probe
        profile = self.profile(["codex"], workplace=False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        results = Installer(self.environment(), runner, AnswersPrompter({}), self.ledger).install(profile, stack)
        mcp = dict((step.key, result) for step, result in results)["mcp"]
        self.assertNotIn("codex: MCP context7 добавлен", mcp.changes)
        self.assertIn("context7", self.ledger.mcp_adopted.get("codex", []))
        self.assertEqual(config.read_text(encoding="utf-8").count("[mcp_servers.context7]"), 1)


class FourthReviewTest(ResilienceBase):
    def test_a_failed_sign_in_does_not_cancel_the_next_one(self):
        self.fresh()
        environment = self.environment()
        environment.claude = dataclasses.replace(environment.claude, logged_in=False)
        environment.codex = dataclasses.replace(environment.codex, logged_in=False)
        runner = FaultyRunner(self.home)
        runner.fail_on = ("auth", "login")
        prompter = RecordingAnswers({"login": "login"})
        profile = self.profile(["claude", "codex"], workplace=False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        results = dict((step.key, result) for step, result in
                       Installer(environment, runner, prompter, self.ledger).install(profile, stack))
        self.assertIn("login:codex", prompter.asked)
        self.assertEqual(results["logins"].status, Status.SKIPPED_AFTER_FAILURE)
        self.assertIn("codex login", results["logins"].hint)


class GithubReleaseTest(ResilienceBase):
    def test_a_release_download_without_files_is_skipped_with_a_reason(self):
        self.fresh()
        with mock.patch("ml_setup.toolchain.shutil.which", lambda name, path=None: None):
            results, stopped, report = self.run_setup(FaultyRunner(self.home))
        self.assertIsNone(stopped)
        self.assertEqual({step.key: result.status for step, result in results}["github_mcp"], Status.SKIPPED_AFTER_FAILURE)
        self.assertIn("контрольные суммы", report.text())


class OwnRulesBase(ResilienceBase):
    def install_claude(self, runner=None):
        profile = self.profile(["claude"], workplace=False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        installer = Installer(self.environment(), runner or FaultyRunner(self.home), AnswersPrompter({}), self.ledger)
        installer.install(profile, stack)
        return installer


class OwnRulesTest(OwnRulesBase):
    def test_an_older_bak_is_kept_and_the_report_says_how_to_restore(self):
        self.fresh()
        (self.home / ".claude" / "CLAUDE.md.bak").write_text("an older backup", encoding="utf-8")
        installer = self.install_claude()
        self.assertEqual((self.home / ".claude" / "CLAUDE.md.bak").read_text(encoding="utf-8"), "an older backup")
        self.assertEqual((self.home / ".claude" / "CLAUDE.md.bak.2").read_text(encoding="utf-8"), FOREIGN_RULES)
        self.assertTrue(any("CLAUDE.md.bak.2" in warning and "uninstall" in warning for warning in installer.warnings))

    def test_text_added_after_the_setup_is_not_overwritten_by_the_bak_on_uninstall(self):
        self.fresh()
        self.install_claude()
        rules = self.home / ".claude" / "CLAUDE.md"
        rules.write_text(rules.read_text(encoding="utf-8") + "\nmy new note\n", encoding="utf-8")
        installer = Installer(self.environment(), FaultyRunner(self.home), AnswersPrompter({}), self.ledger)
        installer.uninstall()
        self.assertIn("my new note", rules.read_text(encoding="utf-8"))
        self.assertTrue((self.home / ".claude" / "CLAUDE.md.bak").is_file())
        self.assertTrue(any("CLAUDE.md.bak" in warning for warning in installer.warnings))


class OwnRulesMigrationTest(OwnRulesBase):
    def test_an_older_install_with_the_block_on_top_moves_the_persons_text_to_bak(self):
        self.fresh()
        rules = self.home / ".claude" / "CLAUDE.md"
        rules.write_text(f"{BLOCK_START}\nold setup rules\n{BLOCK_END}\n" + FOREIGN_RULES, encoding="utf-8")
        self.ledger.blocks[str(rules)] = {"created": False, "wrapped": None, "digest": None}
        self.install_claude()
        self.assertEqual((self.home / ".claude" / "CLAUDE.md.bak").read_text(encoding="utf-8").strip(), FOREIGN_RULES.strip())
        self.assertNotIn("Their rules", rules.read_text(encoding="utf-8"))
        self.assertEqual(json.loads((self.layout.config_dir / "ledger.json").read_text(encoding="utf-8"))["blocks"][str(rules)]["backup"],
                         str(self.home / ".claude" / "CLAUDE.md.bak"), "the ledger on disk knows the .bak right after the step")

    def test_an_identical_bak_of_the_person_is_not_taken_over(self):
        self.fresh()
        (self.home / ".claude" / "CLAUDE.md.bak").write_text(FOREIGN_RULES, encoding="utf-8")
        self.install_claude()
        Installer(self.environment(), FaultyRunner(self.home), AnswersPrompter({}), self.ledger).uninstall()
        self.assertEqual((self.home / ".claude" / "CLAUDE.md.bak").read_text(encoding="utf-8"), FOREIGN_RULES)
        self.assertFalse((self.home / ".claude" / "CLAUDE.md.bak.2").exists())


class OwnRulesSecondReviewTest(ResilienceBase):
    def install_claude(self, answers=None):
        profile = self.profile(["claude"], workplace=False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        installer = Installer(self.environment(), FaultyRunner(self.home), AnswersPrompter(answers or {}), self.ledger)
        installer.install(profile, stack)
        return installer

    def uninstall(self):
        installer = Installer(self.environment(), FaultyRunner(self.home), AnswersPrompter({}), self.ledger)
        installer.uninstall()
        return installer

    def test_the_restore_hint_is_a_command_that_works_when_pasted(self):
        self.fresh()
        installer = self.install_claude()
        hint = next(warning for warning in installer.warnings if ".bak" in warning)
        command = hint.split("Вручную: ", 1)[1].split(" (тогда", 1)[0]
        self.assertNotIn('"~', command)
        source, target = shlex.split(command)[1:]
        self.assertEqual(Path(source), self.home / ".claude" / "CLAUDE.md.bak")
        self.assertEqual(Path(target), self.home / ".claude" / "CLAUDE.md")

    def test_uninstall_gives_the_file_back_when_it_was_deleted(self):
        self.fresh()
        self.install_claude()
        (self.home / ".claude" / "CLAUDE.md").unlink()
        self.uninstall()
        self.assertEqual((self.home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"), FOREIGN_RULES)

    def test_a_bak_moved_back_by_hand_is_taken_again_on_the_next_run(self):
        self.fresh()
        self.install_claude()
        rules, backup = self.home / ".claude" / "CLAUDE.md", self.home / ".claude" / "CLAUDE.md.bak"
        backup.replace(rules)
        self.install_claude()
        self.assertEqual(backup.read_text(encoding="utf-8"), FOREIGN_RULES)
        self.assertNotIn("Their rules", rules.read_text(encoding="utf-8"))

    def test_an_edited_block_of_an_older_install_is_asked_about_before_moving_to_bak(self):
        self.fresh()
        rules = self.home / ".claude" / "CLAUDE.md"
        rules.write_text(f"{BLOCK_START}\nmy edit of the setup rules\n{BLOCK_END}\n" + FOREIGN_RULES, encoding="utf-8")
        self.ledger.blocks[str(rules)] = {"created": False, "wrapped": None, "digest": "0" * 64}
        self.install_claude({"conflict": "keep"})
        self.assertIn("my edit of the setup rules", rules.read_text(encoding="utf-8"))
        self.assertFalse((self.home / ".claude" / "CLAUDE.md.bak").exists())


class OwnRulesThirdReviewTest(ResilienceBase):
    def test_a_block_removed_on_an_older_install_is_asked_about_and_kept_out(self):
        self.fresh()
        rules = self.home / ".claude" / "CLAUDE.md"
        self.ledger.blocks[str(rules)] = {"created": False, "wrapped": None, "digest": None}
        profile = self.profile(["claude"], workplace=False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        prompter = RecordingAnswers({"conflict": "keep"})
        Installer(self.environment(), FaultyRunner(self.home), prompter, self.ledger).install(profile, stack)
        self.assertIn("conflict:rules:claude", prompter.asked)
        self.assertEqual(rules.read_text(encoding="utf-8"), FOREIGN_RULES)
        self.assertFalse((self.home / ".claude" / "CLAUDE.md.bak").exists())

    def test_the_powershell_restore_command_quotes_an_apostrophe(self):
        self.fresh()
        installer = Installer(self.environment(), FaultyRunner(self.home), AnswersPrompter({}), self.ledger)
        installer.layout = OsLayout(self.home, "win32")
        command = installer._restore_command(Path("C:/Users/O'Brien/.claude/CLAUDE.md.bak"), Path("C:/Users/O'Brien/.claude/CLAUDE.md"))
        self.assertIn("O''Brien", command)
        self.assertNotIn("O'Brien", command.replace("O''Brien", ""))


class OwnRulesFourthReviewTest(ResilienceBase):
    def install_claude(self, prompter=None):
        profile = self.profile(["claude"], workplace=False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        Installer(self.environment(), FaultyRunner(self.home), prompter or AnswersPrompter({}), self.ledger).install(profile, stack)

    def test_a_move_to_bak_cut_short_is_finished_without_a_question(self):
        self.fresh()
        rules, backup = self.home / ".claude" / "CLAUDE.md", self.home / ".claude" / "CLAUDE.md.bak"
        backup.write_text(FOREIGN_RULES, encoding="utf-8")
        self.ledger.blocks[str(rules)] = {"created": False, "wrapped": None, "backup": str(backup), "digest": None}
        prompter = RecordingAnswers({})
        self.install_claude(prompter)
        self.assertNotIn("conflict:rules:claude", prompter.asked)
        self.assertFalse((self.home / ".claude" / "CLAUDE.md.bak.2").exists())
        self.assertTrue(rules.read_text(encoding="utf-8").startswith(BLOCK_START))
        self.assertEqual(self.ledger.blocks[str(rules)]["backup"], str(backup))

    def test_keeping_a_removed_block_out_keeps_the_bak_on_record(self):
        self.fresh()
        self.install_claude()
        rules, backup = self.home / ".claude" / "CLAUDE.md", self.home / ".claude" / "CLAUDE.md.bak"
        rules.write_text("my own rules now\n", encoding="utf-8")
        self.install_claude(AnswersPrompter({"conflict": "keep"}))
        self.assertEqual(self.ledger.blocks[str(rules)]["backup"], str(backup))


class OwnRulesFifthReviewTest(ResilienceBase):
    def install_claude(self, continues=False):
        profile = self.profile(["claude"], workplace=False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        installer = Installer(self.environment(), FaultyRunner(self.home), AnswersPrompter({}), self.ledger)
        installer.continues_unfinished_run = continues
        installer.install(profile, stack)
        return installer

    def test_the_bak_is_a_byte_copy(self):
        self.fresh()
        rules = self.home / ".claude" / "CLAUDE.md"
        rules.write_bytes(b"line one\r\nline two\r\n")
        self.install_claude()
        self.assertEqual((self.home / ".claude" / "CLAUDE.md.bak").read_bytes(), b"line one\r\nline two\r\n")

    def test_a_run_continuing_an_unfinished_one_says_again_where_the_bak_is(self):
        self.fresh()
        self.install_claude()
        self.assertFalse(any(".bak" in warning for warning in self.install_claude().warnings))
        self.assertTrue(any(".bak" in warning for warning in self.install_claude(continues=True).warnings))


class DoctorTest(HermeticTest):
    """After the first install that gets through, the wizard opens claude "/doctor" in a terminal, or says to."""

    ANSWERS = {"agents": ["claude"], "name": "Ann", "personal_email": "a@example.org", "github": "skip"}

    def run_cli(self, home: Path, terminal: bool = False, environment=None, key: bool = True) -> tuple[int, FaultyRunner, str]:
        from ml_setup import cli
        answers_file = home / "answers.json"
        answers_file.write_text(json.dumps(self.ANSWERS), encoding="utf-8")
        environment = environment or InstallerBase.environment(mock.Mock(layout=OsLayout(home, "linux")))
        runner = FaultyRunner(home)
        shown = []
        self.sessions, self.finales = [], []
        sessions, finales = self.sessions, self.finales

        class Finale:  # the finale under the report: a key pressed (True) or Ctrl+C (False)
            def __init__(self, animation):
                finales.append(animation)

            def run(self):
                return key

        class Session:
            def __init__(self, argv, **kwargs):
                sessions.append(list(argv))
                self.cwd = kwargs.get("cwd")
                assert self.cwd == home, self.cwd

            def wait(self):
                return 0
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(home / ".config"), "CODEX_HOME": str(home / ".codex")}), \
                mock.patch.object(cli.OsLayout, "current", return_value=OsLayout(home, "linux")), \
                mock.patch.object(cli.Environment, "detect", return_value=environment), \
                mock.patch.object(cli, "CommandRunner", lambda dry_run=False: runner), \
                mock.patch.object(cli.SetupCommand, "_terminal", lambda self: terminal), \
                mock.patch.object(cli.subprocess, "Popen", Session), \
                mock.patch.object(cli, "Finale", Finale), \
                mock.patch("ml_setup.toolchain.shutil.which",
                           lambda name, path=None: "/usr/bin/github-mcp-server" if name == "github-mcp-server" else None), \
                mock.patch("builtins.print", lambda *args, **kwargs: shown.append(" ".join(map(str, args)))):
            code = cli.main(["install", "--answers", str(answers_file), "--yes"])
        return code, runner, "\n".join(shown)

    def doctor_runs(self, runner: FaultyRunner) -> int:
        return sum(1 for argv in self.sessions if argv[1:] == ["/doctor"])

    def test_the_first_install_opens_doctor_in_a_terminal_and_a_rerun_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            code, runner, output = self.run_cli(home, terminal=True)
            self.assertEqual(code, EXIT_DONE)
            self.assertEqual(self.doctor_runs(runner), 1)
            self.assertIn("После нажатия клавиши откроется Claude Code с /doctor", output)
            code, runner, output = self.run_cli(home, terminal=True)
            self.assertEqual(self.doctor_runs(runner), 0)
            self.assertNotIn("/doctor", output)
            self.assertEqual([argv[1:] for argv in self.sessions], [[]], "a rerun opens the agent without /doctor")

    def test_ctrl_c_in_the_finale_opens_no_agent(self):
        with tempfile.TemporaryDirectory() as directory:
            code, _runner, _output = self.run_cli(Path(directory), terminal=True, key=False)
            self.assertEqual(code, EXIT_DONE)
            self.assertEqual((len(self.finales), self.sessions), (1, []))

    def test_without_a_terminal_there_is_no_finale(self):
        with tempfile.TemporaryDirectory() as directory:
            self.run_cli(Path(directory), terminal=False)
            self.assertEqual((self.finales, self.sessions), ([], []))

    def test_codex_opens_when_claude_cannot(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            environment = InstallerBase.environment(mock.Mock(layout=OsLayout(home, "linux")))
            environment.claude = dataclasses.replace(environment.claude, logged_in=False)
            previous = self.ANSWERS
            self.ANSWERS = {**previous, "agents": ["claude", "codex"]}
            try:
                self.run_cli(home, terminal=True, environment=environment)
            finally:
                self.ANSWERS = previous
            self.assertEqual([Path(argv[0]).name for argv in self.sessions], ["codex"])
            self.assertEqual(self.sessions[0][1:], [])

    def test_doctor_does_not_come_back_after_a_stopped_update(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.run_cli(home, terminal=True)
            config = home / ".config" / "ml-setup"
            ledger = json.loads((config / "ledger.json").read_text(encoding="utf-8"))
            ledger["last_run"] = {"status": "stopped", "step": "MCP"}
            (config / "ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
            self.run_cli(home, terminal=True)
            self.assertEqual(self.doctor_runs(None), 0)

    def test_only_a_person_at_a_terminal_gets_the_session(self):
        from ml_setup import cli
        from ml_setup.prompter import ConsolePrompter
        command = cli.SetupCommand.__new__(cli.SetupCommand)
        for prompter, yes, tty, expected in ((ConsolePrompter(), False, True, True), (ConsolePrompter(), True, True, False),
                                             (ConsolePrompter(), False, False, False), (AnswersPrompter({}), False, True, False)):
            with self.subTest(prompter=type(prompter).__name__, yes=yes, tty=tty):
                command.prompter, command.options = prompter, mock.Mock(yes=yes)
                with mock.patch.object(cli.sys.stdin, "isatty", return_value=tty), \
                        mock.patch.object(cli.sys.stdout, "isatty", return_value=True):
                    self.assertEqual(command._terminal(), expected)
        # Output to a file or a pipe: no finale there, even with a terminal on stdin.
        command.prompter, command.options = ConsolePrompter(), mock.Mock(yes=False)
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=True), \
                mock.patch.object(cli.sys.stdout, "isatty", return_value=False):
            self.assertFalse(command._terminal())

    def test_without_a_claude_sign_in_the_report_asks_for_doctor(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            signed_out = InstallerBase.environment(mock.Mock(layout=OsLayout(home, "linux")))
            signed_out.claude = dataclasses.replace(signed_out.claude, logged_in=False)
            with mock.patch("ml_setup.cli.Environment.detect", return_value=signed_out):
                code, runner, output = self.run_cli(home, terminal=True, environment=signed_out)
            self.assertEqual(self.doctor_runs(runner), 0)
            self.assertIn("Запусти Claude Code и набери /doctor", output)

    def test_the_log_file_is_closed_when_the_setup_ends(self):
        """Windows keeps an open file locked: a log left open breaks moving or removing the configuration folder."""
        from ml_setup import cli
        with tempfile.TemporaryDirectory() as directory:
            self.run_cli(Path(directory))
            self.assertEqual([handler for handler in cli.log.handlers if isinstance(handler, logging.FileHandler)], [])
            self.assertIn("INFO", (Path(directory) / ".config" / "ml-setup" / "setup.log").read_text(encoding="utf-8"))

    def test_a_new_log_closes_the_previous_one(self):
        from ml_setup import cli
        with tempfile.TemporaryDirectory() as directory:
            layout = OsLayout(Path(directory), "linux")
            cli.configure_logging(layout, verbose=False, dry_run=False)
            first = next(handler for handler in cli.log.handlers if isinstance(handler, logging.FileHandler))
            cli.configure_logging(layout, verbose=False, dry_run=False)
            self.assertIsNone(first.stream)
            cli.close_logging()

    def test_without_a_terminal_the_report_asks_for_doctor(self):
        with tempfile.TemporaryDirectory() as directory:
            code, runner, output = self.run_cli(Path(directory))
            self.assertEqual(self.doctor_runs(runner), 0)
            self.assertIn("Запусти Claude Code и набери /doctor", output)

    def test_an_install_that_continues_a_stopped_one_gets_doctor_and_an_older_install_does_not(self):
        for ledger, expected in (({"last_run": {"status": "stopped", "step": "MCP"}}, 1),
                                 ("older install", 0)):
            with self.subTest(ledger=ledger), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                config = home / ".config" / "ml-setup"
                config.mkdir(parents=True)
                if ledger == "older install":
                    ledger = {"files": {str(home / ".claude" / "phases" / "plan.md"): "0" * 64}}
                (config / "ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
                (config / "profile.json").write_text(json.dumps(self.ANSWERS), encoding="utf-8")
                _code, runner, _output = self.run_cli(home, terminal=True)
                self.assertEqual(self.doctor_runs(runner), expected)


class ClosedInputTest(HermeticTest):
    def test_a_question_without_a_terminal_ends_with_a_message_not_a_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            environment = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                           "APPDATA": str(home / "AppData"), "CODEX_HOME": str(home / ".codex"), "PYTHONUTF8": "1"}
            result = subprocess.run([sys.executable, "-m", "ml_setup", "--dry-run"], cwd=REPOSITORY, env=environment,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(result.returncode, EXIT_STOPPED, result.stdout + result.stderr)
        self.assertIn("ввод закрыт", result.stderr)
        self.assertNotIn("Traceback", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
