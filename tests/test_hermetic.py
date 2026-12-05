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

    def test_every_test_class_is_hermetic(self):
        loose = sorted(f"{cls.__module__}.{cls.__name__}" for start in (REPOSITORY / "tests", HOOKS)
                       for cls in test_classes(start) if not issubclass(cls, HermeticTest))
        self.assertEqual(loose, [], "derive these from test_support.HermeticTest")


if __name__ == "__main__":
    unittest.main()
