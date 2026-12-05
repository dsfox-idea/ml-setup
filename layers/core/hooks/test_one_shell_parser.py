"""Shell commands are read in one place, review_common.ShellCommand: hand-made readers drifted apart and each
refused or let through different commands."""

from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_support import HermeticTest  # noqa: E402

HOOKS = Path(__file__).resolve().parent
# shlex reading a command line, and regexes that find $( ) or backtick bodies.
HAND_MADE = re.compile(r"shlex\.(split|shlex)\(|re\.\w+\(r?[\"'][^\"']*(`\(|\\\$\\\()")


class OneShellParserTest(HermeticTest):
    def test_no_hook_reads_shell_commands_by_itself(self):
        found = [f"{path.name}:{number}: {line.strip()}" for path in sorted(HOOKS.glob("*.py"))
                 if path.name != "review_common.py" and not path.name.startswith("test_")
                 for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if HAND_MADE.search(line)]
        self.assertEqual(found, [], "read commands with review_common.ShellCommand (substitutions, nested, programs)")

    def test_the_check_sees_a_hand_made_reader(self):
        self.assertTrue(HAND_MADE.search('    bodies = re.findall(r"`([^`]*)`", text)'))
        self.assertTrue(HAND_MADE.search('    for start in [m.end() for m in re.finditer(r"\\$\\(", text)]:'))
        self.assertTrue(HAND_MADE.search("    words = shlex.split(command)"))


if __name__ == "__main__":
    unittest.main()
