"""docs/pipeline.html shows every hook, the flow's constants and the pre-push suites as the code has them, in Russian
and English: a change to the flow that leaves the page behind fails here."""

from __future__ import annotations

import json
import re
import sys
import unittest
from collections import defaultdict
from html.parser import HTMLParser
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


class Page(HTMLParser):
    """The marked elements of the page: hooks, constants, suites, and the text of each language per step."""

    VOID = {"meta", "link", "br", "img", "input", "hr"}

    def __init__(self, text: str):
        super().__init__()
        self.hooks: list[dict] = []
        self.constants: dict[str, set[str]] = defaultdict(set)
        self.suites: set[str] = set()
        self.texts: dict[tuple[str, str], list[str]] = defaultdict(list)  # (step, lang) -> texts
        self.resources: list[str] = []
        self.stack: list[dict] = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script" and attributes.get("src") or tag == "link" and attributes.get("rel") == "stylesheet":
            self.resources.append(f"<{tag}>")
        for name in ("src", "href"):
            if re.match(r"https?:", attributes.get(name) or ""):
                self.resources.append(attributes[name])
        if "data-hook" in attributes:
            self.hooks.append(attributes)
        if tag in self.VOID:
            return
        step = attributes.get("data-step") or (self.stack[-1]["step"] if self.stack else "page")
        language = attributes.get("lang") if tag != "html" else None
        entry = {"tag": tag, "step": step, "const": attributes.get("data-const"), "suite": attributes.get("data-suite"),
                 "lang": language, "text": []}
        if language:
            self.texts[(step, language)].append(entry["text"])
        self.stack.append(entry)

    def handle_endtag(self, tag):
        while self.stack:
            entry = self.stack.pop()
            text = "".join(entry["text"]).strip()
            if entry["const"]:
                self.constants[entry["const"]].add(text)
            if entry["suite"]:
                self.suites.add(entry["suite"])
            if entry["tag"] == tag:
                break

    def handle_data(self, data):
        for entry in self.stack:
            if entry["const"] or entry["lang"]:
                entry["text"].append(data)


class PipelinePageTest(HermeticTest):
    @classmethod
    def setUpClass(cls):
        cls.page = Page(PAGE.read_text(encoding="utf-8"))

    def test_every_hook_of_the_core_layer_is_on_the_page(self):
        layer = json.loads((REPOSITORY / "layers" / "core" / "layer.json").read_text(encoding="utf-8"))
        registered: dict[tuple, set] = defaultdict(set)
        for hook in layer["hooks"]:
            registered[(hook["script"], hook["event"], str(hook["timeout"]))].add(hook["agent"])
        shown: dict[tuple, set] = defaultdict(set)
        for hook in self.page.hooks:
            shown[(hook["data-hook"], hook["data-event"], hook["data-timeout"])] |= set(hook["data-agents"].split())
        self.assertEqual(dict(shown), dict(registered))

    def test_the_flow_constants_are_the_codes(self):
        expected = {
            "MAX_ROUNDS": str(review_evidence.MAX_ROUNDS),
            "SPLIT_LINES": str(review_evidence.SPLIT_LINES),
            "DEADLINE": str(review_gate.DEADLINE),
            "BLOCKING": ", ".join(sorted(review_common.BLOCKING)),
        }
        self.assertEqual(set(self.page.constants), set(expected))
        for name, value in expected.items():
            with self.subTest(name=name):
                self.assertEqual(self.page.constants[name], {value})

    def test_the_pre_push_suites_are_the_hooks(self):
        checks = (REPOSITORY / ".githooks" / "publication-checks").read_text(encoding="utf-8")
        self.assertEqual(self.page.suites, set(re.findall(r"^suite (\S+) ", checks, re.MULTILINE)))

    def test_every_text_is_in_both_languages(self):
        steps = {step for step, _language in self.page.texts}
        for step in steps:
            russian, english = self.page.texts[(step, "ru")], self.page.texts[(step, "en")]
            with self.subTest(step=step):
                self.assertEqual(len(russian), len(english))
                self.assertTrue(all("".join(text).strip() for text in russian + english), "an empty text")
                self.assertFalse([text for text in english if CYRILLIC.search("".join(text))], "Russian in English")

    def test_the_page_needs_no_network(self):
        self.assertEqual(self.page.resources, [])


if __name__ == "__main__":
    unittest.main()
