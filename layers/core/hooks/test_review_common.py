"""Version control adapters of the review gates: what counts as publishing, and how a workplace adapter plugs in.

Run: python3 -m unittest discover -s layers/core/hooks -p 'test_*.py'
"""

from __future__ import annotations

import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import review_common  # noqa: E402
import review_evidence  # noqa: E402
from review_common import GitAdapter, Publication, VcsAdapter, VcsRegistry  # noqa: E402


class SampleAdapter(VcsAdapter):
    names = ("vcsx",)
    root_command = ["vcsx", "root"]

    def match(self, words, directory):
        if Path(words[0]).name == "vcsx" and words[1:3] == ["pr", "publish"]:
            return Publication("vcsx", "publish", directory, words[3] if len(words) > 3 else None, None, None)
        return None

    def accepts_test_runner(self, argv):
        return Path(argv[0]).name == "vcsx" and argv[1:2] == ["test"]


def workplace_module():
    module = types.ModuleType("vcs_workplace")
    module.adapters = lambda: [SampleAdapter()]
    return module


class GitPublicationTest(unittest.TestCase):
    def parse(self, command):
        return Publication.parse(command, Path("/tmp/repo"))

    def test_gh_publishing_commands(self):
        created = self.parse("gh pr create --base main --body-file body.md")
        self.assertEqual((created.vcs, created.action, created.base), ("gh", "create", "main"))
        self.assertEqual(created.message_file, Path("/tmp/repo/body.md"))
        ready = self.parse("cd /tmp/other && gh pr ready 12")
        self.assertEqual((ready.action, ready.pr, ready.repo), ("publish", "12", Path("/tmp/other")))

    def test_drafts_and_other_commands_are_not_publications(self):
        for command in ("gh pr create --draft", "gh pr view 3", "git push", "echo 'gh pr ready'", "vcsx pr publish 7"):
            with self.subTest(command=command):
                self.assertIsNone(self.parse(command))


class WorkplaceAdapterTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(sys.modules, {"vcs_workplace": workplace_module()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_registry_adds_workplace_adapters_after_git(self):
        adapters = VcsRegistry.adapters()
        self.assertIsInstance(adapters[0], GitAdapter)
        self.assertIsInstance(VcsRegistry.for_name("vcsx"), SampleAdapter)
        self.assertIsInstance(VcsRegistry.for_name("gh"), GitAdapter)
        with self.assertRaises(ValueError):
            VcsRegistry.for_name("svn")

    def test_workplace_publication_is_found_and_its_runner_accepted(self):
        publication = Publication.parse("vcsx pr publish 7", Path("/tmp"))
        self.assertEqual((publication.vcs, publication.pr), ("vcsx", "7"))
        policy = review_evidence.RunnerPolicy()
        self.assertIsNone(policy.refusal(["vcsx", "test", "unit"]))
        self.assertIsNotNone(policy.refusal(["vcsx", "build"]))


class CoreRunnerPolicyTest(unittest.TestCase):
    def test_core_runners_and_refusals(self):
        policy = review_evidence.RunnerPolicy()
        for argv in (["pytest"], ["python3", "-m", "unittest"], ["go", "test", "./..."], ["cargo", "test"], ["npm", "run", "test"]):
            with self.subTest(argv=argv):
                self.assertIsNone(policy.refusal(argv))
        for argv in ([], ["true"], ["echo", "ok"], ["vcsx", "test"]):
            with self.subTest(argv=argv):
                self.assertIsNotNone(policy.refusal(argv))

    def test_checklist_prompt_reads_the_shipped_checklist(self):
        prompt = review_common.ReviewPrompt.from_checklist()
        self.assertIn("1.", prompt.checklist)
        self.assertNotIn("**Why:**", prompt.checklist)


if __name__ == "__main__":
    unittest.main()
