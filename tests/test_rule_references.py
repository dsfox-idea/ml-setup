"""Rule numbering of the instruction files: every rule reference points to a rule that exists.

General rules are numbered in CLAUDE.md, phase rules (PLAN-n, BUILD-n, ...) in phases/*.md; both refer to each
other by number, so a renumbering that misses a reference silently changes its meaning. The Codex rules keep the
same numbers with gaps and are read alone, so their references must resolve inside them.
The rules of a mode have numbers of their own (NAT-n, FAST-n). Checked on what the layers render for several profiles in
every mode, with and without a sample workplace layer.

Run: python3 -m unittest discover -s tests
"""

from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import sys

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

from ml_setup.layers import Layer, LayerStack  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.profile import MODES, Profile  # noqa: E402

PHASE_PREFIXES = {"plan": "PLAN", "build": "BUILD", "review": "REV", "publish": "PUB", "corporate": "CORP"}

# The texts are Russian or English: the stem of "rule" ("pravil-", then any case ending; "rule", "rules"), "and",
# "...".
STEM = "\u043f\u0440\u0430\u0432\u0438\u043b"
ENDINGS = {"o": "\u043e", "u": "\u0443", "om": "\u043e\u043c", "a": "\u0430"}
RULE_STEM = "(?:[\u041f" + STEM[0] + "]" + STEM[1:] + "[\u0430-\u044f\u0451]*|[Rr]ules?)"
AND = "\u0438"
ELLIPSIS = "\u2026"
CYRILLIC = "[\u0400-\u04ff]"

NAMED_ID = r"(?:PLAN|BUILD|REV|PUB|CORP|NAT|FAST)-\d+"  # of a phase or of a mode
RULE_ID = rf"(?:{NAMED_ID}|\d+)"
SEPARATOR = rf"(?:\s*,\s*|\s+(?:{AND}|and)\s+|\s*(?:{ELLIPSIS}|\.\.\.)\s*)"
NUMBERED_REFERENCE = re.compile(rf"{RULE_STEM}\s+({RULE_ID}(?:{SEPARATOR}{RULE_ID})*)\b")
STANDALONE_ID = re.compile(rf"\b{NAMED_ID}\b")
DEFINITION = re.compile(rf"^\s*({RULE_ID})\.\s", re.M)


class RuleText:
    """The rule part of one instruction file: which rules it defines and which it refers to."""

    def __init__(self, path: Path, text: str | None = None):
        self.path = path
        self.text = path.read_text(encoding="utf-8") if text is None else text

    def definitions(self) -> list[str]:
        return DEFINITION.findall(self.text)

    def references(self) -> list[tuple[int, str]]:
        """(line number, rule id) for every rule id this text mentions outside its own definitions."""
        found: list[tuple[int, str]] = []
        for number, line in enumerate(self.text.splitlines(), start=1):
            body = DEFINITION.sub("", line, count=1)
            ids = [rule_id for match in NUMBERED_REFERENCE.finditer(body) for rule_id in re.findall(RULE_ID, match.group(1))]
            ids += STANDALONE_ID.findall(body)
            found += [(number, rule_id) for rule_id in dict.fromkeys(ids)]
        return found

    def misnumbered(self) -> list[str]:
        """The prefixes ("" for the general rules) whose numbers repeat or go back."""
        numbers: dict[str, list[int]] = {}
        for rule_id in self.definitions():
            prefix, _, number = rule_id.rpartition("-")
            numbers.setdefault(prefix, []).append(int(number))
        return [prefix for prefix, found in numbers.items() if found != sorted(set(found))]

    def references_by_rule(self) -> dict[str, list[str]]:
        return {rule.group(1): sorted({rule_id for _number, rule_id in RuleText(self.path, line).references()})
                for line in self.text.splitlines() if (rule := DEFINITION.match(line))}

    def dangling(self, known: set[str]) -> list[str]:
        return [f"{self.path.name}:{number}: {rule_id}" for number, rule_id in self.references() if rule_id not in known]


