"""A gate hook finishes inside the timeout it is registered with.

Past its timeout an agent drops the hook and runs the command, so a gate whose own work can take longer lets a
publication through unchecked. layer.json holds the registered timeouts; the gates hold their inner budgets.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"
sys.path.insert(0, str(HOOKS))
from test_support import HermeticTest  # noqa: E402

import codex_publish_gate  # noqa: E402
import review_gate  # noqa: E402
from review_common import CodexReviewer, Leftovers, ReviewSandbox  # noqa: E402

# Seconds a gate needs beyond its main budget, which already counts the diff and the review copy: removing the copy
# (ReviewSandbox.CLEANUP) and writing the report.
MARGIN = {"review_gate.py": 5, "codex_publish_gate.py": ReviewSandbox.CLEANUP + 30}


class HookBudgetTest(HermeticTest):
    def registered(self, script: str) -> list[int]:
        layer = json.loads((HOOKS.parent / "layer.json").read_text(encoding="utf-8"))
        return [hook["timeout"] for hook in layer["hooks"] if hook["script"] == script]

    def test_each_gate_finishes_before_its_hook_times_out(self):
        budgets = {"review_gate.py": review_gate.DEADLINE, "codex_publish_gate.py": CodexReviewer.TIMEOUT}
        for script, budget in budgets.items():
            timeouts = self.registered(script)
            with self.subTest(script=script):
                self.assertTrue(timeouts, f"{script} is not registered in layer.json")
                for timeout in timeouts:
                    self.assertGreaterEqual(timeout, budget + MARGIN[script],
                                            f"{script}: hook timeout {timeout} s leaves no room for its {budget} s budget")


    def test_the_codex_gate_denies_by_itself_before_its_hook_is_dropped(self):
        for timeout in self.registered("codex_publish_gate.py"):
            self.assertGreaterEqual(timeout, codex_publish_gate.HOOK_LIMIT + Leftovers.BUDGET + 5)
        self.assertGreaterEqual(codex_publish_gate.HOOK_LIMIT, CodexReviewer.TIMEOUT + ReviewSandbox.CLEANUP)


if __name__ == "__main__":
    unittest.main()
