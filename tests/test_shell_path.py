"""A new terminal finds the programs of the setup: real shells with profiles in a temporary home."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from ml_setup import shell_path  # noqa: E402
from ml_setup.detect import Environment  # noqa: E402
from ml_setup.ledger import Journal, Ledger  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.runner import CommandRunner  # noqa: E402
from ml_setup.shell_path import START, ShellPath  # noqa: E402
from test_support import HermeticTest  # noqa: E402

PROGRAMS = ["ml-one", "ml-two"]
CASES = [(shell, system, profile) for shell, system, profile in (
    ("/bin/zsh", "darwin", ".zshrc"), ("/bin/zsh", "linux", ".zshrc"), ("/bin/bash", "darwin", ".bash_profile"),
    ("/bin/sh", "linux", ".profile")) if Path(shell).is_file()]


@unittest.skipIf(os.name == "nt", "a shell profile is a matter of macOS and Linux")
class ShellPathTest(HermeticTest):
    def setUp(self):
        self.folder = self.test_home / "it's a $folder"
        self.folder.mkdir()
        for name in PROGRAMS:
            (self.folder / name).write_text("#!/bin/sh\n")
            (self.folder / name).chmod(0o755)
        self.use("/bin/sh", "linux")

    def use(self, shell: str, system: str) -> None:
        patcher = mock.patch.dict(os.environ, {"SHELL": shell})
        patcher.start()
        os.environ.pop("ZDOTDIR", None)
        self.addCleanup(patcher.stop)
        self.system, self.ledger = system, Ledger()
        self.config = self.test_home / "config"

    def run_step(self, dry_run: bool = False) -> ShellPath:
        environment = Environment(OsLayout(self.test_home, self.system), tools={name: str(self.folder / name) for name in [*PROGRAMS, "brew"]})
        step = ShellPath(environment, CommandRunner(dry_run=dry_run), self.ledger, Journal(self.ledger, self.config, dry_run))
        self.line = step.apply(PROGRAMS)
        return step

    def remove(self) -> ShellPath:
        step = ShellPath(Environment(OsLayout(self.test_home, self.system)), CommandRunner(), self.ledger,
                         Journal(self.ledger, self.config, False))
        step.remove()
        return step

    def test_each_shell_finds_the_programs_and_gets_its_profile_back(self):
        for shell, system, name in CASES:
            for before in (None, b"", b"# mine\n", b"# mine, no newline at the end", b"\xff\r\n"):
                with self.subTest(shell=shell, system=system, before=before):
                    self.use(shell, system)
                    profile = self.test_home / name
                    profile.unlink(missing_ok=True)
                    if before is not None:
                        profile.write_bytes(before)
                    step = self.run_step()
                    self.assertEqual((len(step.changes), step.warnings), (1, []))
                    self.assertTrue(profile.read_bytes().startswith(before or b""))
                    written = profile.read_bytes()
                    again = self.run_step()
                    self.assertEqual((again.changes, again.warnings, profile.read_bytes()), ([], [], written))
                    self.assertEqual(self.remove().warnings, [])
                    self.assertEqual(profile.read_bytes() if profile.exists() else None, before)
                    self.assertEqual(self.ledger.shell_profiles, {})

    def test_a_linux_bash_finds_them_with_and_without_a_login(self):
        sourcing = ".bashrc is read: . ~/.bashrc"
        for login, changes in ((None, 2), ("# no .bashrc here\n", 2), (f"# {sourcing}\n. ~/.bashrc\n", 1)):
            for dry_run in (True, False):
                with self.subTest(login=login, dry_run=dry_run):
                    self.use("/bin/bash", "linux")
                    for name in (".bashrc", ".bash_profile"):
                        (self.test_home / name).unlink(missing_ok=True)
                    if login:
                        (self.test_home / ".bash_profile").write_text(login)
                    step = self.run_step(dry_run)
                    self.assertEqual((len(step.changes), step.warnings), (changes, []))
                    if not dry_run:
                        self.assertEqual(self.run_step().changes, [])
                        self.remove()
                        self.assertFalse((self.test_home / ".bashrc").exists())
                        left = self.test_home / ".bash_profile"
                        self.assertEqual(left.read_text() if left.exists() else None, login)

    def test_a_program_of_the_persons_that_one_start_finds_needs_no_warning(self):
        self.use("/bin/bash", "linux")
        folder = self.test_home / "volta"
        folder.mkdir()
        (self.folder / "ml-one").rename(folder / "ml-one")
        environment = Environment(OsLayout(self.test_home, "linux"), tools={"ml-one": str(folder / "ml-one")})
        for name in (".bash_profile", ".bashrc"):
            with self.subTest(profile=name):
                for other in (".bash_profile", ".bashrc"):
                    (self.test_home / other).write_text('PATH="$HOME/volta:$PATH"\n' if other == name else "")
                step = ShellPath(environment, CommandRunner(), self.ledger, Journal(self.ledger, self.config, False))
                step.apply(["ml-one"])
                self.assertEqual((step.changes, step.warnings), ([], []))

    def test_the_lines_of_another_machine_stay_in_a_shared_profile(self):
        profile = self.test_home / ".profile"
        shared = f"{START}\ncase of the other machine\n{shell_path.END}\n".replace("case of", ": of")
        profile.write_text(shared)
        self.assertEqual(self.run_step().warnings, [])
        self.assertIn(": of the other machine", profile.read_text())
        self.remove()
        self.assertEqual(profile.read_text(), shared)

    def test_the_command_of_the_setup_itself_is_found_too(self):
        wrapper = self.test_home / ".local" / "bin" / "statem"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text("#!/bin/sh\n")
        wrapper.chmod(0o755)
        step = ShellPath(Environment(OsLayout(self.test_home, "linux")), CommandRunner(), self.ledger, Journal(self.ledger, self.config, False))
        step.apply(["statem"])
        self.assertEqual((len(step.changes), step.warnings), (1, []))

    def test_the_folder_goes_to_the_end_of_path(self):
        self.run_step()
        found = subprocess.run(["/bin/sh", "-c", f'. "{self.test_home}/.profile"; echo "$PATH"'], env={"PATH": "/usr/bin:/bin"},
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(found.stdout.strip(), f"/usr/bin:/bin:{self.folder}")

    def test_a_shell_that_finds_everything_keeps_its_profile(self):
        profile = self.test_home / ".profile"
        profile.write_text(f'export PATH="{str(self.folder).replace("$", chr(92) + "$")}:$PATH"\n')
        before = profile.read_bytes()
        self.assertEqual((self.run_step().changes, profile.read_bytes()), ([], before))

    def test_a_block_the_person_deleted_is_not_put_back(self):
        self.run_step()
        (self.test_home / ".profile").write_text("# mine\n")
        step = self.run_step()
        self.assertEqual((step.changes, (self.test_home / ".profile").read_text()), ([], "# mine\n"))
        self.assertIn("export PATH", step.warnings[0])

    def test_a_run_killed_before_the_write_is_finished_by_the_next(self):
        with mock.patch.object(Journal, "write_bytes", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_step()
        self.ledger = Ledger.load(self.config)
        self.assertIn(str(self.test_home / ".profile"), self.ledger.shell_profiles)
        self.assertEqual(len(self.run_step().changes), 1)
        self.remove()
        self.assertFalse((self.test_home / ".profile").exists())

    def test_a_run_killed_after_the_write_still_leaves_a_deleted_block_deleted(self):
        self.run_step()
        next(iter(self.ledger.shell_profiles.values()))["written"] = False
        self.run_step()
        (self.test_home / ".profile").write_text("")
        self.assertEqual(self.run_step().changes, [])

    def test_text_added_after_the_block_stays_on_its_own_line(self):
        profile = self.test_home / ".profile"
        profile.write_text("one")
        self.run_step()
        with profile.open("a") as file:
            file.write("two\n")
        self.remove()
        self.assertEqual(profile.read_text(), "one\ntwo\n")

    def test_a_second_folder_joins_the_same_block(self):
        self.run_step()
        other = self.test_home / ".local" / "bin"
        other.mkdir(parents=True)
        (self.folder / "ml-two").rename(other / "ml-two")
        environment = Environment(OsLayout(self.test_home, "linux"), tools={"ml-one": str(self.folder / "ml-one"), "ml-two": str(other / "ml-two"),
                                                                           "brew": str(self.folder / "brew")})
        step = ShellPath(environment, CommandRunner(), self.ledger, Journal(self.ledger, self.config, False))
        step.apply(PROGRAMS)
        text = (self.test_home / ".profile").read_text()
        self.assertEqual((text.count(START), step.warnings), (1, []))
        self.assertIn(str(other), text)

    def test_a_dry_run_names_the_profile_and_writes_nothing(self):
        self.assertEqual(len(self.run_step(dry_run=True).changes), 1)
        self.assertFalse((self.test_home / ".profile").exists())
        self.assertFalse(self.config.exists())

    def test_a_dry_run_counts_the_folder_of_an_agent_it_plans_to_install(self):
        environment = Environment(OsLayout(self.test_home, "linux"), tools={"claude": "claude"})
        for profile, changes in (("", 1), ('PATH="$PATH:$HOME/.local/bin"\n', 0)):
            (self.test_home / ".profile").write_text(profile)
            step = ShellPath(environment, CommandRunner(dry_run=True), self.ledger, Journal(self.ledger, None, True))
            step.apply(["claude"])
            self.assertEqual(len(step.changes), changes, step.changes)

    def test_a_profile_that_cannot_be_read_does_not_stop_the_setup(self):
        (self.test_home / ".profile").write_text("# mine\n")
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("no access")):
            step = self.run_step()
        self.assertEqual(step.changes, [])
        self.assertIn("no access", step.warnings[0])

    def test_a_profile_that_cannot_be_written_gets_a_line_to_paste(self):
        with mock.patch.object(Journal, "write_bytes", side_effect=PermissionError("read-only")):
            step = self.run_step()
        self.assertEqual((step.changes, self.ledger.shell_profiles), ([], {}))
        self.assertIn("read-only", step.warnings[0])

    def test_a_shell_that_gives_no_answer_leaves_the_profile(self):
        profile = self.test_home / ".profile"
        profile.write_text("exec true\n")
        self.assertEqual(self.run_step().changes, [])
        self.assertEqual(profile.read_text(), "exec true\n")
        self.use("/usr/bin/nu", "linux")
        self.assertEqual(self.run_step().changes, [])

    def test_the_shell_sees_none_of_the_wizards_variables(self):
        (self.test_home / ".profile").write_text('env > "$HOME/seen"\n')
        with mock.patch.dict(os.environ, {"SECRET_TOKEN": "value"}):
            self.run_step()
        self.assertNotIn("SECRET_TOKEN", (self.test_home / "seen").read_text())

    def test_a_zsh_with_its_own_folder_keeps_the_block_there(self):
        if not Path("/bin/zsh").is_file():
            self.skipTest("no zsh here")
        self.use("/bin/zsh", "linux")
        (self.test_home / "zsh").mkdir()
        (self.test_home / ".zshenv").write_text('ZDOTDIR="$HOME/zsh"\n')
        self.run_step()
        self.assertIn(START, (self.test_home / "zsh" / ".zshrc").read_text())

    def test_a_relative_zsh_folder_is_not_guessed(self):
        self.use("/bin/zsh", "linux")
        with mock.patch.object(CommandRunner, "probe", return_value=subprocess.CompletedProcess([], 0, "ml-setup:folder:.zsh\n", "")):
            self.assertEqual(self.run_step().changes, [])

    def test_a_folder_of_a_project_is_named_and_not_added(self):
        folder = self.test_home / "project" / "node_modules" / ".bin"
        environment = Environment(OsLayout(self.test_home, "linux"), tools={"ml-one": str(folder / "ml-one")})
        step = ShellPath(environment, CommandRunner(), self.ledger, Journal(self.ledger, self.config, False))
        step.apply(["ml-one"])
        self.assertEqual((step.changes, (self.test_home / ".profile").exists()), ([], False))
        self.assertIn(str(folder), step.warnings[0])

    def test_the_copy_of_a_private_profile_is_private_while_it_is_written(self):
        profile = self.test_home / ".profile"
        profile.write_text("export TOKEN=x\n")
        profile.chmod(0o600)
        seen = []
        partial = profile.with_name(".profile.part")
        write = Path.write_bytes

        def watched(path, data):
            written = write(path, data)
            if path == partial:
                seen.append(path.stat().st_mode & 0o777)
            return written

        with mock.patch.object(Path, "write_bytes", watched):
            self.run_step()
        self.assertEqual((seen, profile.stat().st_mode & 0o777), ([0o600], 0o600))

    def test_a_zsh_folder_of_the_session_is_the_one_new_terminals_read(self):
        if not Path("/bin/zsh").is_file():
            self.skipTest("no zsh here")
        self.use("/bin/zsh", "darwin")
        (self.test_home / "zsh").mkdir()
        with mock.patch.dict(os.environ, {"ZDOTDIR": str(self.test_home / "zsh")}):
            self.run_step()
        self.assertIn(START, (self.test_home / "zsh" / ".zshrc").read_text())

    def test_fish_gets_a_file_of_its_own(self):
        self.use("/usr/bin/fish", "linux")
        runner = CommandRunner()
        runner.probe = lambda argv, **_options: subprocess.CompletedProcess(argv, 0, f"\nml-setup:folder:{self.test_home}/fish\n", "")
        environment = Environment(OsLayout(self.test_home, "linux"), tools={"ml-one": "/opt/it's/ml-one", "brew": "/opt/it's/brew"})
        ShellPath(environment, runner, self.ledger, Journal(self.ledger, self.config, False)).apply(["ml-one"])
        written = self.test_home / "fish" / "conf.d" / "ml-setup.fish"
        self.assertIn("set -gx PATH $PATH '/opt/it\\'s'", written.read_text())
        self.remove()
        self.assertFalse(written.exists())


class WindowsPathTest(HermeticTest):
    def test_a_folder_missing_from_the_registry_gets_a_ready_command(self):
        environment = Environment(OsLayout(self.test_home, "win32"), tools={"ml-one": str(self.test_home / "programs" / "ml-one")})
        for registry, warned in (([Path("/other")], 1), ([self.test_home / "programs"], 0), ([], 0)):
            with self.subTest(registry=registry), mock.patch.object(shell_path, "registry_path", return_value=registry):
                step = ShellPath(environment, CommandRunner(), Ledger(), Journal(Ledger(), None, False))
                step.apply(["ml-one"])
                self.assertEqual((step.changes, len(step.warnings)), ([], warned))
                if warned:
                    self.assertIn("SetEnvironmentVariable('Path'", step.warnings[0])


if __name__ == "__main__":
    unittest.main()
