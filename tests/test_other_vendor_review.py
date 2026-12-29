"""May code go to another vendor for a review: the wizard asks once, and a "no" reaches every rule and command."""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))

from test_installer import REPOSITORY, InstallerBase  # noqa: E402
from test_support import HermeticTest  # noqa: E402

from ml_setup.detect import AgentLogin  # noqa: E402
from ml_setup.layers import Layer, LayerError, LayerStack, Renderer  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.profile import MODES, Profile  # noqa: E402
from ml_setup.wizard import Wizard  # noqa: E402

# What starts the other vendor or lets the agent do it.
COMMANDS = re.compile(r"codex exec|codex_review|codex login|claude -p|Codex ↔ Claude|Codex, Claude|Codex when signed in|в Codex я разрешаю|I allow")


class Texts:
    """Everything the setup writes for the agents to read, for one profile."""

    def __init__(self, home: Path, **answers):
        answers = {"other_vendor_review": True, **answers}
        profile = Profile(agents=["claude", "codex"], name="Ann", personal_email="a@example.org", **answers)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")], profile.language)
        renderer, layout = stack.renderer(profile.template_vars(), {}), OsLayout(home, "linux")
        self.by_name = {f"rules of {agent}, {mode}": stack.rules_text(renderer, agent, mode) for agent in profile.agents for mode in MODES}
        for path, data in stack.files(layout, renderer).items():
            if path.suffix in (".md", ".js") and ("skills" in path.parts or path.parent.name in ("phases", "workflows")):
                self.by_name[path.relative_to(home).as_posix()] = data.decode("utf-8")


class RulesTest(HermeticTest):
    def texts(self, **answers) -> dict[str, str]:
        return Texts(self.test_home, **answers).by_name

    def test_after_a_no_nothing_sends_the_code_to_the_other_vendor(self):
        for language in ("ru", "en"):
            allowed, refused = self.texts(language=language), self.texts(language=language, other_vendor_review=False)
            self.assertEqual(allowed.keys(), refused.keys())
            for name in ("rules of claude, native", "rules of claude, fast"):
                with self.subTest(language=language, name=name):
                    self.assertRegex(allowed[name], COMMANDS)
            for name, text in refused.items():
                with self.subTest(language=language, name=name):
                    self.assertNotRegex(text, COMMANDS)
                    self.assertNotIn("{{", text)

    def test_until_the_question_is_asked_the_texts_are_those_after_a_no(self):
        self.assertEqual(self.texts(other_vendor_review=None), self.texts(other_vendor_review=False))

    @unittest.skipIf(sys.platform == "win32", "a link needs a right there")
    def test_the_workflow_follows_the_answer_in_a_linked_folder_too(self):
        real = self.test_home / "dotfiles"
        real.mkdir()
        (self.test_home / ".claude").symlink_to(real)
        self.assertNotIn("codex", self.texts(other_vendor_review=False)["dotfiles/workflows/ml-review.js"])

    def test_after_a_no_both_rounds_are_code_review(self):
        for language in ("ru", "en"):
            texts = self.texts(language=language, other_vendor_review=False)
            for mode, rule in (("native", "NAT-4"), ("fast", "FAST-3")):
                line = next(line for line in texts[f"rules of claude, {mode}"].splitlines() if line.startswith(f"{rule}. "))
                with self.subTest(language=language, mode=mode):
                    self.assertIn("/code-review high", line)

    def test_a_part_stays_by_its_value_and_an_unknown_name_is_an_error(self):
        text = "a{{#x}}\n1 {{name}}{{/x}}{{^x}}2{{/x}}b"
        self.assertEqual(Renderer({"x": "yes", "name": "Ann"}, {}).render(text, "t"), "a\n1 Annb")
        self.assertEqual(Renderer({"x": "", "name": "Ann"}, {}).render(text, "t"), "a2b")
        with self.assertRaisesRegex(LayerError, "no value for x"):
            Renderer({"name": "Ann"}, {}).render(text, "t")
        for broken in ("{{#x}}a", "a{{/x}}", "{{^x}}a{{/name}}"):
            with self.subTest(broken=broken), self.assertRaisesRegex(LayerError, "has no pair"):
                Renderer({"x": "yes", "name": "Ann"}, {}).render(broken, "t")


