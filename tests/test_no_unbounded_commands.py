"""Every external command the setup and its hooks start has a time limit.

A command without one hangs the setup or a hook silently (a hook past its own limit lets the command through).
Use `ml_setup.runner.CommandRunner.run` / `probe` or `review_common.run` / `run_tree`, which carry limits; a call that
must wait for a person (an interactive login, a /doctor session) says so on its line: `# waits for a person: <why>`.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

REPOSITORY = Path(__file__).resolve().parent.parent
SOURCES = [*sorted((REPOSITORY / "ml_setup").glob("*.py")),
           *sorted(path for path in (REPOSITORY / "layers" / "core" / "hooks").glob("*.py") if not path.name.startswith("test_")),
           *sorted((REPOSITORY / "layers" / "core" / "skills").glob("*/*.py"))]
CALLS = {"run", "call", "check_call", "check_output"}
EXEMPT = "# waits for a person:"


def unbounded(path: Path, root: Path = REPOSITORY) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    found = []
    for node in ast.walk(ast.parse("\n".join(lines))):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = node.func.value
        is_subprocess = isinstance(owner, ast.Name) and owner.id == "subprocess" and node.func.attr in CALLS
        # process.wait() / .communicate(); os.wait() and the like are not processes the setup started.
        is_wait = node.func.attr in {"wait", "communicate"} and not (isinstance(owner, ast.Name) and owner.id in {"os", "threading", "asyncio"})
        if not (is_subprocess or is_wait):
            continue
        if any(keyword.arg == "timeout" for keyword in node.keywords):
            continue
        span = lines[node.lineno - 1:(node.end_lineno or node.lineno)]
        if any(EXEMPT in line for line in span) or (node.lineno > 1 and EXEMPT in lines[node.lineno - 2]):
            continue
        found.append(f"{path.relative_to(root)}:{node.lineno}: {lines[node.lineno - 1].strip()}")
    return found


class UnboundedCommandsTest(HermeticTest):
    def test_every_external_command_has_a_time_limit(self):
        found = [line for path in SOURCES for line in unbounded(path)]
        self.assertEqual(found, [], "a command without timeout= hangs silently; use CommandRunner.run / review_common.run "
                                   f"or mark it '{EXEMPT} <why>' when a person drives it:\n" + "\n".join(found))


if __name__ == "__main__":
    unittest.main()
