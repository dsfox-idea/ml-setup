"""review_gate: which commands publish code to reviewers, and what happens without evidence."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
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


class Branches:
    """A repository on `current` whose remote names `default` as its default branch."""

    def __init__(self, current="feature", default="main", remote_empty=False):
        self.current_branch, self.default, self.remote_empty = current, default, remote_empty

    def current(self, directory: Path) -> str | None:
        return self.current_branch

    def names(self, directory: Path, remote: str) -> set[str]:
        return review_gate.ProtectedBranches.NAMES | {self.default}

    def remote_has_branches(self, directory: Path, remote: str) -> bool:
        return not self.remote_empty


class ReviewGateTest(unittest.TestCase):
    def decide(self, command, evidence, open_in=(), tool="Bash", key="command", branches=None) -> dict | None:
        payload = {"tool_name": tool, "tool_input": {key: command}, "cwd": "/tmp/repo"}
        with mock.patch.object(review_gate, "Repository"), mock.patch.object(review_gate, "Evidence", return_value=evidence):
            return review_gate.decide(payload, PullRequests({Path(path) for path in open_in}), branches or Branches())

    def test_a_push_to_a_protected_branch_is_denied_even_with_evidence(self):
        on_main, unknown = Branches(current="main"), Branches(current=None)
        for command, branches in (("git push", on_main), ("git push origin HEAD", on_main), ("git push origin @", on_main),
                                  ("git push -u origin main", Branches()), ("git push origin heads/main", Branches()),
                                  ("git push origin feature:master", Branches()), ("git push origin HEAD:trunk", Branches(default="trunk")),
                                  ("git push origin :", Branches()), ("git push origin 'refs/heads/*:refs/heads/*'", Branches()),
                                  ("git push --all", Branches()), ("git commit -m x && git push", on_main),
                                  ("git -C ../other push origin main", Branches()), ("git push --follow-tags", on_main),
                                  ('cd "$REPO" && git push', unknown), ("git push origin HEAD", unknown)):
            with self.subTest(command=command):
                answer = self.decide(command, self.present, branches=branches)
                self.assertTrue(self.denied(answer))
                self.assertIn("только через PR", answer["hookSpecificOutput"]["permissionDecisionReason"])

    def test_pushes_that_do_not_send_code_to_a_protected_branch_pass(self):
        on_main = Branches(current="main")
        for command, branches in (("git push -u origin feature", on_main), ("git push", Branches()), ("git push --tags", on_main),
                                  ("git push origin v1.2", Branches()), ("git push --dry-run", on_main), ("git push --all -n", on_main),
                                  ("git push origin --delete old", on_main), ("git push -u origin main", Branches(remote_empty=True)),
                                  ("git push origin feature", Branches(current=None)), ("git push origin 'refs/heads/feat-*'", on_main),
                                  ("git commit -m 'git push origin main'", on_main)):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present, branches=branches))

    def test_merging_a_pull_request_asks_in_claude_and_is_denied_in_codex(self):
        for command in ("gh pr merge 3", "gh pr merge --squash", "gh pr -R owner/repo merge 3", "env gh pr merge 3",
                        "sh -c 'gh pr merge 3'", "git status && gh pr merge 3", "gh api -X PUT repos/o/r/pulls/3/merge",
                        "gh api graphql -f query='mutation { mergePullRequest(input: {pullRequestId: \"x\"}) { clientMutationId } }'"):
            with self.subTest(command=command):
                answer = self.decide(command, self.present)
                self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "ask")
                self.assertTrue(self.denied(self.decide([*__import__("shlex").split(command)], self.present, tool="exec_command", key="cmd")))
        for command in ("gh pr view 3", "gh pr list --search merge", "git merge main", "gh api repos/o/r/pulls/3",
                        "echo 'gh pr merge 3'"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present))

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
        for error in (EvidenceError("no HEAD"), subprocess.TimeoutExpired(["git"], 30), OSError("gone")):
            broken = mock.Mock(**{"verdict.side_effect": error})
            with self.subTest(error=type(error).__name__):
                self.assertTrue(self.denied(self.decide("gh pr create", broken)))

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


class ProtectedBranchesTest(unittest.TestCase):
    """The real git queries behind the gate, on throwaway repositories."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.git("init", "-q", "--bare", "-b", "trunk", str(self.root / "remote.git"))
        self.git("init", "-q", "--bare", "-b", "trunk", str(self.root / "empty.git"))
        self.work = self.root / "work"
        self.git("init", "-q", "-b", "trunk", str(self.work))
        self.git("-C", str(self.work), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        self.git("-C", str(self.work), "remote", "add", "origin", str(self.root / "remote.git"))
        self.git("-C", str(self.work), "remote", "add", "fresh", str(self.root / "empty.git"))
        self.git("-C", str(self.work), "push", "-q", "origin", "trunk")
        self.git("-C", str(self.work), "remote", "set-head", "origin", "trunk")

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def git(*arguments):
        subprocess.run(["git", *arguments], check=True, capture_output=True)

    def test_names_current_branch_and_remote_state_come_from_git(self):
        branches = review_gate.ProtectedBranches()
        self.assertEqual(branches.names(self.work, "origin"), {"main", "master", "trunk"})
        self.assertEqual(branches.names(self.work, "fresh"), {"main", "master"})
        self.assertEqual(branches.current(self.work), "trunk")
        self.assertIsNone(branches.current(self.root / "missing"))
        self.assertTrue(branches.remote_has_branches(self.work, "origin"))
        self.assertFalse(branches.remote_has_branches(self.work, "fresh"))
        self.assertTrue(branches.remote_has_branches(self.work, "unknown"))

    def test_a_url_remote_is_never_contacted(self):
        marker = self.root / "ran"
        remote = f"ext::sh -c touch% {marker}"
        allow_ext = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
        with mock.patch.dict(os.environ, allow_ext):
            self.assertTrue(review_gate.ProtectedBranches().remote_has_branches(self.work, remote))
        self.assertFalse(marker.exists())

    def test_the_gate_refuses_a_push_of_the_default_branch_and_allows_a_first_push(self):
        payload = {"tool_name": "Bash", "cwd": str(self.work)}
        refused = review_gate.decide({**payload, "tool_input": {"command": "git push origin trunk"}}, PullRequests(set()))
        self.assertEqual(refused["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(review_gate.decide({**payload, "tool_input": {"command": "git push fresh trunk"}}, PullRequests(set())))


if __name__ == "__main__":
    unittest.main()