class QuestionTest(InstallerBase):
    ANSWERS = {"name": "Ann", "personal_email": "a@example.org"}

    def build(self, sections: set[str], on_machine: tuple[str, ...], previous: Profile | None = None, **answers) -> tuple[bool, Profile]:
        """(was the question asked, the profile) for a wizard that finds `on_machine` there."""
        environment = self.environment()
        environment.tools = {name: f"/usr/bin/{name}" for name in on_machine}
        environment.claude = environment.codex = AgentLogin(False, False)  # signed in to both, both are set up without a question
        prompter, asked = AnswersPrompter({"agents": ["claude"], **answers}), []
        choose = prompter.choose
        with mock.patch.object(prompter, "choose", side_effect=lambda key, *rest: asked.append(key) or choose(key, *rest)):
            profile = Wizard(environment, prompter, previous).build(sections, [])
        return "other_vendor_review" in asked, profile

    def test_it_is_asked_only_where_another_vendor_is_there(self):
        both = ["claude", "codex"]
        for on_machine, agents, expected in ((("claude",), ["claude"], False), (("codex",), ["codex"], False), ((), both, True),
                                             (("claude", "codex"), ["claude"], True), (("claude", "codex"), ["codex"], True)):
            with self.subTest(on_machine=on_machine, agents=agents):
                asked, profile = self.build({"agents", "review", "personal"}, on_machine, agents=agents, **self.ANSWERS)
                self.assertEqual(asked, expected)
                self.assertIs(profile.other_vendor_review, True if expected else None, "yes unless the person says no; nothing unasked")

    def test_an_answers_file_that_says_no_is_always_heard(self):
        both = Profile(agents=["claude", "codex"], **self.ANSWERS)
        for sections, agents, previous in (({"agents", "review"}, ["claude"], both), (set(), ["claude"], both), ({"review"}, ["claude"], both)):
            with self.subTest(sections=sections):
                self.assertFalse(self.build(sections, ("claude",), previous, agents=agents, other_vendor_review="no")[1].other_vendor_review)

    def test_a_second_agent_installed_by_hand_is_asked_about_once_on_the_next_run(self):
        for alone, joined in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(joined=joined):
                asked, first = self.build({"agents", "review", "personal"}, (alone,), agents=[alone], **self.ANSWERS)
                self.assertFalse(asked)
                self.assertIsNone(self.build(set(), (alone,), first)[1].other_vendor_review, "still nobody to ask about")
                asked, second = self.build(set(), (alone, joined), first, other_vendor_review="no")
                self.assertTrue(asked, "without a section chosen")
                self.assertEqual((second.agents, second.other_vendor_review), ([alone], False))
                self.assertFalse(self.build(set(), (alone, joined), second)[0])

    def test_a_profile_from_before_the_question_is_asked_on_the_next_run(self):
        both = Profile(agents=["claude", "codex"], other_vendor_review=True, **self.ANSWERS)
        both.save(self.layout.config_dir)
        path = self.layout.config_dir / Profile.FILE
        path.write_text(json.dumps({key: value for key, value in json.loads(path.read_text(encoding="utf-8")).items()
                                    if key != "other_vendor_review"}), encoding="utf-8")
        older = Profile.load(self.layout.config_dir)
        self.assertIsNone(older.other_vendor_review)
        asked, profile = self.build(set(), ("claude", "codex"), older)
        self.assertTrue(asked)
        self.assertIs(profile.other_vendor_review, True, "an answers file without the answer means yes")
        profile.save(self.layout.config_dir)
        self.assertFalse(self.build(set(), ("claude", "codex"), Profile.load(self.layout.config_dir))[0])

    def test_an_agent_added_to_a_setup_of_one_is_asked_about_whatever_the_profile_says(self):
        before = Profile(agents=["claude"], other_vendor_review=True, **self.ANSWERS)
        asked, profile = self.build({"agents"}, ("claude",), before, agents=["claude", "codex"], other_vendor_review="no")
        self.assertEqual((asked, profile.other_vendor_review), (True, False))
        self.assertFalse(self.build({"agents"}, ("claude", "codex"), profile, agents=["claude"])[0], "one agent fewer is no question")

    def test_the_summary_says_that_it_was_not_asked_only_where_there_is_something_to_ask(self):
        wizard = Wizard(self.environment(), AnswersPrompter({}), None)
        profile = Profile(agents=["claude"], **self.ANSWERS)
        self.assertIn("ревью у другого вендора: еще не спрашивали", wizard.summary(profile))
        del wizard.environment.tools["codex"]
        self.assertNotIn("ревью", wizard.summary(profile))

    def test_only_an_answer_or_none_is_a_valid_value(self):
        for value in ("no", 0, 1, ""):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "other_vendor_review"):
                Profile(agents=["claude"], other_vendor_review=value, **self.ANSWERS).validate()

    def test_it_is_asked_when_the_second_agent_joins_and_not_on_every_later_run(self):
        before = Profile(agents=["claude"], **self.ANSWERS)
        asked, profile = self.build({"agents"}, ("claude",), before, agents=["claude", "codex"], other_vendor_review="no")
        self.assertTrue(asked)
        self.assertFalse(profile.other_vendor_review)
        asked, again = self.build(set(), ("claude", "codex"), profile)
        self.assertFalse(asked)
        self.assertTrue(self.build({"review"}, ("claude",), before)[0], "the person chose this very section")
        self.assertFalse(again.other_vendor_review)

    def test_the_answer_is_in_the_profile_and_the_summary(self):
        profile = Profile(agents=["claude", "codex"], other_vendor_review=False, **self.ANSWERS)
        profile.save(self.layout.config_dir)
        self.assertFalse(Profile.load(self.layout.config_dir).other_vendor_review)
        wizard = Wizard(self.environment(), AnswersPrompter({}), None)
        self.assertIn("ревью: только свой вендор", wizard.summary(profile))
        profile.other_vendor_review = True
        self.assertNotIn("ревью", wizard.summary(profile))


if __name__ == "__main__":
    unittest.main()
