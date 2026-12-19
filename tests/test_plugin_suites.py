"""The plugins' own tests (claude plugin test) as part of this suite: publish runs this suite, and a change of a plugin
must show here that it is tested. Skipped where Claude Code is not installed."""

from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "layers" / "core" / "hooks"))

from test_support import HermeticTest  # noqa: E402


@unittest.skipUnless(shutil.which("claude"), "claude plugin test needs Claude Code")
class PluginSuitesTest(HermeticTest):
    real_programs = ("claude",)

    def test_each_plugin_with_tests_passes_them(self):
        for plugin in sorted(path.parent for path in ROOT.glob("plugins/*/tests")):
            with self.subTest(plugin=plugin.name):
                result = subprocess.run([shutil.which("claude"), "plugin", "test", str(plugin)], capture_output=True, text=True,
                                        encoding="utf-8", errors="replace", timeout=600)
                self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-3000:])


if __name__ == "__main__":
    unittest.main()
