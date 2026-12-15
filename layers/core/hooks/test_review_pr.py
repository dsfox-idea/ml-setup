"""review_pr.py: a review the person asks for runs the publication's engine and records nothing."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest  # noqa: E402

import review_common  # noqa: E402
import review_evidence  # noqa: E402
import review_pr  # noqa: E402
from review_common import GitAdapter, PrSource, VcsAdapter  # noqa: E402


def git(*argv: str, cwd: Path) -> str:
    return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *argv], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


class Clone:
    """A clone of a bare origin with `a.py` on main, origin/HEAD set."""

    def __init__(self, top: Path):
        git("init", "--bare", "-q", "-b", "main", str(top / "origin.git"), cwd=top)
        git("clone", "-q", str(top / "origin.git"), "work", cwd=top)
        self.path = top / "work"
        self.commit("a.py", "x = 1\n", "base")
        git("push", "-q", "origin", "HEAD:main", cwd=self.path)
        git("remote", "set-head", "origin", "main", cwd=self.path)

    def commit(self, name: str, content: str, message: str) -> str:
        (self.path / name).write_text(content)
        git("add", "-A", cwd=self.path)
        git("commit", "-qm", message, cwd=self.path)
        return git("rev-parse", "HEAD", cwd=self.path).strip()


class OnRequestTest(HermeticTest):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.top = Path(directory.name).resolve()
        self.clone = Clone(self.top)
        self.seen: dict = {}
        reviewer = mock.Mock(label="R", cost_usd=0, warnings=[])

        def review_and_prove(description, patch, cwd, scratch=None, carried=(), deadline=None):
            self.seen.update(description=description, patch=patch, files={p.name: p.read_text() for p in Path(cwd).glob("*.py")})
            return {"summary": "looked", "findings": [{"priority": "P2", "file": "b.py", "line": 1, "title": "slow",
                                                       "body": "when large", "proof": {}}]}

        reviewer.review_and_prove.side_effect = review_and_prove
        self.reviewer = reviewer
        patcher = mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=reviewer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def review(self, *arguments: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = review_pr.main([*arguments, "--repo", str(self.clone.path)])
        return code, out.getvalue(), err.getvalue()

    def assertNoReceipts(self):
        self.assertFalse((review_evidence.gate_dir() / "receipts").exists())


class GitHubPrTest(OnRequestTest):
    def setUp(self):
        super().setUp()
        work = self.clone.path
        git("switch", "-q", "-c", "feature", cwd=work)
        self.head = self.clone.commit("b.py", "y = 2\n", "add b")
        git("push", "-q", "origin", "HEAD:refs/pull/7/head", cwd=work)
        git("switch", "-q", "main", cwd=work)
        self.clone.commit("c.py", "z = 3\n", "main moves on")  # after the fork: not part of the PR
        git("push", "-q", "origin", "HEAD:main", cwd=work)
        git("reset", "-q", "--hard", "HEAD~1", cwd=work)
        real_run = review_common.run

        def run(args, cwd, timeout=300, env=None):
            if args[:3] == ["gh", "pr", "view"]:
                data = {"title": "Add b", "body": "b holds y", "baseRefName": "main", "headRefOid": self.head}
                return subprocess.CompletedProcess(args, 0, json.dumps(data), "")
            return real_run(args, cwd, timeout, env)

        patcher = mock.patch.object(review_common, "run", run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_pr_is_reviewed_at_its_head_without_touching_the_working_copy(self):
        (self.clone.path / "a.py").write_text("x = 'local edit'\n")  # the person's own uncommitted work
        code, out, _ = self.review("7")
        self.assertEqual(code, 0)
        self.assertIn("+y = 2", self.seen["patch"])
        self.assertNotIn("c.py", self.seen["patch"], "only the PR's own changes, from the merge base")
        self.assertIn("b holds y", self.seen["description"])
        self.assertEqual(self.seen["files"].get("b.py"), "y = 2\n", "the reviewer reads the PR's code")
        self.assertIn("#1 P2 b.py:1 — slow", out)
        self.assertEqual((self.clone.path / "a.py").read_text(), "x = 'local edit'\n")
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.clone.path).strip(), "main")
        self.assertNoReceipts()

    def test_a_requirements_file_replaces_the_description(self):
        ticket = self.top / "ticket.md"
        ticket.write_text("the ticket says y must be 3\n")
        self.assertEqual(self.review("7", "--requirements", str(ticket))[0], 0)
        self.assertIn("y must be 3", self.seen["description"])
        self.assertNotIn("b holds y", self.seen["description"])

    def test_a_target_that_is_no_pr_reference_is_refused(self):
        code, _, err = self.review("feature-x")
        self.assertEqual(code, 1)
        self.assertIn("not a PR number or link", err)
        self.reviewer.review_and_prove.assert_not_called()


class PrLinkTest(HermeticTest):
    def number(self, target: str, remote: str = "git@github.com:Owner/Repo.git") -> str | None:
        with mock.patch.object(review_common, "run",
                               return_value=subprocess.CompletedProcess([], 0, remote + "\n", "")):
            return GitAdapter().pr_number(Path("."), target)

    def test_numbers_and_links_of_the_same_repository(self):
        self.assertEqual(self.number("7"), "7")
        self.assertEqual(self.number("#12"), "12")
        self.assertEqual(self.number("https://github.com/owner/repo/pull/5/files"), "5")
        self.assertEqual(self.number("https://github.com/Owner/Repo/pull/5", "https://github.com/Owner/Repo"), "5")
        self.assertIsNone(self.number("12345abc"))

    def test_a_link_to_another_repository_names_both(self):
        with self.assertRaisesRegex(RuntimeError, "other/thing.*Owner/Repo"):
            self.number("https://github.com/other/thing/pull/5")


class BranchTest(OnRequestTest):
    def test_the_branch_is_reviewed_with_its_commit_messages(self):
        git("switch", "-q", "-c", "work", cwd=self.clone.path)
        self.clone.commit("b.py", "y = 2\n", "Add b for the report")
        code, out, _ = self.review()
        self.assertEqual(code, 0)
        self.assertIn("+y = 2", self.seen["patch"])
        self.assertIn("Add b for the report", self.seen["description"])
        self.assertIn("R: looked", out)
        self.assertNoReceipts()

    def test_uncommitted_changes_are_refused(self):
        git("switch", "-q", "-c", "work", cwd=self.clone.path)
        self.clone.commit("b.py", "y = 2\n", "add b")
        (self.clone.path / "b.py").write_text("y = 3\n")
        code, _, err = self.review()
        self.assertEqual(code, 1)
        self.assertIn("commit first", err)

    def test_a_branch_without_changes_is_nothing_to_review(self):
        code, _, err = self.review()
        self.assertEqual(code, 1)
        self.assertIn("no changes to review", err)


class InPlaceAdapter(VcsAdapter):
    """A system without throwaway copies (as arc): the PR is checked out in the working copy itself."""

    names = ("fake",)

    def __init__(self, patch: str):
        self.patch_text, self.calls = patch, []

    def status_command(self, untracked: bool) -> list[str]:
        return GitAdapter().status_command(untracked)

    def default_base(self, root: Path) -> str:
        return "main"

    def head_command(self) -> list[str]:
        return ["git", "rev-parse", "HEAD"]

    def pr_number(self, root: Path, target: str) -> str | None:
        return target

    def pr_source(self, root: Path, number: str) -> PrSource:
        return PrSource("T", "D", self.patch_text, None)

    def pr_checkout(self, root: Path, number: str) -> str:
        self.calls.append(("checkout", number))
        return "saved-branch"

    def pr_restore(self, root: Path, saved: str) -> None:
        self.calls.append(("restore", saved))


class InPlaceTest(OnRequestTest):
    def setUp(self):
        super().setUp()
        work = self.clone.path
        patch = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        self.adapter = InPlaceAdapter(patch)
        original = review_pr.OnRequestReview.__init__

        def init(review, path):
            original(review, path)
            review.adapter = self.adapter

        patcher = mock.patch.object(review_pr.OnRequestReview, "__init__", init)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.work = work

    def test_a_dirty_copy_is_refused_before_any_checkout(self):
        (self.work / "a.py").write_text("x = 'mine'\n")
        code, _, err = self.review("42")
        self.assertEqual(code, 1)
        self.assertIn("uncommitted changes", err)
        self.assertIn("a.py", err)
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual((self.work / "a.py").read_text(), "x = 'mine'\n")

    def test_the_copy_is_restored_after_the_review(self):
        self.assertEqual(self.review("42")[0], 0)
        self.assertEqual(self.adapter.calls, [("checkout", "42"), ("restore", "saved-branch")])

    def test_the_copy_is_restored_when_the_review_fails_or_is_interrupted(self):
        for error in (subprocess.TimeoutExpired("codex", 1), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                self.adapter.calls.clear()
                self.reviewer.review_and_prove.side_effect = error
                if isinstance(error, KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.review("42")
                else:
                    self.assertEqual(self.review("42")[0], 1)
                self.assertEqual(self.adapter.calls, [("checkout", "42"), ("restore", "saved-branch")])
