"""Every test runs hermetically (layers/core/hooks/test_support.py): nothing of the machine running it leaks in."""

from __future__ import annotations

import ast
import os
import shutil
import signal
import sys
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
HOOKS = REPOSITORY / "layers" / "core" / "hooks"
REAL_WHICH = shutil.which  # HermeticTest replaces it while a test runs
sys.path.insert(0, str(HOOKS))

from test_support import HermeticTest  # noqa: E402


def test_classes(start: Path) -> set[type]:
    found: set[type] = set()

    def walk(suite) -> None:
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                walk(item)
            else:
                found.add(type(item))
    walk(unittest.TestLoader().discover(str(start), top_level_dir=str(start)))
    return found


class HermeticTestTest(HermeticTest):
    def test_the_machine_does_not_leak_in(self):
        self.assertIsNone(shutil.which(Path(sys.executable).name))
        self.assertTrue(Path.home().is_relative_to(self.test_home))
        self.assertNotIn("REVIEW_CHILD", os.environ)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    @unittest.skipIf(os.name == "nt", "a POSIX shell looks the programs up")
    def test_programs_a_test_starts_do_not_come_from_the_machine(self):
        import subprocess

        found = subprocess.run(["/bin/sh", "-c", "command -v claude codex brew || true"], capture_output=True, text=True,
                               timeout=30).stdout.strip()
        self.assertEqual(found, "", "a child process of a test found the machine's agents")

    @unittest.skipIf(os.name == "nt", "a POSIX shell looks the programs up")
    def test_a_real_program_does_not_bring_its_neighbours(self):
        import subprocess

        class WithGit(HermeticTest):
            real_programs = ("git",)

            def runTest(self):
                self.found = subprocess.run(["/bin/sh", "-c", "command -v git; command -v claude codex brew || true"],
                                            capture_output=True, text=True, timeout=30).stdout.split()

        probe = WithGit()
        probe.run()
        self.assertEqual(len(probe.found), 1, probe.found)

    @unittest.skipIf(os.name == "nt", "the probe repositories are made with POSIX paths")
    def test_git_variables_of_a_hook_do_not_send_a_test_to_the_real_repository(self):
        # A push from a linked worktree runs the pre-push hook with GIT_DIR set; the tests it ran then made
        # commits, a bare init and an upstream in the real repository instead of their own.
        import subprocess
        import tempfile
        from unittest import mock

        def git(*arguments, cwd=None):
            return subprocess.run(["git", *arguments], cwd=cwd, capture_output=True, text=True, timeout=30)

        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory) / "real"
            git("init", "-q", "-b", "work", str(real))
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "mine", cwd=real)
            before = git("rev-parse", "HEAD", cwd=real).stdout

            class InnerGit(HermeticTest):
                real_programs = ("git",)

                def runTest(self):
                    work = self.test_home / "fixture"
                    git("init", "-q", "--bare", str(self.test_home / "origin.git"))
                    git("init", "-q", str(work))
                    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "one",
                        cwd=work)

            hook = {"GIT_DIR": str(real / ".git"), "GIT_WORK_TREE": str(real), "GIT_INDEX_FILE": str(real / ".git" / "index")}
            with mock.patch.dict(os.environ, hook):
                result = unittest.TestResult()
                InnerGit().run(result)
            self.assertEqual(result.errors + result.failures, [])
            self.assertEqual(git("rev-parse", "HEAD", cwd=real).stdout, before, "a test committed into the real repository")
            self.assertNotEqual(git("config", "core.bare", cwd=real).stdout.strip(), "true")

    @unittest.skipIf(os.name == "nt", "the programs are linked on POSIX only")
    def test_a_test_does_not_link_the_git_a_hook_puts_first(self):
        # Inside `git push` PATH starts with git's own git-core. Apple's git breaks when linked from there: four tests
        # failed in the pre-push hook only.
        from unittest import mock

        class WithGit(HermeticTest):
            real_programs = ("git",)

            def runTest(self):
                self.found = [shutil.which("git"), str((self.test_home.parent / "bin" / "git").readlink())]

        core = self.test_home / "libexec" / "git-core"
        core.mkdir(parents=True)
        (core / "git").write_text("#!/bin/sh\nexit 1\n")
        (core / "git").chmod(0o755)
        probe = WithGit()
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join((str(core), os.environ["PATH"]))}), \
             mock.patch("shutil.which", REAL_WHICH):
            result = unittest.TestResult()
            probe.run(result)
        self.assertEqual(result.errors + result.failures, [])
        self.assertNotIn(str(core / "git"), probe.found)

    def test_every_test_class_is_hermetic(self):
        loose = sorted(f"{cls.__module__}.{cls.__name__}" for start in (REPOSITORY / "tests", HOOKS)
                       for cls in test_classes(start) if not issubclass(cls, HermeticTest))
        self.assertEqual(loose, [], "derive these from test_support.HermeticTest")

    def test_a_test_file_started_by_itself_runs_all_its_tests(self):
        """unittest.main() ends the program: a class below it is never made, and without it nothing runs."""
        wrong = []
        for path in sorted({*(REPOSITORY / "tests").glob("test_*.py"), *HOOKS.glob("test_*.py")} - {HOOKS / "test_support.py"}):
            starts = [isinstance(node, ast.If) and "unittest.main()" in ast.unparse(node) for node in ast.parse(path.read_text(encoding="utf-8")).body]
            if any(starts[:-1]) or not starts[-1]:
                wrong.append(path.name)
        self.assertEqual(wrong, [], "these need one unittest.main() block, at their end")


if __name__ == "__main__":
    unittest.main()
