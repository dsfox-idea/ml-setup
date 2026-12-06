"""Every test runs hermetically (layers/core/hooks/test_support.py): nothing of the machine running it leaks in."""

from __future__ import annotations

import os
import shutil
import signal
import sys
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
HOOKS = REPOSITORY / "layers" / "core" / "hooks"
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

    def test_every_test_class_is_hermetic(self):
        loose = sorted(f"{cls.__module__}.{cls.__name__}" for start in (REPOSITORY / "tests", HOOKS)
                       for cls in test_classes(start) if not issubclass(cls, HermeticTest))
        self.assertEqual(loose, [], "derive these from test_support.HermeticTest")


if __name__ == "__main__":
    unittest.main()
