"""docs/pipeline.html draws the path of a task as the code has it: every hook of the core layer, every node of the
dev-task runbook, every review_evidence.py command and the flow's constants, in Russian and English. A change to the
path that leaves the page behind fails here."""

from __future__ import annotations

import contextlib
import hashlib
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
import review_gate  # noqa: E402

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
        cls.layout = json.loads(re.search(r'<script type="application/json" id="layout">(.*?)</script>', cls.text, re.DOTALL).group(1))

    def test_every_hook_of_the_core_layer_is_on_the_page(self):
        layer = json.loads((REPOSITORY / "layers" / "core" / "layer.json").read_text(encoding="utf-8"))
        registered: dict[tuple, set] = defaultdict(set)
        for hook in layer["hooks"]:
            if "classic" not in hook.get("modes", ["classic"]):
                continue  # the page draws the path of classic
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

    def test_every_node_stands_in_one_stage_and_one_lane(self):
        stages = {stage["id"] for stage in self.model["stages"]}
        self.assertEqual([stage["n"] for stage in self.model["stages"]], list(range(1, len(stages) + 1)))
        for node in self.model["nodes"]:
            with self.subTest(node=node["id"]):
                self.assertIn(node["stage"], stages)
                self.assertIn(node["lane"], ("human", "agent", "tools"))

    def test_the_layout_belongs_to_the_current_model(self):
        """docs/tools/build_layout.mjs lays the page out with ELK; a change of the model needs a new layout."""
        model_text = re.search(r'<script type="application/json" id="model">(.*?)</script>', self.text, re.DOTALL).group(1)
        self.assertEqual(self.layout["model_sha256"], hashlib.sha256(model_text.replace("\r\n", "\n").encode()).hexdigest(),
                         "the layout is stale: cd docs/tools && npm ci && node build_layout.mjs")

    def test_each_view_lays_out_exactly_its_steps_in_lanes_left_to_right(self):
        stages = [stage["id"] for stage in self.model["stages"]]
        self.assertEqual([entry["view"] for entry in self.layout["views"]], [*stages, "all"], "one layout per view")
        for entry in self.layout["views"]:
            view = entry["view"]
            steps = {node["id"] for node in self.model["nodes"] if view == "all" or node["stage"] == view}
            with self.subTest(view=view):
                self.assertTrue(steps <= set(entry["nodes"]), steps - set(entry["nodes"]))
                self.assertEqual([lane[0] for lane in entry["lanes"]], ["human", "agent", "tools"], "the three lanes of the path in every view")
                for left, right in zip(entry["lanes"], entry["lanes"][1:]):
                    self.assertLessEqual(left[1] + left[2], right[1], f"lanes {left[0]} and {right[0]} overlap")

    def test_an_arrow_back_to_a_lane_on_the_left_enters_its_step_from_the_side(self):
        """A flowchart enters a step from above; an arrow back to the person's lane enters the step's facing side, so it
        does not run past the step and curl back over it. Every arrowhead meets its step square."""
        lanes = ["human", "agent", "tools"]
        nodes = {node["id"]: node for node in self.model["nodes"]}
        for entry in self.layout["views"]:
            for edge in entry["edges"]:
                if edge.get("hidden") or edge["to"] not in nodes or edge["from"] not in nodes:
                    continue
                (px, py), (qx, qy) = edge["points"][-2:]
                source, target = nodes[edge["from"]], nodes[edge["to"]]
                with self.subTest(view=entry["view"], edge=f"{edge['from']}->{edge['to']}"):
                    if lanes.index(target["lane"]) < lanes.index(source["lane"]) and target.get("shape") != "fork" and not edge.get("back"):
                        x, y, w, h = entry["nodes"][edge["to"]]
                        self.assertEqual(py, qy, "the last leg runs across")
                        self.assertLessEqual(abs(qx - (x + w)) + abs(qy - (y + h // 2)), 2, "into the middle of the step's right side")
                    else:
                        self.assertTrue(px == qx or py == qy, "the last leg runs straight into the step")

    def test_the_page_draws_the_straight_leg_before_an_arrowhead_the_build_checks(self):
        builder = (Path(__file__).resolve().parents[1] / "docs" / "tools" / "build_layout.mjs").read_text(encoding="utf-8")
        leg = int(re.search(r"const ARROW_LEG = (\d+);", builder).group(1))
        self.assertIn(f"Math.max(0, after - {leg})", self.text, "curve() and the build disagree on the straight leg")

    def test_each_hook_card_lays_out_the_checks_of_its_step(self):
        """H opens a card with the step's hook chains, laid out apart from the map so the map never moves."""
        flows = defaultdict(list)
        for flow in self.model["hookflows"]:
            flows[flow["node"]].append(flow)
        self.assertEqual(set(self.layout["chains"]), set(flows))
        for step, chain in self.layout["chains"].items():
            with self.subTest(step=step):
                shapes = defaultdict(list)
                for item in chain["extra"]:
                    shapes[item["shape"]].append(item)
                self.assertEqual([item["ru"] for item in shapes["pill"]], [flow["hook"] for flow in flows[step]])
                self.assertEqual([item["ru"] for item in shapes["check"]], [check["ru"] for flow in flows[step] for check in flow["checks"]])
                self.assertEqual([item["ru"] for item in shapes["outcome"]],
                                 [text["ru"] for flow in flows[step] for text in [*(check["yes"] for check in flow["checks"]), flow["pass"]]])
                self.assertEqual(set(chain["nodes"]), {item["id"] for item in chain["extra"]})

    def test_edges_join_existing_nodes(self):
        names = {node["id"] for node in self.model["nodes"]}
        for edge in self.model["edges"]:
            with self.subTest(edge=edge[:2]):
                self.assertIn(edge[0], names)
                self.assertIn(edge[1], names)

    def test_every_text_is_in_both_languages(self):
        texts = [*self.model["stages"], *self.model["issues"], *self.model["nodes"],
                 *[stage[key] for stage in self.model["stages"] for key in ("gist", "entry", "exit", "who")],
                 *[node["info"] for node in self.model["nodes"]],
                 *[edge[2] for edge in self.model["edges"] if len(edge) > 2 and edge[2] is not None]]
        for text in texts:
            with self.subTest(text=text.get("ru", "")[:40]):
                self.assertTrue(text.get("ru", "").strip() and text.get("en", "").strip())
                self.assertFalse(CYRILLIC.search(text["en"]), text["en"])
        visible_ru = re.findall(r'<span lang="ru">([^<]*)</span>', self.text)
        visible_en = re.findall(r'<span lang="en">([^<]*)</span>', self.text)
        self.assertEqual(len(visible_ru), len(visible_en))
        self.assertFalse([text for text in visible_en if CYRILLIC.search(text)])

    def test_the_page_offers_the_stages_and_the_whole_path_in_both_languages(self):
        for view in ("stages", "all"):
            with self.subTest(view=view):
                button = re.search(rf'<button type="button" data-view="{view}">(.*?)</button>', self.text)
                self.assertIsNotNone(button, f"no view button {view}")
                self.assertRegex(button.group(1), r'<span lang="ru">[^<]+</span><span lang="en">[^<]+</span>')

    def test_each_step_shows_the_checks_of_every_hook_it_has(self):
        nodes = {node["id"]: node for node in self.model["nodes"]}
        shown = defaultdict(set)
        for flow in self.model["hookflows"]:
            shown[flow["node"]].add(flow["hook"])
            for outcome in [check["yes"] for check in flow["checks"]] + [flow["pass"]]:
                with self.subTest(node=flow["node"], hook=flow["hook"], outcome=outcome["en"]):
                    self.assertIn(outcome.get("to", flow["node"]), nodes, "a check leads to a step that is not on the page")
                    self.assertIn(outcome.get("kind", "deny"), ("deny", "stop", "note"))
            for text in [*flow["checks"], *[check["yes"] for check in flow["checks"]], flow["pass"]]:
                with self.subTest(text=text["ru"][:40]):
                    self.assertTrue(text["ru"].strip() and text["en"].strip())
                    self.assertFalse(CYRILLIC.search(text["en"]), text["en"])
        registered = {node_id: {hook["script"] for hook in node.get("hooks", [])} for node_id, node in nodes.items()}
        self.assertEqual(dict(shown), {node_id: scripts for node_id, scripts in registered.items() if scripts})

    def test_the_words_of_a_hook_chain_fit_its_shapes(self):
        """Two lines of 12 px text fit a check's fork and its boxes; the long words go to "more" for the details."""
        for flow in self.model["hookflows"]:
            for item in [*flow["checks"], *[check["yes"] for check in flow["checks"]], flow["pass"]]:
                for language in ("ru", "en"):
                    with self.subTest(hook=flow["hook"], text=item[language]):
                        self.assertLessEqual(len(item[language]), 40)

    def test_every_refusal_and_stop_says_where_the_agent_goes(self):
        for flow in self.model["hookflows"]:
            for check in flow["checks"]:
                if check["yes"]["kind"] in ("deny", "stop"):
                    with self.subTest(hook=flow["hook"], check=check["en"]):
                        self.assertTrue(bool(check["yes"].get("to")) != bool(check["yes"].get("again")),
                                        "a refusal leads to a step (to) or back to the same one (again), one of the two")

    def test_the_gate_time_limit_on_the_page_is_the_codes(self):
        gate = next(flow for flow in self.model["hookflows"] if flow["hook"] == "review_gate.py")
        self.assertIn(f"{review_gate.DEADLINE} с", gate["checks"][-1]["ru"])
        self.assertIn(f"{review_gate.DEADLINE} s", gate["checks"][-1]["en"])

    def test_the_page_needs_no_network(self):
        self.assertNotRegex(self.text, r"<script[^>]+src=|<link[^>]+stylesheet|(?:src|href)=\"https?:|url\(\s*['\"]?https?:")

    def test_the_model_keeps_one_entry_per_line(self):
        """A json.dumps(indent=...) rewrite turns a small edit into a diff of the whole model: a stage, an edge and an
        issue stay on one line each, and a node starts its own line."""
        lines = [line.strip().rstrip(",") for line in self.text.splitlines()]
        for kind in ("stages", "edges", "issues", "hookflows"):
            for entry in self.model[kind]:
                with self.subTest(kind=kind, entry=str(entry)[:40]):
                    self.assertIn(json.dumps(entry, ensure_ascii=False), lines)
        for node in self.model["nodes"]:
            with self.subTest(node=node["id"]):
                self.assertRegex(self.text, r"\n    \{" + re.escape('"id": ' + json.dumps(node["id"])) + ",")


if __name__ == "__main__":
    unittest.main()
