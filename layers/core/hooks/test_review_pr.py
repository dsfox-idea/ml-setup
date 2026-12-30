"""review_pr.py: a review the person asks for runs the publication's engine and records nothing."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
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

    def limit(self, other) -> None:
        self.reviewer.label = "Codex (gpt)"
        self.reviewer.review_and_prove.side_effect = review_common.LimitReached("resets at five")
        self.enterContext(mock.patch.object(review_evidence.ReviewerChoice, "instead_of", return_value=other))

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
        self.base = git("rev-parse", "HEAD", cwd=work).strip()
        git("push", "-q", "origin", "HEAD:main", cwd=work)
        git("reset", "-q", "--hard", "HEAD~1", cwd=work)
        real_run = review_common.run
        self.gh_calls, self.fork = [], None

        def run(args, cwd, timeout=300, env=None):
            if args[:3] == ["gh", "pr", "view"]:
                self.gh_calls.append(args)
                data = {"title": "Add b", "body": "b holds y", "baseRefName": "main", "baseRefOid": self.base,
                        "headRefOid": self.head}
                return subprocess.CompletedProcess(args, 0, json.dumps(data), "")
            if args[:2] == ["gh", "api"]:
                self.gh_calls.append(args)
                tips = args[4].rsplit("/", 1)[1].split("...")
                return subprocess.CompletedProcess(args, 0, self.fork or git("merge-base", *tips, cwd=self.top / "origin.git"), "")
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
        self.assertIn("-R", self.gh_calls[0], "gh asks origin's repository, the one git fetches from")

    def test_a_clone_with_a_part_of_the_history_reviews_a_pr_that_forked_before_it(self):
        thin = self.top / "thin"
        git("clone", "-q", "--depth", "1", f"file://{(self.top / 'origin.git').as_posix()}", str(thin), cwd=self.top)
        self.enterContext(mock.patch.object(GitAdapter, "origin", return_value="github.com/Owner/Repo"))  # it is a folder here
        before = [git(*command, cwd=thin) for command in (("log", "--oneline", "--all"), ("branch", "-a"), ("status", "--porcelain"))]
        self.clone.path = thin
        code, _, err = self.review("7")
        self.assertEqual(code, 0, err)
        self.assertIn("+y = 2", self.seen["patch"])
        self.assertNotIn("c.py", self.seen["patch"], "only the PR's own changes, from the merge base")
        self.assertEqual(self.gh_calls[-1][:5], ["gh", "api", "--hostname", "github.com", f"repos/Owner/Repo/compare/{self.base}...{self.head}"])
        after = [git(*command, cwd=thin) for command in (("log", "--oneline", "--all"), ("branch", "-a"), ("status", "--porcelain"))]
        self.assertEqual(after, before, "the clone shows the same history and branches")

    def test_a_clone_that_has_only_the_tips_of_the_branches_gets_the_commit_the_pr_forked_at(self):
        git("push", "-q", "origin", "feature", cwd=self.clone.path)
        thin = self.top / "thin"
        git("clone", "-q", "--depth", "1", "--no-single-branch", f"file://{(self.top / 'origin.git').as_posix()}", str(thin), cwd=self.top)
        self.enterContext(mock.patch.object(GitAdapter, "origin", return_value="github.com/Owner/Repo"))
        before = git("log", "--oneline", "--all", cwd=thin)
        self.clone.path = thin
        code, _, err = self.review("7")
        self.assertEqual(code, 0, err)
        self.assertIn("+y = 2", self.seen["patch"])
        self.assertNotIn("c.py", self.seen["patch"])
        self.assertEqual(git("log", "--oneline", "--all", cwd=thin), before)

    def test_an_answer_that_is_no_commit_id_reaches_no_git_command(self):
        written = self.top / "written"
        thin = self.top / "thin"
        git("clone", "-q", "--depth", "1", f"file://{(self.top / 'origin.git').as_posix()}", str(thin), cwd=self.top)
        self.clone.path = thin
        self.enterContext(mock.patch.object(GitAdapter, "origin", return_value="github.com/Owner/Repo"))
        self.head, head = f"--output={written}", self.head
        self.assertIn("no commit id", self.review("7")[2])
        self.head, self.fork = head, f"--output={written}"
        self.assertIn("no commit id", self.review("7")[2])
        self.assertFalse(written.exists())
        self.reviewer.review_and_prove.assert_not_called()

    def test_a_whole_clone_asks_git_for_the_merge_base(self):
        self.assertEqual(self.review("7")[0], 0)
        self.assertEqual([call[1] for call in self.gh_calls], ["pr"])

    def test_a_document_after_the_code_does_not_join_its_last_line(self):
        work = self.clone.path
        git("switch", "-q", "feature", cwd=work)
        self.clone.commit("a.md", "about\n", "a document, before the code in git's order")
        self.head = self.clone.commit("b.py", "y = 2\nz = 3\n", "the code comes last")
        git("push", "-q", "origin", "HEAD:refs/pull/7/head", cwd=work)
        git("switch", "-q", "main", cwd=work)
        self.assertEqual(self.review("7")[0], 0)
        self.assertIn("+z = 3\ndiff --git a/a.md", self.seen["patch"])

    def test_the_projects_git_hooks_do_not_run_on_the_prs_code(self):
        hooks = self.top / "hooks"
        hooks.mkdir()
        marker = self.top / "hook-ran"
        (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        (hooks / "post-checkout").chmod(0o755)
        git("config", "core.hooksPath", str(hooks), cwd=self.clone.path)
        self.assertEqual(self.review("7")[0], 0)
        self.assertFalse(marker.exists())

    def test_a_requirements_file_replaces_the_description(self):
        ticket = self.top / "ticket.md"
        ticket.write_text("the ticket says y must be 3\n")
        self.assertEqual(self.review("7", "--requirements", str(ticket))[0], 0)
        self.assertIn("y must be 3", self.seen["description"])
        self.assertNotIn("b holds y", self.seen["description"])

    def test_a_target_that_is_no_pr_reference_is_refused(self):
        for target in ("feature-x", "feature", "main...feature", "..feature", "main..", "HEAD:a.py", "abc123", "refs/heads/feature"):
            with self.subTest(target=target):
                code, _, err = self.review(target)
                self.assertEqual(code, 1)
                self.assertIn("not a PR number or link", err)
                self.assertIn("<from>..<to>", err, "it says what works")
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
        self.assertEqual(self.number("https://github.com/Owner/Repo/pull/5", "ssh://git@github.com:22/Owner/Repo.git"), "5")
        self.assertIsNone(self.number("12345abc"))

    def origin(self, remote: str, hosts: dict | None = None) -> str:
        def run(args, cwd, timeout=300, env=None):
            if args[0] == "ssh":
                return subprocess.CompletedProcess(args, 0, f"user git\nhostname {(hosts or {}).get(args[-1], args[-1].split('@')[-1])}\n", "")
            return subprocess.CompletedProcess(args, 0, remote + "\n", "")

        with mock.patch.object(review_common, "run", run):
            self.assertEqual(GitAdapter().pr_number(Path("."), "https://github.com/owner/repo/pull/5") if hosts != {} else "5", "5")
            return GitAdapter().origin(Path("."))

    def test_github_through_ssh_is_github(self):
        for remote in ("ssh://git@ssh.github.com:443/Owner/Repo.git", "git@ssh.github.com:Owner/Repo.git", "git@github.com:Owner/Repo"):
            self.assertEqual(self.origin(remote), "github.com/Owner/Repo", remote)
        for name in ("github.com", "ssh.github.com"):  # an alias of ~/.ssh/config, on either port
            for remote in ("git@github-work:Owner/Repo.git", "ssh://git@github-work/Owner/Repo.git"):
                self.assertEqual(self.origin(remote, {"git@github-work": name}), "github.com/Owner/Repo", remote)
        for remote, host in (("git@ghe.example.org:Owner/Repo.git", "ghe.example.org"), ("https://ssh.github.com/Owner/Repo", "ssh.github.com"),
                             ("git@ssh.github.com.example.org:Owner/Repo.git", "ssh.github.com.example.org"),
                             ("ssh://git@ghe.example.org:443/Owner/Repo.git", "ghe.example.org")):
            self.assertEqual(self.origin(remote, {}), f"{host}/Owner/Repo", remote)

    def test_a_link_to_another_repository_names_both(self):
        with self.assertRaisesRegex(RuntimeError, "other/thing.*Owner/Repo"):
            self.number("https://github.com/other/thing/pull/5")
        with self.assertRaisesRegex(RuntimeError, "ghe.example.org/Owner/Repo.*github.com/Owner/Repo"):
            self.number("https://ghe.example.org/Owner/Repo/pull/5")


class CommitsTest(OnRequestTest):
    def setUp(self):
        super().setUp()
        git("switch", "-q", "-c", "work", cwd=self.clone.path)
        self.first = self.clone.commit("b.py", "y = 2\n", "Add b for the report")
        self.second = self.clone.commit("c.py", "z = 3\n", "Add c for the chart")

    def test_one_commit_is_reviewed_with_its_message_as_it_was(self):
        (self.clone.path / "a.py").write_text("x = 'local edit'\n")
        # Digits only are a PR number, and one hash in thirty starts with seven of them.
        short = next(self.first[:length] for length in range(7, 41) if not self.first[:length].isdigit())
        for target in (self.first, short, short.upper(), "HEAD~1", "HEAD^"):
            with self.subTest(target=target):
                code, _, err = self.review(target)
                self.assertEqual(code, 0, err)
                self.assertIn("+y = 2", self.seen["patch"])
                self.assertNotIn("c.py", self.seen["patch"])
                self.assertIn("Add b for the report", self.seen["description"])
                self.assertNotIn("Add c", self.seen["description"])
                self.assertEqual(sorted(self.seen["files"]), ["a.py", "b.py"], "the code of that commit")
        self.assertEqual((self.clone.path / "a.py").read_text(), "x = 'local edit'\n")
        self.assertNoReceipts()

    def test_a_range_is_reviewed_with_its_messages(self):
        git("switch", "-q", "main", cwd=self.clone.path)
        self.clone.commit("d.py", "w = 4\n", "main moves on")
        for target in ("main..work", f"{self.first}~1..{self.second}"):
            with self.subTest(target=target):
                self.assertEqual(self.review(target)[0], 0)
                for part in ("+y = 2", "+z = 3"):
                    self.assertIn(part, self.seen["patch"])
                self.assertNotIn("d.py", self.seen["patch"], "what the other side did is not of the range")
                for part in ("Add b for the report", "Add c for the chart"):
                    self.assertIn(part, self.seen["description"])

    def test_a_merge_is_read_against_its_first_parent_and_the_first_commit_whole(self):
        git("switch", "-q", "main", cwd=self.clone.path)
        self.clone.commit("d.py", "w = 4\n", "main moves on")
        git("merge", "-q", "--no-ff", "-m", "Merge work", "work", cwd=self.clone.path)
        self.assertEqual(self.review("HEAD")[0], 0)
        self.assertIn("+y = 2", self.seen["patch"])
        self.assertNotIn("d.py", self.seen["patch"])
        self.assertEqual(self.review(git("rev-list", "--max-parents=0", "HEAD", cwd=self.clone.path).strip())[0], 0)
        self.assertIn("+x = 1", self.seen["patch"])

    def test_a_commit_that_is_not_here_is_named(self):
        for target, missing in (("deadbeef", "deadbeef"), ("nowhere..HEAD", "nowhere"), ("HEAD~9", "HEAD~9")):
            with self.subTest(target=target):
                code, _, err = self.review(target)
                self.assertEqual(code, 1)
                self.assertIn(f"no commit {missing}", err)
        self.reviewer.review_and_prove.assert_not_called()

    def test_a_tag_named_like_a_hash_is_not_taken_for_the_commit(self):
        short = next(self.first[:length] for length in range(7, 40) if not self.first[:length].isdigit())
        git("tag", short, self.second, cwd=self.clone.path)
        for target in (short, short.upper(), f"{short}..HEAD", f"HEAD~2..{short}", f"{short}~1..HEAD"):
            if target == short.upper() and not (self.clone.path / ".git/refs/tags" / target).exists():
                continue  # a file system that tells the case apart has no such tag
            with self.subTest(target=target):
                code, _, err = self.review(target)
                self.assertEqual(code, 1)
                self.assertIn("a branch or a tag here", err)
        self.reviewer.review_and_prove.assert_not_called()
        code, out, _ = self.review(self.first)
        self.assertEqual(code, 0)
        self.assertIn("+y = 2", self.seen["patch"])

    def test_a_short_hash_that_begins_another_object_too_is_the_commits(self):
        """Git reads `<hash>` as the commit when a file of the repository begins with the same digits."""
        about = f"tree {git('rev-parse', 'HEAD^{tree}', cwd=self.clone.path).strip()}\nparent {self.second}\n" \
                "author T <t@example.org> 1700000000 +0000\ncommitter T <t@example.org> 1700000000 +0000\n\nTry "
        found: dict[str, dict[str, str]] = {"commit": {}, "blob": {}}
        for number in range(200_000):
            for kind, text in (("commit", f"{about}{number}\n"), ("blob", f"{number}\n")):
                found[kind][hashlib.sha1(f"{kind} {len(text)}\0{text}".encode()).hexdigest()[:7]] = text
            short = next((name for name in list(found["commit"])[-1:] + list(found["blob"])[-1:]
                          if name in found["commit"] and name in found["blob"] and not name.isdigit()), None)
            if short:
                break
        for kind in found:
            subprocess.run(["git", "hash-object", "-w", "--stdin", "-t", kind], cwd=self.clone.path, check=True, capture_output=True,
                           input=found[kind][short].encode())
        code, _, err = self.review(short)
        self.assertIn("no changes to review", err, "an empty commit was found")

    def test_a_tag_object_is_read_by_its_own_hash(self):
        git("tag", "-a", "-m", "v1", "v1", self.first, cwd=self.clone.path)
        self.assertEqual(self.review(git("rev-parse", "v1", cwd=self.clone.path).strip())[0], 0)
        self.assertIn("+y = 2", self.seen["patch"])

    def test_a_range_whose_history_is_cut_is_refused(self):
        """The common commit is behind the cut, and an older one is still reached through a merged branch."""
        work = self.clone.path
        git("switch", "-q", "main", cwd=work)
        git("branch", "side", cwd=work)
        self.clone.commit("guard.py", "g = 1\n", "add the guard")
        git("branch", "fork", cwd=work)
        for name in ("p", "q", "r"):
            self.clone.commit(f"{name}.py", "1\n", name)
        git("switch", "-q", "side", cwd=work)
        self.clone.commit("s.py", "1\n", "s")
        git("switch", "-q", "main", cwd=work)
        git("merge", "-q", "--no-ff", "-m", "merge side", "side", cwd=work)
        git("switch", "-q", "-c", "topic", "fork", cwd=work)
        git("rm", "-q", "guard.py", cwd=work)
        git("commit", "-q", "-m", "remove the guard", cwd=work)
        for name in ("t", "u", "v"):
            self.clone.commit(f"{name}.py", "1\n", name)
        git("switch", "-q", "-c", "side2", "side~1", cwd=work)
        self.clone.commit("w.py", "1\n", "w")
        git("switch", "-q", "topic", cwd=work)
        git("merge", "-q", "--no-ff", "-m", "merge side2", "side2", cwd=work)
        git("push", "-q", "-f", "origin", "main", "topic", cwd=work)
        thin = self.top / "thin"
        git("clone", "-q", "--depth", "3", "--no-single-branch", f"file://{(self.top / 'origin.git').as_posix()}", str(thin), cwd=self.top)
        self.assertEqual(self.review("main..topic")[0], 0)
        self.assertIn("guard.py", self.seen["patch"])
        self.clone.path = thin
        code, _, err = self.review("origin/main..origin/topic")
        self.assertEqual(code, 1, "the removed guard would be missing from the diff")
        self.assertIn("--unshallow", err)
        self.assertEqual(self.review("origin/topic~1..origin/topic")[0], 0, "this part of the history is whole")

    def test_a_commit_at_the_edge_of_the_history_is_not_taken_for_the_first_one(self):
        git("push", "-q", "origin", "work", cwd=self.clone.path)
        git("clone", "-q", "--depth", "1", "-b", "work", f"file://{(self.top / 'origin.git').as_posix()}", str(self.top / "thin"), cwd=self.top)
        self.clone.path = self.top / "thin"
        code, _, err = self.review("HEAD")
        self.assertEqual(code, 1)
        self.assertIn("--deepen", err)
        self.reviewer.review_and_prove.assert_not_called()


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

    def test_a_reviewer_out_of_its_limit_hands_over_to_the_other_one(self):
        git("switch", "-q", "-c", "feature", cwd=self.clone.path)
        self.clone.commit("b.py", "y = 2\n", "add b")
        other = mock.Mock(label="Claude (opus)", cost_usd=0, warnings=[])
        other.review_and_prove.side_effect = self.reviewer.review_and_prove.side_effect
        self.limit(other)
        code, out, _ = self.review()
        self.assertEqual(code, 0)
        for part in ("Codex (gpt)", "resets at five", "Claude (opus): looked"):
            self.assertIn(part, out)
        other.review_and_prove.side_effect = review_common.LimitReached("resets at six")
        code, _, err = self.review()
        self.assertEqual(code, 1)
        for part in ("resets at five", "resets at six"):
            self.assertIn(part, err)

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
        self.patch_text, self.calls, self.on_checkout = patch, [], None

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

    def pr_saved(self, root: Path) -> str:
        return "saved-branch"

    def pr_checkout(self, root: Path, number: str) -> None:
        self.calls.append(("checkout", number))
        if self.on_checkout:
            self.on_checkout()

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

    def test_a_review_started_in_a_folder_the_pr_does_not_have_ends(self):
        folder = self.work / "only-here"
        folder.mkdir()
        self.adapter.on_checkout = folder.rmdir
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(review_pr.OnRequestReview(folder).run("7", None), 0)
        self.assertEqual(self.adapter.calls, [("checkout", "7"), ("restore", "saved-branch")])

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

    def test_a_copy_that_was_not_restored_is_a_failure_that_names_what_it_was_on(self):
        failure = RuntimeError("git checkout saved-branch failed (1): local changes")
        with mock.patch.object(self.adapter, "pr_restore", side_effect=failure):
            code, _, err = self.review("42")
        self.assertEqual(code, 1)
        self.assertIn("it was on saved-branch", err)
        self.assertIn("git checkout saved-branch failed", err)

    def test_an_interrupted_checkout_is_restored(self):
        def interrupted():
            raise KeyboardInterrupt

        self.adapter.on_checkout = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.review("42")
        self.assertEqual(self.adapter.calls, [("checkout", "42"), ("restore", "saved-branch")])

    def test_a_second_review_in_place_is_refused_while_one_runs(self):
        with review_pr.CopyLock(self.work.resolve()):
            code, _, err = self.review("42")
        self.assertEqual(code, 1)
        self.assertIn("another review uses this working copy", err)
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual(self.review("42")[0], 0, "the lock is gone after the first review")

    def test_a_copy_moved_to_another_commit_during_the_review_voids_it(self):
        def moved(*arguments, **options):
            self.clone.commit("d.py", "w = 4\n", "someone commits meanwhile")
            return {"summary": "x", "findings": []}

        self.reviewer.review_and_prove.side_effect = moved
        code, _, err = self.review("42")
        self.assertEqual(code, 1)
        self.assertIn("moved to another commit", err)
        self.assertEqual(self.adapter.calls[-1], ("restore", "saved-branch"))


if __name__ == "__main__":
    unittest.main()
