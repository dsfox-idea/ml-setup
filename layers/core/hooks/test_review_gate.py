"""review_gate: which commands publish code to reviewers, and what happens without evidence."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import review_gate  # noqa: E402
from review_evidence import EvidenceError  # noqa: E402


class PullRequests:
    """Open PRs by directory (the checked-out branch) or by "directory@branch"."""

    def __init__(self, open_in: set):
        # Paths as this OS spells them: "/tmp/repo" is "\\tmp\\repo" on Windows.
        self.open_in = {self.key(Path(directory), branch or None) for directory, _, branch in
                        (str(item).partition("@") for item in open_in)}
        self.asked: list[tuple[Path, str | None]] = []

    @staticmethod
    def key(directory: Path, branch: str | None) -> str:
        return str(directory) if branch is None else f"{directory}@{branch}"

    def exists(self, directory: Path, branch: str | None = None) -> bool:
        self.asked.append((directory, branch))
        return self.key(directory, branch) in self.open_in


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

    def test_comments_keywords_wrapped_shells_and_substitutions_do_not_hide_a_publication(self):
        commands = [
            'git commit -m "x"  # commit\ngit push',
            "git status  # check\ngh pr create --fill",
            "git commit -m wip#2 && git push",
            "# Open the PR when it's ready\nURL=\"$(gh pr create --fill)\"",
            "if git diff --quiet; then git push; fi",
            "for b in a; do git push origin HEAD; done",
            "{ git push; }",
            "! git push",
            "nice bash -c 'git push'",
            "sudo sh -c 'git push'",
            "echo a | xargs -n1 sh -c 'git push'",
            "bash -c 'echo \"$(gh pr create)\"'",
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, self.missing, open_in=["/tmp/repo"])))

    def test_evidence_is_read_where_the_publication_runs(self):
        line = 'cd /work/proj && URL="$(gh pr create --title "Fix x" --body "y")"'
        self.assertEqual(review_gate.gated_directory(line, Path("/tmp/session"), PullRequests(set())), Path("/work/proj"))
        self.assertEqual(review_gate.gated_directory("git -C /c/work/repo push", Path("/tmp"), PullRequests({review_gate.windows_drive_path("/c/work/repo")})),
                         Path(review_gate.windows_drive_path("/c/work/repo")))

    def test_the_pushed_branch_decides(self):
        open_feature = PullRequests({"/tmp/repo@feature"})
        self.assertIsNotNone(review_gate.gated_directory("git push origin feature", Path("/tmp/repo"), open_feature))
        self.assertIsNotNone(review_gate.gated_directory("git push -u origin local:feature", Path("/tmp/repo"), open_feature))
        on_pr_branch = PullRequests({"/tmp/repo"})
        for command in ("git push origin v1.2", "git push origin --delete old", "git push origin :old",
                        "git push origin refs/tags/v1", "git push --dry-run"):
            with self.subTest(command=command):
                self.assertIsNone(review_gate.gated_directory(command, Path("/tmp/repo"), on_pr_branch))
        self.assertIsNotNone(review_gate.gated_directory("git push origin HEAD", Path("/tmp/repo"), on_pr_branch))

    def test_evidence_that_cannot_be_checked_blocks(self):
        for error in (EvidenceError("no HEAD"), subprocess.TimeoutExpired(["git"], 30), OSError("gone"),
                      KeyError("digest"), TypeError("a gate bug")):
            broken = mock.Mock(**{"verdict.side_effect": error})
            with self.subTest(error=type(error).__name__):
                self.assertTrue(self.denied(self.decide("gh pr create", broken)))

    def test_a_check_past_the_deadline_blocks_instead_of_timing_the_hook_out(self):
        with mock.patch.object(review_gate, "decide", side_effect=lambda payload: time.sleep(2)):
            started = time.monotonic()
            answer = review_gate.decide_in_time({"tool_name": "Bash"}, deadline=0.2)
        self.assertTrue(self.denied(answer))
        self.assertLess(time.monotonic() - started, 1.5)

    def test_slow_recognition_of_an_ordinary_push_is_not_denied(self):
        def slow(command, cwd, pull_requests=None):
            time.sleep(0.4)  # gh answering slowly for a push without a PR
            return None

        stdout = io.StringIO()
        with mock.patch.object(review_gate, "DEADLINE", 0.2), mock.patch.object(review_gate, "gated_directory", slow), \
                mock.patch.object(sys, "stdin", io.StringIO('{"tool_name": "Bash", "tool_input": {"command": "git push"}}')), \
                contextlib.redirect_stdout(stdout):
            review_gate.main()
        self.assertEqual(stdout.getvalue(), "")

    def test_slow_evidence_of_a_recognised_publication_is_denied_in_time(self):
        slow = mock.Mock(**{"verdict.side_effect": lambda: time.sleep(2)})
        started = time.monotonic()
        with mock.patch.object(review_gate, "DEADLINE", 0.2):
            answer = self.decide("gh pr create", slow)
        self.assertTrue(self.denied(answer))
        self.assertLess(time.monotonic() - started, 1.5)

    def test_a_crash_before_a_publication_is_recognised_lets_the_command_through(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(review_gate, "gated_directory", side_effect=ValueError("parser bug")), \
                mock.patch.object(sys, "stdin", io.StringIO('{"tool_name": "Bash", "tool_input": {"command": "ls"}}')), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            review_gate.main()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("parser bug", stderr.getvalue())

    def test_drafts_pushes_without_a_pr_and_mentions_pass(self):
        for command in ("gh pr create --draft", "gh pr create -d", "gh pr view", "git push", "git push --dry-run",
                        "gh pr ready 5 --undo", "echo '# not a comment' && git status",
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
