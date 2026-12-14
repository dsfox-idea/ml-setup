"""docs/pipeline.html draws the path of a task as the code has it: every hook of the core layer, every node of the
dev-task runbook, every review_evidence.py command and the flow's constants, in Russian and English. A change to the
path that leaves the page behind fails here."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import unittest
from collections import defaultdict
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
HOOKS = REPOSITORY / "layers" / "core" / "hooks"
sys.path.insert(0, str(HOOKS))

from test_support import HermeticTest  # noqa: E402

import review_common  # noqa: E402
import review_evidence  # noqa: E402

PAGE = REPOSITORY / "docs" / "pipeline.html"
CYRILLIC = re.compile("[Ѐ-ӿ]")


def page_model(text: str) -> dict:
    found = re.search(r'<script type="application/json" id="model">(.*?)</script>', text, re.DOTALL)
    return json.loads(found.group(1))


class PipelinePageTest(HermeticTest):
    @classmethod
    def setUpClass(cls):
        cls.text = PAGE.read_text(encoding="utf-8")
        cls.model = page_model(cls.text)

    def test_every_hook_of_the_core_layer_is_on_the_page(self):
        layer = json.loads((REPOSITORY / "layers" / "core" / "layer.json").read_text(encoding="utf-8"))
        registered: dict[tuple, set] = defaultdict(set)
        for hook in layer["hooks"]:
            registered[(hook["script"], hook["event"], hook["timeout"])].add(hook["agent"])
        shown: dict[tuple, set] = defaultdict(set)
        for node in self.model["nodes"]:
            for hook in node.get("hooks", []):
                shown[(hook["script"], hook["event"], hook["timeout"])] |= set(hook["agents"])
        self.assertEqual(dict(shown), dict(registered))

    def test_every_node_of_the_runbook_is_on_the_page(self):
        runbook = (REPOSITORY / "layers" / "core" / "statem" / "dev-task.yaml").read_text(encoding="utf-8")
        nodes_block = runbook.split("\nnodes:\n", 1)[1].split("\nedges:\n", 1)[0]
        self.assertEqual({node["statem"] for node in self.model["nodes"] if node.get("statem")},
                         set(re.findall(r"^  ([a-z_]+):$", nodes_block, re.MULTILINE)))

    def test_every_command_of_the_evidence_tool_is_on_the_page(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            review_evidence.main(["--help"])
        commands = set(re.search(r"\{([a-z,-]+)\}", out.getvalue()).group(1).split(","))
        self.assertEqual({name for node in self.model["nodes"] for name in node.get("commands", [])}, commands)

    def test_the_flow_constants_are_the_codes(self):
        expected = {"MAX_ROUNDS": review_evidence.MAX_ROUNDS, "SPLIT_LINES": review_evidence.SPLIT_LINES,
                    "BLOCKING": ", ".join(sorted(review_common.BLOCKING))}
        shown = {name: value for node in self.model["nodes"] for name, value in node.get("consts", {}).items()}
        self.assertEqual(shown, expected)

    def test_the_stages_cover_every_row_once_in_order(self):
        stages = self.model["stages"]
        self.assertEqual([stage["n"] for stage in stages], list(range(1, len(stages) + 1)))
        self.assertEqual(stages[0]["from"], 0)
        for earlier, later in zip(stages, stages[1:]):
            self.assertEqual(later["from"], earlier["to"] + 1, f"a gap or an overlap after stage {earlier['n']}")
        self.assertEqual(stages[-1]["to"], max(node["row"] for node in self.model["nodes"]))

    def test_edges_join_existing_nodes(self):
        names = {node["id"] for node in self.model["nodes"]}
        for edge in self.model["edges"]:
            with self.subTest(edge=edge[:2]):
                self.assertIn(edge[0], names)
                self.assertIn(edge[1], names)

    def test_every_text_is_in_both_languages(self):
        texts = [*self.model["stages"], *self.model["issues"], *self.model["nodes"],
                 *[stage[key] for stage in self.model["stages"] for key in ("entry", "exit", "who")],
                 *[node["info"] for node in self.model["nodes"]],
                 *[edge[2] for edge in self.model["edges"] if len(edge) > 2]]
        for text in texts:
            with self.subTest(text=text.get("ru", "")[:40]):
                self.assertTrue(text.get("ru", "").strip() and text.get("en", "").strip())
                self.assertFalse(CYRILLIC.search(text["en"]), text["en"])
        visible_ru = re.findall(r'<span lang="ru">([^<]*)</span>', self.text)
        visible_en = re.findall(r'<span lang="en">([^<]*)</span>', self.text)
        self.assertEqual(len(visible_ru), len(visible_en))
        self.assertFalse([text for text in visible_en if CYRILLIC.search(text)])

    def test_the_page_needs_no_network(self):
        self.assertNotRegex(self.text, r"<script[^>]+src=|<link[^>]+stylesheet|(?:src|href)=\"https?:|url\(\s*['\"]?https?:")

    def test_the_model_keeps_one_entry_per_line(self):
        """A json.dumps(indent=...) rewrite turns a small edit into a diff of the whole model."""
        for kind in ("stages", "nodes"):
            for entry in self.model[kind]:
                key = '"n": ' + str(entry["n"]) if kind == "stages" else '"id": ' + json.dumps(entry["id"])
                with self.subTest(entry=key):
                    self.assertRegex(self.text, r"\n    \{" + re.escape(key) + ",")


if __name__ == "__main__":
    unittest.main()