class ReferenceParserTest(HermeticTest):
    """The parser itself, so that a regex that matches nothing cannot pass the checks below."""

    @staticmethod
    def rule(ending: str, capital: bool = False) -> str:
        word = STEM + ENDINGS[ending]
        return "\u041f" + word[1:] if capital else word

    def references(self, line: str) -> list[str]:
        rule_text = RuleText.__new__(RuleText)
        rule_text.path, rule_text.text = Path("parser-sample.md"), line
        return [rule_id for _number, rule_id in rule_text.references()]

    def test_every_case_form_and_list_shape(self):
        self.assertEqual(self.references(f"({self.rule('o')} 23)"), ["23"])
        self.assertEqual(self.references(f"{self.rule('o', capital=True)} 16 matters"), ["16"])
        self.assertEqual(self.references(f"{self.rule('u')} 36, {self.rule('om')} 13"), ["36", "13"])
        self.assertEqual(self.references(f"{self.rule('a')} PUB-1, 9, PUB-3 {AND} 37."), ["PUB-1", "9", "PUB-3", "37"])
        self.assertEqual(self.references(f"(PUB-4{ELLIPSIS}PUB-12)"), ["PUB-4", "PUB-12"])
        self.assertEqual(self.references(f"NAT-7. {self.rule('o')} NAT-4, FAST-2{ELLIPSIS}FAST-4"), ["NAT-4", "FAST-2", "FAST-4"])

    def test_english_forms(self):
        self.assertEqual(self.references("(rule 23)"), ["23"])
        self.assertEqual(self.references("Rule 16 takes precedence"), ["16"])
        self.assertEqual(self.references("rules PUB-1, 9, PUB-3 and 37."), ["PUB-1", "9", "PUB-3", "37"])
        self.assertEqual(self.references("the rule of the system prompt"), [])

    def test_definitions_and_words_without_numbers_are_not_references(self):
        self.assertEqual(self.references(f"38. {self.rule('o')}"), [])
        self.assertEqual(self.references(f"BUILD-4. {self.rule('a')} code"), [])
        self.assertEqual(self.references(f"{self.rule('o')} system prompt"), [])

    def test_a_number_that_repeats_or_goes_back_is_named(self):
        for text, named in (("1. a\n3. b\nNAT-1. c\nNAT-2. d", []), ("NAT-1. a\nNAT-1. b", ["NAT"]),
                            ("1. a\nPUB-2. b\nPUB-1. c", ["PUB"]), ("2. a\n2. b", [""])):
            self.assertEqual(RuleText(Path("sample.md"), text).misnumbered(), named, text)


SCENARIOS = {
    "core, male": (Profile(agents=["claude", "codex"], name="Ann", personal_email="a@example.org", address_form="male"), []),
    "core, neutral, no work email": (Profile(agents=["claude"], name="Ann", personal_email="a@example.org"), []),
    "core + workplace": (
        Profile(agents=["claude", "codex"], name="Ann", personal_email="a@example.org", work_email="a@work.example",
                address_form="female", layer_answers={"sample-workplace": {"login": "ann"}}),
        [REPOSITORY / "tests" / "fixtures" / "workplace-layer"],
    ),
    "core, English, male": (Profile(agents=["claude", "codex"], name="Ann", personal_email="a@example.org",
                                    address_form="male", language="en"), []),
    # A layer without an English version keeps its Russian texts next to the English core.
    "core + workplace, English": (
        Profile(agents=["claude", "codex"], name="Ann", personal_email="a@example.org", work_email="a@work.example",
                address_form="female", language="en", layer_answers={"sample-workplace": {"login": "ann"}}),
        [REPOSITORY / "tests" / "fixtures" / "workplace-layer"],
    ),
}


class Rendered:
    """What the layers write for one profile in one mode: the rules of each agent and the phase files."""

    def __init__(self, profile: Profile, extra: list[Path], mode: str = "classic"):
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(path) for path in extra]],
                           profile.language)
        renderer = stack.renderer(profile.template_vars(), profile.layer_answers)
        layout = OsLayout(Path(tempfile.gettempdir()).resolve() / "rule-references-home", "linux")
        self.claude = RuleText(Path(f"CLAUDE.md ({mode}, {profile.language})"), stack.rules_text(renderer, "claude", mode))
        self.codex = RuleText(Path(f"AGENTS.md ({mode}, {profile.language})"), stack.rules_text(renderer, "codex", mode))
        files = stack.files(layout, renderer)
        phase_dir = layout.resolve("claude:phases/x").parent
        self.phases = {path.stem: RuleText(path, data.decode("utf-8")) for path, data in files.items() if path.parent == phase_dir}
        self.all_text = "\n".join([self.claude.text, self.codex.text, *[text.text for text in self.phases.values()]])


