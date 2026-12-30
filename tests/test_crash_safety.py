"""A run killed at any file write leaves the machine so that the next run, and uninstall, still end clean.

A closed terminal, a power cut or SIGKILL ends the process between two writes, or in the middle of one: nothing
after that point reaches the disk, not even `finally` blocks. The test kills a full install at every place in the
code that writes, in turn (the write itself left half done), then runs the setup again as a new process would (the
ledger read from disk) and expects the state of an install that never broke; then uninstall must leave what an
uninstall after a clean install leaves. The same for a killed uninstall. A place is a write with the calls that led
to it: one that writes many files, such as the copying of hooks, is killed at its first file and at its last one.
The first write after every external command is one more: the command changed the disk, the ledger may not know it.
What holds for each of the many files, its record in the ledger before it is written, is checked in one whole run.
"""

from __future__ import annotations

import builtins
import contextlib
import dataclasses
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))

from test_resilience import REPOSITORY, FaultyRunner, ResilienceBase  # noqa: E402

from ml_setup import cli  # noqa: E402
from ml_setup.installer import Installer  # noqa: E402
from ml_setup.layers import Layer, LayerStack  # noqa: E402
from ml_setup.steps import SetupStopped  # noqa: E402
from ml_setup.ledger import Ledger  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402

PACKAGE = str(Path(__file__).resolve().parent.parent / "ml_setup")


class Killed(BaseException):
    """The process is gone: no handler of the setup may catch it."""


