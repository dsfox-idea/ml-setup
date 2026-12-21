"""The saved workflows of the native mode: ml-review and ml-publish (rule NAT-4) — scripts that parse, installed with
the setup, allowed to run unasked in native only."""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installer import REPOSITORY, InstallerBase  # noqa: E402
from test_support import HermeticTest  # noqa: E402

WORKFLOWS = REPOSITORY / "layers" / "core" / "workflows"
NAMES = ("ml-review", "ml-publish")
# A workflow script is the meta literal and a body that runs inside an async function with these globals.
CHECK = """
const fs = require('fs');
const text = fs.readFileSync(process.argv[1], 'utf8');
const match = text.match(/^export const meta = (\\{[\\s\\S]*?\\n\\})\\n/);
if (!match) { console.log(JSON.stringify({error: 'no meta literal at the start'})); process.exit(0); }
const meta = Function('"use strict"; return (' + match[1] + ')')();
const body = text.slice(match[0].length);
const AsyncFunction = (async () => {}).constructor;
new AsyncFunction('agent', 'parallel', 'pipeline', 'phase', 'log', 'workflow', 'args', 'budget', body);
console.log(JSON.stringify({meta}));
"""


@unittest.skipUnless(shutil.which("node"), "node checks the scripts")
class WorkflowScriptTest(HermeticTest):
    real_programs = ("node",)

    def test_each_script_parses_and_names_itself(self):
        for name in NAMES:
            with self.subTest(name=name):
                result = subprocess.run(["node", "-e", CHECK, str(WORKFLOWS / f"{name}.js")], capture_output=True,
                                        text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                meta = json.loads(result.stdout)["meta"]
                self.assertEqual(meta["name"], name)
                self.assertTrue(meta["description"])
                self.assertTrue(all(phase["title"] for phase in meta.get("phases", [])))

    def test_the_phases_in_meta_are_the_phases_the_script_starts(self):
        for name in NAMES:
            text = (WORKFLOWS / f"{name}.js").read_text(encoding="utf-8")
            with self.subTest(name=name):
                declared = re.findall(r"\{ title: '([^']+)'", text.split("\n}\n", 1)[0])
                started = re.findall(r"phase\('([^']+)'\)", text)
                self.assertEqual(declared, started)

    def test_publish_reviews_with_ml_review_and_never_merges(self):
        text = (WORKFLOWS / "ml-publish.js").read_text(encoding="utf-8")
        self.assertIn("workflow('ml-review'", text)
        self.assertIn("Do not merge the PR", text)
        self.assertNotIn("gh pr merge", text)


class WorkflowInstallTest(InstallerBase):
    def setUp(self):
        super().setUp()
        self.classic = self.profile(["claude"], workplace=False)
        self.native = dataclasses.replace(self.classic, mode="native")

    def allowed(self) -> list[str]:
        return self.settings().get("permissions", {}).get("allow", [])

    def test_the_workflows_are_installed_and_allowed_in_native_only(self):
        self.install(self.classic)
        for name in NAMES:
            self.assertEqual(self.read(f".claude/workflows/{name}.js"),
                             (WORKFLOWS / f"{name}.js").read_text(encoding="utf-8"))
        self.assertFalse([rule for rule in self.allowed() if rule.startswith("Workflow(")])
        self.install(self.native)
        self.assertEqual(sorted(rule for rule in self.allowed() if rule.startswith("Workflow(")),
                         ["Workflow(ml-publish)", "Workflow(ml-review)"])
        self.install(self.classic)
        self.assertFalse([rule for rule in self.allowed() if rule.startswith("Workflow(")])

    def test_nat_4_publishes_with_the_workflows_in_both_languages(self):
        for name in ("mode-native.md", "mode-native.en.md"):
            rule = next(line for line in (REPOSITORY / "layers" / "core" / "rules" / name).read_text(encoding="utf-8")
                        .splitlines() if line.startswith("NAT-4."))
            with self.subTest(file=name):
                self.assertIn("`ml-publish`", rule)
                self.assertIn("`ml-review`", rule)


if __name__ == "__main__":
    unittest.main()
