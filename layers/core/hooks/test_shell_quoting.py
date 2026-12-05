"""shell_quoting: a backtick inside "..." given to an interpreter runs as a shell command first."""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import shell_quoting  # noqa: E402
from test_support import HermeticTest  # noqa: E402


class ShellQuotingTest(HermeticTest):
    def denied(self, command: str) -> bool:
        answer = shell_quoting.decide({"tool_name": "Bash", "tool_input": {"command": command}})
        return (answer or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    def test_backticks_in_a_double_quoted_script_are_refused(self):
        # Two edits of this kind ran `uninstall` and `profile` as commands ("command not found").
        for command in ('python3 -c "s = s.replace(\'`uninstall`\', \'x\')"',
                        'cd repo && python3 -c "print(\'see `profile` below\')"',
                        'node -e "console.log(`x`)"',
                        'sudo -u ann python3 -c "x = `y`"', 'exec python3 -c "x = `y`"', 'nice -n 5 python3 -c "x = `y`"',
                        'uv run python -c "x = `y`"', "bash -c 'python3 -c \"x = `y`\"'", 'python3 -I -c "x = `y`"',
                        'perl -ne "print `x`"', 'python3 -W ignore -c "x = `y`"', 'python3 -c"x = `y`"',
                        'python3 -E -c "x = `y`"', 'node --eval="console.log(`x`)"',
                        'X=1; python3 -c "x = `y`"', "perl -e 'print 1' -e \"print `x`\"",
                        'node -e "1" -e "f(`x`)"', 'out=$(python3 -c "print(`y`)")', 'perl -I lib -e "print `x`"', 'ruby -I lib -e "p `x`"', 'perl -p -e "s/a/`x`/"', 'node -r mod -e "f(`x`)"', 'ruby -r json -e "p `x`"'):
            with self.subTest(command=command):
                self.assertTrue(self.denied(command))

    def test_safe_quoting_passes(self):
        for command in ("python3 -c 'print(\"`x`\")'",
                        "python3 - <<'PY'\nprint('`x`')\nPY",
                        'echo "a"',
                        'python3 -c "print(1)"',
                        'git commit -m "use `rg` here"',
                        'echo python3 "`date`"', 'python3 report.py --since "`date +%F`"',
                        'python3 deploy.py -c "`git rev-parse --show-toplevel`/deploy.yml"',
                        'python3 -m pytest -c "`git rev-parse --show-toplevel`/pytest.ini"',
                        'python3 -E "`git rev-parse --show-toplevel`/tool.py"', 'ruby -r "`pwd`/lib.rb" app.rb',
                        'python3 -I /tmp/edit.py'):
            with self.subTest(command=command):
                self.assertFalse(self.denied(command))

    def test_the_hook_says_why_and_what_to_do_and_fails_open(self):
        out = io.StringIO()
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": 'python3 -c "x = `y`"'}})
        with mock.patch.object(sys, "stdin", io.StringIO(payload)), mock.patch.object(sys, "stdout", out):
            shell_quoting.main()
        reason = json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("python3 -I", reason)
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("{not json")), mock.patch.object(sys, "stdout", out):
            shell_quoting.main()
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