class RuleReferencesTest(HermeticTest):
    @staticmethod
    def scenarios() -> list[Rendered]:
        return [Rendered(replace(profile, other_vendor_review=vendor), extra, mode)
                for profile, extra in SCENARIOS.values() for mode in MODES for vendor in (True, False)]

    @staticmethod
    def known(rendered: Rendered) -> set[str]:
        return set(rendered.claude.definitions()).union(*(set(text.definitions()) for text in rendered.phases.values()))

    def test_no_template_braces_survive(self):
        for rendered in self.scenarios():
            self.assertNotIn("{{", rendered.all_text)

    # A removed rule leaves its number unused, so references to the rules that stay keep their meaning.
    def test_the_rules_of_an_agent_are_numbered_in_order(self):
        for rendered in self.scenarios():
            for text in (rendered.claude, rendered.codex):
                self.assertTrue(text.definitions(), text.path.name)
                self.assertEqual(text.misnumbered(), [], text.path.name)

    def test_each_phase_file_numbers_its_own_prefix_in_order(self):
        for rendered in self.scenarios():
            for name, text in rendered.phases.items():
                prefix = PHASE_PREFIXES[name]
                ids = text.definitions()
                self.assertTrue(ids, name)
                self.assertTrue(all(rule_id.startswith(f"{prefix}-") for rule_id in ids), name)
                self.assertEqual(text.misnumbered(), [], name)

    def test_references_in_claude_rules_and_phase_files_resolve(self):
        for rendered in self.scenarios():
            known = self.known(rendered)
            dangling = [entry for text in (rendered.claude, *rendered.phases.values()) for entry in text.dangling(known)]
            self.assertEqual(dangling, [])

    def test_codex_rules_resolve_inside_themselves_and_keep_the_numbers(self):
        for rendered in self.scenarios():
            mirrored = rendered.codex.definitions()
            self.assertEqual(rendered.codex.dangling(set(mirrored)), [])
            self.assertEqual(sorted(set(mirrored) - self.known(rendered)), [], rendered.codex.path.name)

    # Rules whose Codex text once drifted from Claude's into the opposite behaviour: they must stay word for word.
    SAME_TEXT = ("13", "23", "29", "PUB-2", "PUB-3")

    @staticmethod
    def rule(texts: list[RuleText], rule_id: str) -> str:
        lines = [line for text in texts for line in text.text.splitlines() if line.startswith(f"{rule_id}. ")]
        return lines[0] if lines else ""

    def test_rules_that_drifted_say_the_same_for_codex(self):
        for name, (profile, extra) in SCENARIOS.items():
            rendered = Rendered(profile, extra)
            for rule_id in self.SAME_TEXT:
                with self.subTest(scenario=name, rule=rule_id):
                    claude = self.rule([rendered.claude, *rendered.phases.values()], rule_id)
                    self.assertTrue(claude)
                    self.assertEqual(self.rule([rendered.codex], rule_id), claude)

    def test_identity_and_address_follow_the_profile(self):
        rendered = Rendered(*SCENARIOS["core + workplace"])
        self.assertIn("a@work.example", rendered.phases["publish"].text)
        self.assertIn("женщина", rendered.claude.text)
        self.assertIn("PUB-4.", rendered.phases["publish"].text)
        neutral = Rendered(*SCENARIOS["core, neutral, no work email"])
        self.assertNotIn("О пользователе", neutral.claude.text)
        self.assertIn("the email a@example.org", neutral.phases["publish"].text)

    def test_english_rules_are_english_and_leave_out_the_russian_address(self):
        english = Rendered(*SCENARIOS["core, English, male"])
        for text in (english.claude, english.codex, *english.phases.values()):
            self.assertIsNone(re.search(CYRILLIC, text.text), text.path.name)
        self.assertNotIn("42", english.claude.definitions())
        self.assertIn("the email a@example.org", english.phases["publish"].text)

    def test_english_rules_say_what_the_russian_ones_say(self):
        """The same rules, numbers and references in both languages: a rule added to one must reach the other."""
        for mode in MODES:
            russian, english = (Rendered(*SCENARIOS[name], mode) for name in ("core, male", "core, English, male"))
            self.assertEqual(russian.phases.keys(), english.phases.keys())
            for ru_text, en_text in [(russian.claude, english.claude), (russian.codex, english.codex),
                                     *[(russian.phases[name], english.phases[name]) for name in russian.phases]]:
                self.assertEqual([rule for rule in ru_text.definitions() if rule != "42"], en_text.definitions(), ru_text.path.name)
                references = {rule: ids for rule, ids in ru_text.references_by_rule().items() if rule != "42"}
                self.assertEqual(references, en_text.references_by_rule(), ru_text.path.name)


class OutdatedPromptingTest(HermeticTest):
    """Prompting habits of older models that Opus 5.5 over-applies (rules audit, #385): capitals, prose that steers
    thinking depth, a list of banned phrases; and rule 24 asks for a line on progress after a long silence."""

    FILES = ("core.md", "core.en.md", "codex.md", "codex.en.md")

    def test_no_rule_leaves_a_command_to_the_person(self):
        for path in sorted((REPOSITORY / "layers/core").rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            for phrase in ("выполняю его я сам", "I run it myself", "Попроси человека добавить"):
                self.assertNotIn(phrase, text, path)

    def test_the_rules_carry_no_outdated_prompting(self):
        for name in self.FILES:
            text = (REPOSITORY / "layers" / "core" / "rules" / name).read_text(encoding="utf-8")
            with self.subTest(name=name):
                self.assertNotRegex(text, r"НИКОГДА|NEVER")
                self.assertNotIn("Do not loop in reasoning", text)
                self.assertNotIn("delve", text)
                rule = next(line for line in text.splitlines() if line.startswith("24. "))
                self.assertRegex(rule, r"долго идёт без сообщений|долго идет без сообщений|runs long without a message")
                self.assertRegex(rule, r"одна строка о ходе|one line on progress", "the rule says what to do, not only when")


if __name__ == "__main__":
    unittest.main()