class Kill:
    """Counts the file writes the setup makes and kills the run at write number `at` (None: never)."""

    PATH_WRITES = ("write_text", "write_bytes", "unlink", "replace", "rename", "chmod", "touch")
    MODULE_WRITES = ((os, ("replace", "rename", "remove", "unlink")),
                     (shutil, ("copy", "copy2", "copyfile", "copytree", "move", "rmtree")))

    def __init__(self, at: int | None = None, commands: list = ()):
        self.at, self.count, self.dead, self.writes, self.places = at, 0, False, [], []
        self.commands, self.ran, self.after_command = commands, 0, []  # the runner's list of what it was asked to run

    @staticmethod
    def by_setup() -> bool:
        caller = sys._getframe(2).f_code.co_filename
        return caller.startswith(PACKAGE)

    def made(self, write: str) -> None:
        """Counts a write of the setup, with the lines of the setup that led to it."""
        self.count += 1
        self.writes.append(write)
        if len(self.commands) != self.ran:
            self.ran = len(self.commands)
            self.after_command.append(self.count)
        place, frame = [], sys._getframe(2)
        while frame:
            if frame.f_code.co_filename.startswith(PACKAGE):
                place.append((frame.f_code.co_filename, frame.f_lineno))
            frame = frame.f_back
        self.places.append((write.partition(" ")[0], *place))

    def points(self) -> list[int]:
        """The writes to kill a run at: the first and the last one of each place, and the first after each command."""
        first = {place: at for at, place in reversed(list(enumerate(self.places, 1)))}
        last = {place: at for at, place in enumerate(self.places, 1)}
        return sorted({*first.values(), *last.values(), *self.after_command})

    def guard(self, name: str, real, halve=None):
        def write(*args, **kwargs):
            if not self.by_setup():
                return real(*args, **kwargs)
            if self.dead:
                return None
            self.made(f"{name} {args[0] if args else ''}")
            if self.count == self.at:
                self.dead = True
                if halve is not None:
                    halve(*args, **kwargs)
                raise Killed(name)
            return real(*args, **kwargs)
        return write

    @contextlib.contextmanager
    def active(self):
        def half_text(path, data, *args, **kwargs):
            real_text(path, data[: len(data) // 2], *args, **kwargs)

        def half_bytes(path, data):
            real_bytes(path, data[: len(data) // 2])

        def opened(file, mode="r", *args, **kwargs):
            if any(flag in mode for flag in "wax+") and self.by_setup():
                if self.dead:
                    return real_open(os.devnull, mode, *args, **kwargs)
                self.made(f"open {file}")
                if self.count == self.at:
                    self.dead = True
                    raise Killed("open")
            return real_open(file, mode, *args, **kwargs)

        real_text, real_bytes, real_open = Path.write_text, Path.write_bytes, builtins.open
        with contextlib.ExitStack() as stack:
            for name in self.PATH_WRITES:
                halve = {"write_text": half_text, "write_bytes": half_bytes}.get(name)
                stack.enter_context(mock.patch.object(Path, name, self.guard(f"Path.{name}", getattr(Path, name), halve)))
            for module, names in self.MODULE_WRITES:
                for name in names:
                    stack.enter_context(mock.patch.object(module, name, self.guard(f"{module.__name__}.{name}", getattr(module, name))))
            stack.enter_context(mock.patch.object(builtins, "open", opened))
            yield self


class KilledRunTest(ResilienceBase):
    def fresh(self) -> None:
        super().fresh()
        # A block another tool keeps in the file: it stays there, and uninstall brings the .bak back around it.
        rules = self.home / ".claude" / "CLAUDE.md"
        rules.write_text(rules.read_text(encoding="utf-8") + "\n<!-- tool:start -->\nThe tool's rules\n<!-- tool:end -->\n",
                         encoding="utf-8")

    def new_process(self) -> None:
        self.ledger = Ledger.load(self.layout.config_dir)

    def killed_install(self, runner, at: int | None) -> Kill:
        self.new_process()
        with Kill(at, runner.commands).active() as kill:
            try:
                self.run_setup(runner)
            except Killed:
                pass
        return kill

    def uninstall_from_disk(self, runner, at: int | None = None) -> Kill:
        self.new_process()
        with Kill(at, runner.commands).active() as kill:
            installer = Installer(self.environment(), runner, AnswersPrompter({}), self.ledger)
            try:
                try:
                    installer.uninstall()
                finally:
                    installer.journal.save()  # as the command line does (after a kill the save is a no-op too)
            except Killed:
                pass
        return kill

    def reference(self) -> tuple[dict, dict, list[int], list[int]]:
        self.fresh()
        runner = FaultyRunner(self.home)
        points = self.killed_install(runner, None).points()
        installed = self.state(runner)
        uninstall_points = self.uninstall_from_disk(runner).points()
        return installed, self.state(runner), points, uninstall_points

    def test_an_install_killed_at_any_write_is_repaired_by_the_next_run(self):
        installed, uninstalled, points, _ = self.reference()
        self.assertGreater(len(points), 20, "the setup should write in a fair number of places")
        for at in points:
            with self.subTest(write=at):
                self.fresh()
                runner = FaultyRunner(self.home)
                killed = self.killed_install(runner, at).writes[at - 1]
                _results, stopped, report = self.run_setup_from_disk(runner)
                self.assertIsNone(stopped, f"after a kill at {killed}:\n{report.text()}")
                self.assertEqual(self.state(runner), installed, f"rerun after a kill at {killed}")
                self.uninstall_from_disk(runner)
                self.assertEqual(self.state(runner), uninstalled, f"uninstall after a kill at {killed}")

    def test_every_file_is_on_record_on_disk_before_it_is_written(self):
        self.fresh()
        ledger, real, unrecorded = self.layout.config_dir / "ledger.json", os.replace, []

        def replace(source, target):
            if str(target) not in (json.loads(ledger.read_text(encoding="utf-8")).get("pending", []) if ledger.exists() else []):
                unrecorded.append(str(target))
            return real(source, target)

        with mock.patch.object(os, "replace", replace):
            self.run_setup(FaultyRunner(self.home))
        files = Ledger.load(self.layout.config_dir).files
        self.assertGreater(len(files), 40)
        self.assertEqual([name for name in unrecorded if name in files], [])

    def test_what_a_step_did_is_on_record_on_disk_when_the_step_is_over(self):
        self.fresh()
        steps = []

        def on_disk() -> dict:
            return dataclasses.asdict(Ledger.load(self.layout.config_dir))

        def installer_step(installer, key, action, **options):
            step = made(installer, key, action, **options)

            def run():
                result = step.run()
                steps.append((key, on_disk() == dataclasses.asdict(installer.ledger)))
                return result
            return dataclasses.replace(step, action=run)

        made = Installer._step
        with mock.patch.object(Installer, "_step", installer_step):
            self.run_setup(FaultyRunner(self.home))
        self.assertGreater(len(steps), 8)
        self.assertEqual([key for key, saved in steps if not saved], [])

    def test_an_install_killed_at_any_write_is_undone_by_uninstall(self):
        _, uninstalled, points, _ = self.reference()
        for at in points:
            with self.subTest(write=at):
                self.fresh()
                runner = FaultyRunner(self.home)
                before = self.state(runner)["files"]
                killed = self.killed_install(runner, at).writes[at - 1]
                self.uninstall_from_disk(runner)
                after = self.state(runner)["files"]
                # The person's files as they were; anything else only as an uninstall after a clean install leaves it.
                wrong = {name: "changed" for name in before if after.get(name) != before[name]}
                wrong.update({name: "left over" for name in after
                              if name not in before and after[name] != uninstalled["files"].get(name)})
                self.assertEqual(wrong, {}, f"uninstall right after a kill at {killed}")

    def updated(self, runner, at: int | None) -> Kill:
        """A second install whose rules differ (the address form changed), killed at write `at`."""
        self.new_process()
        profile = self.full_profile()
        profile.address_form = "male"
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in profile.layers]])
        with Kill(at).active() as kill:
            try:
                Installer(self.environment(), runner, AnswersPrompter({}), self.ledger).install(profile, stack)
            except (Killed, SetupStopped):
                pass
        return kill

    def test_an_update_of_the_rules_killed_midway_keeps_the_persons_later_text(self):
        def installed_with_a_note():
            self.fresh()
            runner = FaultyRunner(self.home)
            self.killed_install(runner, None)
            rules = self.home / ".claude" / "CLAUDE.md"
            rules.write_text(rules.read_text(encoding="utf-8") + "\nmy later note\n", encoding="utf-8")
            return runner, rules

        runner, _rules = installed_with_a_note()
        writes = self.updated(runner, None).writes
        points = [at for at, write in enumerate(writes, 1) if "CLAUDE.md" in write]
        self.assertTrue(points)
        for at in points:
            with self.subTest(write=at):
                runner, rules = installed_with_a_note()
                self.updated(runner, at)
                self.updated(runner, None)
                self.assertIn("my later note", rules.read_text(encoding="utf-8"), f"after a kill at {writes[at - 1]}")

    def test_an_uninstall_killed_at_any_write_is_finished_by_the_next_one(self):
        _, uninstalled, _, points = self.reference()
        self.assertGreater(len(points), 5)
        for at in points:
            with self.subTest(write=at):
                self.fresh()
                runner = FaultyRunner(self.home)
                self.killed_install(runner, None)
                killed = self.uninstall_from_disk(runner, at).writes[at - 1]
                self.uninstall_from_disk(runner)
                self.assertEqual(self.state(runner), uninstalled, f"uninstall again after a kill at {killed}")

    def run_setup_from_disk(self, runner):
        self.new_process()
        return self.run_setup(runner)


class KilledCommandTest(ResilienceBase):
    """The command line killed at a write: `mode` must not switch an install the package on record is not of."""

    def installed(self) -> None:
        self.fresh()
        self.runner = FaultyRunner(self.home)
        self.old = self.profile(["claude"], workplace=False)
        self.install(self.old)
        self.old.save(self.layout.config_dir)
        self.ledger.save(self.layout.config_dir)
        self.assertTrue(Ledger.load(self.layout.config_dir).package)

    def command(self, *arguments: str, at: int | None = None) -> tuple[int | None, Kill]:
        """The exit code (None: killed) of one command line, started as a new process."""
        code = None
        with mock.patch.object(cli.OsLayout, "current", return_value=self.layout), \
                mock.patch.object(cli.Environment, "detect", return_value=self.environment()), \
                mock.patch.object(cli, "CommandRunner", return_value=self.runner), \
                mock.patch.object(cli.Wizard, "build", lambda wizard, *_: dataclasses.replace(self.old, address_form="male")), \
                mock.patch("builtins.print"), Kill(at).active() as kill, contextlib.suppress(Killed):
            code = cli.main(list(arguments))
        cli.close_logging()
        return code, kill

    def mode_after(self, *arguments: str, at: int) -> tuple[int | None, str]:
        """`mode native` after the command was killed at write `at`: its exit code and the write."""
        self.installed()
        killed = self.command(*arguments, at=at)[1].writes[at - 1]
        return self.command("mode", "native")[0], killed

    def test_an_install_killed_before_its_first_step_leaves_no_new_answers_to_switch(self):
        arguments = ("install", "--yes", "--answers", str(REPOSITORY / "tests" / "ci-answers.json"))
        self.installed()
        writes = self.command(*arguments)[1].writes
        steps = next(at for at, write in enumerate(writes) if "/.claude/" in write.replace("\\", "/"))
        self.assertGreater(steps, 3, writes[:10])
        refused = 0
        for at in range(1, steps + 1):
            with self.subTest(write=at):
                code, killed = self.mode_after(*arguments, at=at)
                answers = Profile.load(self.layout.config_dir).address_form
                refused += code == 1
                # Up to the first save nothing has changed on disk: the switch works with the old answers.
                self.assertTrue(code == 1 or answers == self.old.address_form, f"new answers switched after a kill at {killed}")
        self.assertGreater(refused, 1)

    def test_an_uninstall_killed_after_it_removed_something_leaves_nothing_to_switch(self):
        self.installed()
        writes = self.command("uninstall", "--yes")[1].writes
        self.assertGreater(len(writes), 20)
        refused = 0
        for at in range(1, len(writes) + 1):
            with self.subTest(write=at):
                self.installed()
                before = self.files()
                killed = self.command("uninstall", "--yes", at=at)[1].writes[at - 1]
                whole = self.files() == before
                code = self.command("mode", "native")[0]
                refused += code == 1
                self.assertTrue(code == 1 or whole, f"switched after a kill at {killed}")
        self.assertGreater(refused, 1)

    def test_a_switch_killed_after_the_new_answers_is_reported_as_unfinished(self):
        self.installed()
        writes = self.command("mode", "native")[1].writes
        answers = max(at for at, write in enumerate(writes, 1) if Profile.FILE in write)
        self.installed()
        self.command("mode", "native", at=answers + 1)
        self.assertEqual(Profile.load(self.layout.config_dir).mode, "native")
        self.assertEqual(self.command("status")[0], cli.EXIT_STOPPED)
        self.assertEqual((self.command("mode", "native")[0], self.command("status")[0]), (0, 0))

    def files(self) -> dict[str, bytes]:
        return {str(path): path.read_bytes() for path in (self.home / ".claude").rglob("*")
                if path.is_file() and path.suffix != ".part"}


if __name__ == "__main__":
    unittest.main()
