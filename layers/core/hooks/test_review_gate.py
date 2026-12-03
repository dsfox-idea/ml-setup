"""review_gate: which commands publish code to reviewers, and what happens without evidence."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import review_gate  # noqa: E402
from review_evidence import EvidenceError  # noqa: E402


class PullRequests:
    def __init__(self, open_in: set[Path]):
        self.open_in = open_in
        self.asked: list[Path] = []

    def exists(self, directory: Path) -> bool:
        self.asked.append(directory)
        return directory in self.open_in


class ReviewGateTest(unittest.TestCase):
    def decide(self, command, evidence, open_in=(), tool="Bash", key="command") -> dict | None:
        payload = {"tool_name": tool, "tool_input": {key: command}, "cwd": "/tmp/repo"}
        with mock.patch.object(review_gate, "Repository"), mock.patch.object(review_gate, "Evidence", return_value=evidence):
            return review_gate.decide(payload, PullRequests({Path(path) for path in open_in}))

    @staticmethod
    def denied(answer: dict | None) -> bool:
        return bool(answer) and answer["hookSpecificOutput"]["permissionDecision"] == "deny"

    def setUp(self):
        self.missing = mock.Mock(**{"verdict.return_value": mock.Mock(passed=False, problems=["нет ревью"], warnings=[])})
        self.present = mock.Mock(**{"verdict.return_value": mock.Mock(passed=True, problems=[], warnings=[])})

    def test_publishing_without_evidence_is_denied(self):
        for command in ("gh pr create --fill", "gh pr ready 12", "x=`gh pr create -t a -b b`", 'echo "$(gh pr ready)"',
                        "cd /tmp/other && sudo -u ann gh pr create", "env -i gh pr create"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, self.missing)))
        self.assertTrue(self.denied(self.decide("git push", self.missing, open_in=["/tmp/repo"])))
        self.assertTrue(self.denied(self.decide("git -C ../pr push origin HEAD", self.missing, open_in=["/tmp/repo/../pr"])))
        self.assertTrue(self.denied(self.decide(["git", "push"], self.missing, ["/tmp/repo"], "exec_command", "cmd")))

    def test_evidence_that_cannot_be_checked_blocks(self):
        for error in (EvidenceError("no HEAD"), subprocess.TimeoutExpired(["git"], 30), OSError("gone")):
            broken = mock.Mock(**{"verdict.side_effect": error})
            with self.subTest(error=type(error).__name__):
                self.assertTrue(self.denied(self.decide("gh pr create", broken)))

    def test_drafts_pushes_without_a_pr_and_mentions_pass(self):
        for command in ("gh pr create --draft", "gh pr create -d", "gh pr view", "git push", "git push --dry-run",
                        "git commit -m 'never `gh pr create` here'", "echo 'gh pr ready'", "git status"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.missing, open_in=[] if "push" in command else ["/tmp/repo"]))
        self.assertIsNone(self.decide("git push --dry-run", self.missing, open_in=["/tmp/repo"]))
        self.assertIsNone(self.decide("gh pr create", self.present))
        self.assertIsNone(self.decide("git push", self.present, open_in=["/tmp/repo"]))
        self.assertIsNone(self.decide("gh pr create", self.missing, tool="Read"))

    def test_only_a_push_asks_github_about_the_branch(self):
        pull_requests = PullRequests(set())
        review_gate.gated_directory("git status && gh pr view && make test", Path("/tmp/repo"), pull_requests)
        self.assertEqual(pull_requests.asked, [])


if __name__ == "__main__":
    unittest.main()
