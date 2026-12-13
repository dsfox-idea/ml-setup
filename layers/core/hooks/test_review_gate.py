"""review_gate: which commands publish code to reviewers, and what happens without evidence."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest  # noqa: E402

import hook_config  # noqa: E402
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


class Topics:
    """GitHub topics by `owner/name`, without the network."""

    def __init__(self, topics: dict | None = None):
        self.topics, self.asked = {key.lower(): set(value) for key, value in (topics or {}).items()}, []

    def of(self, slug: str) -> set[str]:
        self.asked.append(slug)
        return self.topics.get(slug.lower(), set())


class Branches:
    """A repository on `current` whose remote names `default` as its default branch; `exempt` lists remote names
    or URLs whose repository may take direct pushes."""

    NAMES = review_gate.ProtectedBranches.NAMES

    def __init__(self, current="feature", default="main", remote_empty=False, exempt=(), local=("main", "feature", "fix")):
        self.current_branch, self.default, self.remote_empty, self.exempted = current, default, remote_empty, set(exempt)
        self.local = set(local)

    @staticmethod
    def root(directory: Path) -> str:
        path = os.path.normpath(str(directory))
        repo = os.path.normpath("/tmp/repo")
        return repo if path == repo or path.startswith(repo + os.sep) else path

    def branch_exists(self, directory: Path, name: str) -> bool:
        return name in self.local

    def push_remote(self, directory: Path, branch: str | None) -> str:
        return "origin"

    def current(self, directory: Path) -> str | None:
        return self.current_branch

    def configured_targets(self, directory: Path, remote: str, branch: str | None) -> list[str | None]:
        return [None]

    def names(self, directory: Path, remote: str) -> set[str]:
        return self.NAMES | {self.default}

    def remote_has_branches(self, directory: Path, remote: str) -> bool:
        return not self.remote_empty

    def url_has_branches(self, directory: Path, url: str, missing_is_empty: bool = False) -> bool:
        return not self.remote_empty

    def exempt(self, directory: Path, remote_or_url: str) -> bool:
        return remote_or_url in self.exempted

    def exempt_slug(self, slug: str | None, on_github: bool = True) -> bool:
        return slug in self.exempted


class ReviewGateTest(HermeticTest):
    def decide(self, command, evidence, open_in=(), tool="Bash", key="command", branches=None, agent=None) -> dict | None:
        payload = {"tool_name": tool, "tool_input": {key: command}, "cwd": "/tmp/repo"}
        # The review of the PR's GitHub diff (PublishGate) passes here: test_review_proof checks it.
        publish = mock.Mock(**{"return_value.check.return_value": ("allow", "")})
        with mock.patch.object(review_gate, "Repository"), mock.patch.object(review_gate, "Evidence", return_value=evidence), \
                mock.patch.object(review_gate, "PublishGate", publish):
            return review_gate.decide(payload, PullRequests({Path(path) for path in open_in}), branches or Branches(),
                                      agent or ("codex" if tool == "exec_command" else "claude"))

    def test_a_push_to_a_protected_branch_is_denied_even_with_evidence(self):
        on_main, unknown = Branches(current="main"), Branches(current=None)
        for command, branches in (("git push", on_main), ("git push origin HEAD", on_main), ("git push origin @", on_main),
                                  ("git push -u origin main", Branches()), ("git push origin heads/main", Branches()),
                                  ("git push origin feature:master", Branches()), ("git push origin HEAD:trunk", Branches(default="trunk")),
                                  ("git push origin :", Branches()), ("git push origin 'refs/heads/*:refs/heads/*'", Branches()),
                                  ("git push origin 'refs/*:refs/*'", Branches()), ("git push origin '+refs/*:refs/*'", Branches()),
                                  ("git push --all", Branches()), ("git commit -m x && git push", on_main),
                                  ("git -C ../other push origin main", Branches()), ("git push --follow-tags", on_main),
                                  ("git checkout main && git merge feature && git push", Branches()),
                                  ("git switch main && git push origin HEAD", Branches()),
                                  ("git branch -M main && git push -u origin HEAD", Branches()),
                                  ('cd "$REPO" && git push', unknown), ("git push origin HEAD", unknown),
                                  ('git push origin "$BRANCH"', Branches()), ("git push -u origin $(git branch --show-current)", Branches()),
                                  ('git checkout "$BRANCH" && git push', Branches()), ("git push --mirror", Branches()),
                                  ("git push origin --branches", Branches()),
                                  ("git checkout README.md && git commit -am x && git push", on_main),
                                  ("git checkout -t origin/main && git push", Branches()), ("git checkout - && git push", Branches()),
                                  ("git switch - && git push", Branches()),
                                  ("git checkout main && git merge feature && cd frontend && git push", Branches()),
                                  ("cd sub && git checkout main && cd .. && git push", Branches()),
                                  ("git push 2>&1 | tail -5", on_main), ("git push origin 2>&1", on_main),
                                  ("git push > /tmp/log", on_main), ("git push &>/dev/null", on_main),
                                  ("git checkout main -- && git merge feature && git push", Branches()),
                                  ("git push \\\n  origin HEAD:main", Branches()),
                                  ('git commit -m "rename a -> b" && git push 2>&1 | grep -v "remote:"', on_main),
                                  ('git commit -m "x\n\nCo-Authored-By: A <a@b.c>" && git push 2>&1', on_main),
                                  ("# sync with the remote \\\ngit push origin main", Branches()),
                                  ('grep -c "\\<TODO\\>" notes.txt; git push origin main; echo "done"', Branches()),
                                  ("echo $'x\\' > \"' ; git push origin main; echo \"y\"", Branches()), ('grep -q x <<< "$(git push origin main 2>&1)"', Branches()),
                                  # The push inside "$(...)" keeps its own quotes, and runs before the command it is in.
                                  ('out="$(git commit -m "a -> b" && git push origin main)"', Branches()),
                                  ('x="$(git push origin HEAD)" && git switch -c fix', on_main),
                                  ("git switch --force-create main && git push origin HEAD", Branches()),
                                  ("git -c push.default=upstream push", Branches()), ("git --config-env=push.default=MODE push", Branches()),
                                  ("git -c remote.pushDefault=up push", Branches()), ("git -c branch.feature.remote=up push", Branches()),
                                  ("git -c remote.origin.mirror=true push", Branches()),
                                  ('out="$(printf ")"; git push origin main)"', Branches()),
                                  ("git push origin 'refs/heads/*' '^main' '^master'", on_main),
                                  ("git -c remote.pushDefault=up push", Branches(exempt={"origin"})),
                                  ("git -c remote.pushDefault=up push --all", Branches(exempt={"origin"})),
                                  ("eval git push origin $(echo main)", Branches()), ("sh -c \"git push origin $(echo main)\"", Branches()),
                                  ('echo $(echo "$(git push origin main)")', Branches())):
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
                                  ("git checkout -b fix && git commit -am x && git push -u origin HEAD", on_main),
                                  ("git switch -c fix main && git push -u origin fix", on_main),
                                  ("git checkout main -- a.txt && git push", Branches()),
                                  ("git checkout main package-lock.json && git commit -qam x && git push", Branches()),
                                  ("git push origin main", Branches(exempt={"origin"})), ("git push", Branches(current="main", exempt={"origin"})),
                                  ("git commit -m 'git push origin main'", on_main),
                                  ("git switch --create hotfix && git push -u origin HEAD", on_main),
                                  ("git switch --create=hotfix && git push origin HEAD", on_main),
                                  ("git checkout -bhotfix && git push origin HEAD", on_main),
                                  ('git switch -c fix && out="$(git push -u origin HEAD)" && git switch main', on_main),
                                  ("git status  # don't forget\ngit push origin feature  # not main", on_main),
                                  ("git -c user.name=x push origin feature", on_main),
                                  ("git push origin '<configured>'", on_main),
                                  ("git push origin 'refs/heads/*' '^refs/heads/main' '^refs/heads/master'", on_main)):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present, branches=branches))

    def test_a_remote_added_in_the_same_line_is_checked_by_its_url(self):
        self.assertIsNone(self.decide("git remote add origin git@github.com:o/new.git && git push -u origin main", self.present,
                                      branches=Branches(remote_empty=True)))
        self.assertTrue(self.denied(self.decide("git remote add up git@github.com:o/r.git && git push up main", self.present)))
        self.assertIsNone(self.decide("git remote add up git@github.com:o/r.git && git push up main", self.present,
                                      branches=Branches(exempt={"git@github.com:o/r.git"})))

    def test_merging_a_pull_request_asks_in_claude_and_is_denied_in_codex(self):
        for command in ("gh pr merge 3", "gh pr merge --squash", "gh pr -R owner/repo merge 3", "env gh pr merge 3",
                        "gh -R owner/repo pr merge 3", "gh --repo=owner/repo pr merge 3",
                        "sh -c 'gh pr merge 3'", "git status && gh pr merge 3", "gh api -X PUT repos/o/r/pulls/3/merge",
                        'gh api -X PUT "repos/o/r/pulls/$PR/merge"',
                        "gh api graphql -f query='mutation { mergePullRequest(input: {pullRequestId: \"x\"}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { enablePullRequestAutoMerge(input: {}) { clientMutationId } }'",
                        "gh api -XPUT repos/o/r/pulls/3/merge", "gh api --method=PUT repos/o/r/pulls/3/merge",
                        "gh api -iXPUT repos/o/r/pulls/3/merge",
                        "gh api /graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { enqueuePullRequest(input: {}) { clientMutationId } }'",
                        "gh api \\\n  --method PUT \\\n  /repos/o/r/pulls/3/merge"):
            with self.subTest(command=command):
                answer = self.decide(command, self.present)
                self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "ask")
                if "\n" not in command:
                    self.assertTrue(self.denied(self.decide(shlex.split(command), self.present, tool="exec_command", key="cmd")))
                self.assertTrue(self.denied(self.decide(command, self.present, agent="codex")))
        exempt = self.decide("gh pr merge 3", self.present, branches=Branches(exempt={"origin", "o/r"}))
        self.assertEqual(exempt["hookSpecificOutput"]["permissionDecision"], "ask")
        for command in ("gh pr view 3", "gh pr list --search merge", "git merge main", "gh api repos/o/r/pulls/3",
                        "gh api -H 'Accept: application/vnd.github+json' repos/o/r/pulls/3/merge", "echo 'gh pr merge 3'"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present))

    def test_evidence_is_checked_before_a_merge_is_offered(self):
        for command in ("gh pr create --fill && gh pr merge --squash", "gh pr ready && gh pr merge 3"):
            with self.subTest(command=command):
                answer = self.decide(command, self.missing)
                self.assertTrue(self.denied(answer))
                self.assertIn("доказательств", answer["hookSpecificOutput"]["permissionDecisionReason"])

    def test_only_a_person_adds_the_direct_push_topic(self):
        for command in ("gh repo edit o/r --add-topic agent-direct-push", "gh repo edit --add-topic=docs,agent-direct-push",
                        "gh repo edit o/r --add-topic Agent-Direct-Push", 'gh repo edit o/r --add-topic "$T"',
                        "gh repo edit o/r --add-topic $(cat topic.txt)", "gh repo edit o/r --add-topic {agent-direct-push,docs}",
                        "gh repo edit o/r --add-topic agent-direct-*", "gh repo edit o/r --add-topic '\"agent-direct-push\"'",
                        "echo agent-direct-push | xargs gh repo edit o/r --add-topic", "gh repo edit o/r --add-topic docs",
                        "gh api -X PUT repos/o/r/topics -f 'names[]=agent-direct-push'", 'gh api -X PUT repos/o/r/topics -f "names[]=$T"',
                        "gh api -X PUT repos/o/r/topics --input topics.json",
                        "gh api -X PUT repos/o/r/topics --input - <<'EOF'\n{\"names\": [\"agent-direct-push\"]}\nEOF",
                        "echo '{\"names\": []}' | gh api --method PUT repos/o/r/topics --input -",
                        "gh api graphql -f query='mutation { updateTopics(input: {repositoryId: \"x\", topicNames: [\"a\"]}) { clientMutationId } }'",
                        "gh repo --add-topic agent-direct-push edit", "gh repo edit o/r $OPT agent-direct-push",
                        'gh repo edit o/r "--add-$T" agent-direct-push', "gh repo $(echo edit) o/r --add-topic x",
                        'gh repo --description demo edit o/r "--add-$T" agent-direct-push',
                        'gh repo --description demo "$SUB" o/r "--add-$T" agent-direct-push',
                        "gh api -X PUT repositories/123/topics -f 'names[]=agent-direct-push'",
                        "gh api --method PUT /repositories/123/topics --input topics.json"):
            with self.subTest(command=command):
                answer = self.decide(command, self.present, branches=Branches(exempt={"o/r", "origin"}))
                self.assertTrue(self.denied(answer))
                self.assertIn("agent-direct-push", answer["hookSpecificOutput"]["permissionDecisionReason"])
        for command in ('gh api graphql -f query="mutation { $M(input: {}) { id } } # mutation ($M: ID) is not one"',
                        'gh api graphql -f query="mutation { $(echo updateTopics)(input: {}) { clientMutationId } }"',
                        'gh api graphql -f query="mutation { $M(input: {}) { clientMutationId } }"',
                        'gh api graphql -f query="mutation { ${M}(input: {}) { clientMutationId } }"'):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, self.present)))
        for command in ("gh repo edit o/r --remove-topic agent-direct-push", "gh repo edit o/r --description x",
                        'gh repo view edit --jq "$FILTER"',
                        "gh api graphql -f query='query($o: String!) { repository(owner: $o, name: \"r\") { id } }' -f o=x",
                        "gh api repos/o/r/topics", "gh search repos topic:agent-direct-push",
                        "gh api graphql -f query='query { search(query: \"topic:agent-direct-push\", type: REPOSITORY, first: 5) { repositoryCount } }'"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present))
        exempt = Branches(exempt={"o/topics-site", "o/r"})
        for command in ("gh api -X PUT repos/o/topics-site/contents/a.txt -f message=x", "gh api -X PUT repos/o/r/contents/topics/a.md -f message=x"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present, branches=exempt))

    def test_code_and_ref_writes_through_gh_api_are_denied(self):
        for command in ("gh api repos/o/r/merges -f base=main -f head=feature", "gh api -X PATCH repos/o/r/git/refs/heads/main -f sha=x",
                        "gh api -X PUT repos/o/r/contents/a.txt -f message=x -f content=eA==", "gh api --method DELETE repos/o/r/contents/a.txt",
                        "gh api graphql -f query='mutation { createCommitOnBranch(input: {}) { commit { oid } } }'",
                        "gh api graphql -f query='mutation { mergeBranch(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { createRef(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { updateRefs(input: {}) { clientMutationId } }'",
                        "gh api repos/o/r/merges --field=base=main --field=head=feature", "gh api -fbase=main -fhead=x repos/o/r/merges",
                        "gh api -X=PUT repos/o/r/contents/a.txt", "gh api graphql -F query=@merge.graphql",
                        "gh api graphql --input body.json", 'gh api graphql -f query="$QUERY"', 'gh api graphql -f query="$(cat q.graphql)"',
                        "gh api https://api.github.com/graphql -f query='mutation { createCommitOnBranch(input: {}) { commit { oid } } }'",
                        "gh api -iXPUT repos/o/r/contents/a.txt -f message=x", 'gh api -X PUT "$URL"',
                        'gh api -X PUT "$(gh pr view 3 --json url -q .url)/merge"'):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, self.present)))
        for command in ("gh api repos/o/r/contents/a.txt", "gh api repos/o/r/git/refs/heads/main", "gh api -X POST repos/o/r/issues -f title=x",
                        "gh api graphql -f query='query { viewer { login } }'", "gh api -H 'X-Mode: merges' repos/o/r/pulls",
                        "gh api graphql -f query='query($owner: String!) { repositoryOwner(login: $owner) { id } }' -f owner=o",
                        "gh api graphql --paginate -f query='query($endCursor: String) { viewer { repositories(after: $endCursor) { nodes { name } } } }'",
                        "gh api -i repos/o/r/pulls", 'gh api "$URL"',
                        "gh api graphql -f query='mutation($b: String!) { addComment(input: {subjectId: \"x\", body: $b}) { clientMutationId } }' -F b=@body.md"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present))
        self.assertIsNone(self.decide("gh api -X PUT repos/o/r/contents/a.txt -f message=x", self.present, branches=Branches(exempt={"o/r"})))
        self.assertIsNone(self.decide("gh api -X PUT repos/{owner}/{repo}/contents/a.txt -f message=x", self.present,
                                      branches=Branches(exempt={"origin"})))
        self.assertTrue(self.denied(self.decide("gh api -X PUT repos/{owner}/{repo}/contents/a.txt -f message=x", self.present)))

    def test_an_exempt_repository_publishes_without_evidence(self):
        self.assertIsNone(self.decide("gh pr create --fill", self.missing, branches=Branches(exempt={"origin"})))
        self.assertTrue(self.denied(self.decide("gh pr create --fill", self.missing)))

    @staticmethod
    def denied(answer: dict | None) -> bool:
        return bool(answer) and answer["hookSpecificOutput"]["permissionDecision"] == "deny"

    def setUp(self):
        self.missing = mock.Mock(**{"verdict.return_value": mock.Mock(passed=False, problems=["нет ревью"], warnings=[])})
        self.present = mock.Mock(**{"verdict.return_value": mock.Mock(passed=True, problems=[], warnings=[])})

    def test_a_push_to_an_open_pr_needs_the_tests_and_a_publication_also_the_review(self):
        for command, open_in, kinds in (("git push", ["/tmp/repo"], ("test",)), ("gh pr ready 12", [], ("test", "review")),
                                        ("gh pr create --fill", [], ("test", "review")),
                                        ("git push && gh pr ready 12", ["/tmp/repo"], ("test", "review"))):
            with self.subTest(command=command):
                evidence = mock.Mock(**{"verdict.return_value": mock.Mock(passed=True, problems=[], warnings=[])})
                self.decide(command, evidence, open_in=open_in)
                evidence.verdict.assert_called_once_with(kinds)

    def test_publishing_without_evidence_is_denied(self):
        for command in ("gh pr create --fill", "gh pr ready 12", "x=`gh pr create -t a -b b`", 'echo "$(gh pr ready)"',
                        "cd /tmp/other && sudo -u ann gh pr create", "env -i gh pr create", "gh -R o/r pr ready 12",
                        "gh --repo o/r pr create --fill", "gh pr create --title --draft", "gh pr new --fill"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, self.missing)))
        self.assertTrue(self.denied(self.decide("git push", self.missing, open_in=["/tmp/repo"])))
        self.assertTrue(self.denied(self.decide("git -C ../pr push origin HEAD", self.missing, open_in=["/tmp/repo/../pr"])))
        self.assertTrue(self.denied(self.decide(["git", "push"], self.missing, ["/tmp/repo"], "exec_command", "cmd")))
        # Where the push runs is unknown after a cd that may not run: the evidence decides, not a PR lookup there.
        self.assertTrue(self.denied(self.decide("if c; then cd /tmp/other; fi; git push origin fix", self.missing)))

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
        # The push goes to a work branch: the protected-branch rule is not what this test is about.
        with mock.patch.object(review_gate, "DEADLINE", 0.2), mock.patch.object(review_gate, "gated", slow), \
                mock.patch.object(review_gate, "protected_push", lambda *args, **kwargs: None), \
                mock.patch.object(sys, "stdin", io.StringIO('{"tool_name": "Bash", "tool_input": {"command": "git push"}}')), \
                contextlib.redirect_stdout(stdout):
            review_gate.main()
        self.assertEqual(stdout.getvalue(), "")

    def test_slow_evidence_of_a_recognised_publication_is_denied_in_time(self):
        slow = mock.Mock(**{"verdict.side_effect": lambda *_: time.sleep(2)})
        started = time.monotonic()
        with mock.patch.object(review_gate, "DEADLINE", 0.2):
            answer = self.decide("gh pr create", slow)
        self.assertTrue(self.denied(answer))
        self.assertLess(time.monotonic() - started, 1.5)

    def test_an_exempt_repository_without_evidence_still_gets_the_merge_question(self):
        crashed = mock.Mock(**{"verdict.side_effect": KeyError("digest")})
        answer = self.decide("gh pr create --fill && gh pr merge --squash", crashed, branches=Branches(exempt={"origin"}))
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "ask")
        slow = mock.Mock(**{"verdict.side_effect": lambda *_: time.sleep(2)})
        with mock.patch.object(review_gate, "DEADLINE", 0.2):
            self.assertTrue(self.denied(self.decide("gh pr create", slow, branches=Branches(exempt={"origin"}))))

    def test_a_crash_before_a_publication_is_recognised_lets_the_command_through(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(review_gate, "gated", side_effect=ValueError("parser bug")), \
                mock.patch.object(sys, "stdin", io.StringIO('{"tool_name": "Bash", "tool_input": {"command": "ls"}}')), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            review_gate.main()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("parser bug", stderr.getvalue())

    def test_drafts_pushes_without_a_pr_and_mentions_pass(self):
        for command in ("gh pr create --draft", "gh pr create -d", "gh pr view", "git push", "git push --dry-run",
                        "gh pr ready 5 --undo", "gh pr create --draft=true --fill", "gh pr create --help",
                        "echo '# not a comment' && git status",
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


class RepositoryTopicsTest(HermeticTest):
    """Topics come from GitHub at most once an hour; without an answer, an old answer or none."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 10_000.0
        self.topics = review_gate.RepositoryTopics(Path(self.temp.name) / "topics.json", clock=lambda: self.now)

    def answer(self, stdout="", returncode=0, error=None):
        if error:
            return mock.patch.object(review_gate, "run", side_effect=error)
        return mock.patch.object(review_gate, "run", return_value=mock.Mock(returncode=returncode, stdout=stdout))

    def test_an_answer_without_the_mark_is_reused_for_an_hour_and_the_mark_is_asked_every_time(self):
        with self.answer("dataset\n") as run:
            self.assertEqual(self.topics.of("O/R"), {"dataset"})
            self.assertEqual(self.topics.of("o/r"), {"dataset"})
        self.assertEqual(run.call_count, 1)
        self.now += review_gate.RepositoryTopics.TTL_SECONDS + 1
        with self.answer("agent-direct-push\n") as run:
            self.assertEqual(self.topics.of("o/r"), {"agent-direct-push"})
            self.assertEqual(self.topics.of("o/r"), {"agent-direct-push"})
        self.assertEqual(run.call_count, 2)

    def test_without_github_no_topics_and_a_failure_is_cached_briefly(self):
        with self.answer("agent-direct-push\n"):
            self.topics.of("o/r")
        for failure in (self.answer(returncode=1), self.answer(error=OSError("no gh")),
                        self.answer(error=subprocess.TimeoutExpired(["gh"], 10))):
            with self.subTest(failure=failure), failure as run:
                self.now += review_gate.RepositoryTopics.FAILURE_TTL_SECONDS + 1
                self.assertEqual(self.topics.of("o/r"), set())  # an earlier mark does not stand in for GitHub
                self.assertEqual(self.topics.of("o/r"), set())
                self.assertEqual(run.call_count, 1)

    def test_topics_are_asked_from_github_com_and_answers_of_other_hooks_are_kept(self):
        with self.answer("dataset\n") as run, mock.patch.dict(os.environ, {"GH_HOST": "ghe.example"}):
            self.topics.of("o/a")
        self.assertEqual(run.call_args.args[0][:4], ["gh", "api", "--hostname", "github.com"])
        other = review_gate.RepositoryTopics(self.topics.cache, clock=lambda: self.now)

        def meanwhile(slug):
            with self.answer("docs\n"):
                other.of("o/b")  # another hook saves its answer while this one waits for GitHub
            return None

        with mock.patch.object(self.topics, "_fetch", side_effect=meanwhile):
            self.topics.of("o/c")
        self.assertEqual(sorted(self.topics._load()), ["o/a", "o/b", "o/c"])

    def test_a_cache_entry_that_cannot_answer_is_asked_again(self):
        for entry in ([], "agent-direct-push", {"topics": "dataset", "at": self.now}, {"topics": [1], "at": self.now},
                      {"topics": [], "at": "now"}, {"topics": [], "at": True}, {"topics": []},
                      {"topics": [], "at": self.now + 60}, {"topics": [], "at": 10 ** 400},
                      {"topics": [], "at": self.now - 500, "failed": "true"},
                      {"topics": ["agent-direct-push"], "at": self.now}):
            with self.subTest(entry=entry):
                self.topics.cache.write_text(json.dumps({"o/r": entry}), encoding="utf-8")
                with self.answer("dataset\n") as run:
                    self.assertEqual(self.topics.of("o/r"), {"dataset"})
                self.assertEqual(run.call_count, 1)
        self.topics.cache.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
        with self.answer("dataset\n"):
            self.assertEqual(self.topics.of("o/r"), {"dataset"})


class ProtectedBranchesTest(HermeticTest):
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

    def test_a_configured_remote_with_an_ext_url_is_never_contacted(self):
        marker = self.root / "ran"
        self.git("-C", str(self.work), "remote", "add", "x", f"ext::sh -c touch% {marker}")
        self.git("-C", str(self.work), "config", f"url.ext::sh -c touch% {marker}.insteadOf", "evil:")
        self.git("-C", str(self.work), "remote", "add", "y", "evil:repo")
        allow_ext = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
        with mock.patch.dict(os.environ, allow_ext):
            for remote in ("x", "y"):
                with self.subTest(remote=remote):
                    self.assertTrue(review_gate.ProtectedBranches().remote_has_branches(self.work, remote))
                    self.assertEqual(self.decide(f"git push {remote} main")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse(marker.exists())

    def test_a_push_without_a_refspec_goes_where_git_settings_send_it(self):
        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        self.git("-C", str(self.work), "config", "branch.feature.remote", "origin")
        self.git("-C", str(self.work), "config", "branch.feature.merge", "refs/heads/trunk")
        self.assertIsNone(self.decide("git push"))  # push.default=simple: the same name, or git refuses the mismatch
        for key, value in (("push.default", "upstream"), ("push.default", "tracking"), ("push.default", "matching"),
                           ("remote.origin.push", "HEAD:refs/heads/trunk")):
            with self.subTest(key=key, value=value):
                self.git("-C", str(self.work), "config", key, value)
                for command in ("git push", "git push origin"):
                    self.assertEqual(self.decide(command)["hookSpecificOutput"]["permissionDecision"], "deny", command)
                self.git("-C", str(self.work), "config", "--unset", key)
        self.git("-C", str(self.work), "config", "remote.origin.push", "refs/heads/feature:refs/heads/feature")
        self.assertIsNone(self.decide("git push"))
        self.git("-C", str(self.work), "config", "--unset", "remote.origin.push")
        self.git("-C", str(self.work), "config", "--unset", "branch.feature.merge")
        self.git("-C", str(self.work), "config", "push.default", "upstream")
        # No upstream: git refuses the push itself; the gate cannot name its destination either.
        self.assertEqual(self.decide("git push")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_settings_that_send_a_push_elsewhere_are_followed(self):
        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        self.git("-C", str(self.work), "config", "remote.origin.mirror", "true")
        self.assertEqual(self.decide("git push")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.git("-C", str(self.work), "config", "--unset", "remote.origin.mirror")
        # Negative refspecs keep the default branch out of a pattern.
        self.git("-C", str(self.work), "config", "remote.origin.push", "refs/heads/*:refs/heads/*")
        self.git("-C", str(self.work), "config", "--add", "remote.origin.push", "^refs/heads/trunk")
        # A pattern may reach any protected name, so each one is kept out here.
        self.assertEqual(self.decide("git push")["hookSpecificOutput"]["permissionDecision"], "deny")
        for name in ("main", "master"):
            self.git("-C", str(self.work), "config", "--add", "remote.origin.push", f"^refs/heads/{name}")
        self.assertIsNone(self.decide("git push"))
        self.git("-C", str(self.work), "config", "--unset-all", "remote.origin.push")

    def test_the_only_remote_takes_a_push_without_one(self):
        single = self.root / "single"
        self.git("init", "-q", "-b", "trunk", str(single))
        self.git("-C", str(single), "remote", "add", "backup", str(self.root / "remote.git"))
        self.git("-C", str(single), "fetch", "-q", "backup")
        self.git("-C", str(single), "remote", "set-head", "backup", "trunk")
        self.git("-C", str(single), "switch", "-q", "-c", "feature")
        self.git("-C", str(single), "config", "remote.backup.push", "HEAD:refs/heads/trunk")
        self.assertEqual(review_gate.ProtectedBranches().push_remote(single, "feature"), "backup")
        payload = {"tool_name": "Bash", "cwd": str(single), "tool_input": {"command": "git push"}}
        answer = review_gate.decide(payload, PullRequests(set()), review_gate.ProtectedBranches(review_gate.HookConfig({}), Topics()))
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_setting_git_does_not_answer_about_is_not_taken_as_missing(self):
        branches = review_gate.ProtectedBranches()
        with mock.patch.object(review_gate, "run", side_effect=subprocess.TimeoutExpired(["git"], 20)):
            self.assertEqual(branches.configured_targets(self.work, "origin", "feature"), [review_gate.UNKNOWN])
        self.assertEqual(branches.configured_targets(self.work, "origin", "feature"), [None])

    def test_a_remote_list_git_does_not_give_leaves_the_push_unresolved(self):
        class Silent(review_gate.ProtectedBranches):
            def _git(self, directory, arguments):
                return None if arguments == ["remote"] else super()._git(directory, arguments)

        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        self.assertIsNone(Silent().push_remote(self.work, "feature"))
        payload = {"tool_name": "Bash", "cwd": str(self.work), "tool_input": {"command": "git push"}}
        answer = review_gate.decide(payload, PullRequests(set()), Silent(review_gate.HookConfig({}), Topics()))
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_stricter_protocol_policy_of_the_caller_is_kept(self):
        branches = review_gate.ProtectedBranches()
        self.assertEqual(branches.allowed_protocols(), "file:git:ssh:http:https")
        for caller, allowed in (("https", "https"), ("ext:https:ssh", "ssh:https"), ("ext", "")):
            with self.subTest(caller=caller), mock.patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": caller}):
                self.assertEqual(branches.allowed_protocols(), allowed)
        with mock.patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "https"}):
            # A local remote is out of reach for git itself, so it is not read as empty either.
            self.assertTrue(branches.remote_has_branches(self.work, "fresh"))

    def test_ls_remote_never_runs_a_program_whatever_the_url_became(self):
        marker = self.root / "ran"
        self.git("-C", str(self.work), "remote", "add", "x", f"ext::sh -c touch% {marker}")
        allow_ext = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
        with mock.patch.dict(os.environ, allow_ext):
            self.assertTrue(review_gate.ProtectedBranches().url_has_branches(self.work, "x"))
        self.assertFalse(marker.exists())

    def decide(self, command, config=None, topics=None):
        payload = {"tool_name": "Bash", "cwd": str(self.work), "tool_input": {"command": command}}
        return review_gate.decide(payload, PullRequests(set()), review_gate.ProtectedBranches(review_gate.HookConfig(config or {}), topics or Topics()))

    def test_a_refusal_speaks_the_language_the_setup_was_installed_in(self):
        directory = hook_config.config_dir()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "hooks.json").write_text('{"language": "en"}', encoding="utf-8")
        reason = self.decide("git push origin trunk")["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("code reaches the main branch only through a PR", reason)

    def test_the_gate_refuses_a_push_of_the_default_branch_and_allows_a_first_push(self):
        for command in ("git push origin trunk", "git push origin HEAD:main", "git switch -q trunk && git push origin HEAD"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(self.decide("git push fresh HEAD:main"))
        self.assertIsNone(self.decide(f"git remote add new {(self.root / 'empty.git').as_posix()} && git push -u new main"))

    def test_set_url_keeps_the_default_branch_and_an_unreadable_url_is_not_empty(self):
        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        remote = self.root / "remote.git"
        self.assertEqual(self.decide(f"git remote set-url origin {remote.as_posix()} && git push origin trunk")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.decide('git remote set-url origin "$URL" && git push origin main')["hookSpecificOutput"]["permissionDecision"], "deny")
        with mock.patch.object(review_gate, "run", side_effect=subprocess.TimeoutExpired(["git"], 20)):
            self.assertTrue(review_gate.ProtectedBranches().url_has_branches(self.work, str(remote), missing_is_empty=True))

    # Paths go into these command lines in POSIX spelling: an unquoted Windows path loses its backslashes in a shell.
    def test_a_first_push_to_a_remote_created_in_the_same_line_passes(self):
        missing = self.root / "not-yet.git"
        self.assertIsNone(self.decide(f"git remote add new {missing.as_posix()} && git push -u new main"))
        self.assertIsNone(self.decide(f"mkdir p && cd p && git init -q && git remote add origin {missing.as_posix()} && git push -u origin main"))
        self.assertEqual(self.decide(f"git remote add up {(self.root / 'remote.git').as_posix()} && git push up main")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_repository_gh_creates_in_the_line_takes_the_first_push(self):
        fresh = self.root / "fresh-repo"
        self.git("init", "-q", "-b", "main", str(fresh))
        payload = {"tool_name": "Bash", "cwd": str(fresh)}
        class Unreadable(review_gate.ProtectedBranches):
            def url_has_branches(self, *args, **kwargs):
                return True  # no remote answers: only knowing that gh just made the repository lets the push through

        for command in ("gh repo create demo --private --source=. --remote=origin && git push -u origin main",
                        "gh repo create o/demo --private -s . && git push -u origin main"):
            with self.subTest(command=command):
                self.assertIsNone(review_gate.decide({**payload, "tool_input": {"command": command}}, PullRequests(set()),
                                                     Unreadable(review_gate.HookConfig({}), Topics()), "claude"))
        refused = review_gate.decide({**payload, "tool_input": {"command": "gh repo create demo --private && git push -u origin main"}},
                                     PullRequests(set()), review_gate.ProtectedBranches(review_gate.HookConfig({}), Topics()), "claude")
        self.assertEqual(refused["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_remote_added_in_the_line_with_an_ext_url_is_refused_without_running_it(self):
        marker = self.root / "ran"
        allow_ext = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
        with mock.patch.dict(os.environ, allow_ext):
            answer = self.decide(f"git remote add x 'ext::sh -c touch% {marker}' && git push x main")
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse(marker.exists())

    def test_a_push_without_a_remote_goes_where_git_config_sends_it(self):
        self.git("-C", str(self.work), "remote", "add", "up", str(self.root / "remote.git"))
        self.git("-C", str(self.work), "fetch", "-q", "up")
        self.git("-C", str(self.work), "remote", "set-head", "up", "trunk")
        self.git("-C", str(self.work), "remote", "set-head", "origin", "-d")
        self.git("-C", str(self.work), "config", "branch.trunk.pushRemote", "up")
        self.assertEqual(self.decide("git push")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_checkout_of_a_file_keeps_the_branch_and_a_new_local_branch_is_followed(self):
        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        (self.work / "a.txt").write_text("x")
        (self.work / "sub").mkdir()
        self.assertIsNone(self.decide("git checkout a.txt && git push origin HEAD"))
        self.assertEqual(self.decide("git checkout trunk && git push origin HEAD")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.decide("git checkout trunk && cd sub && git push origin HEAD")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_the_agent_is_told_by_where_the_hook_is_installed(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / ".codex")}):
            self.assertEqual(review_gate.running_agent(self.root / ".codex" / "hooks"), "codex")
            self.assertEqual(review_gate.running_agent(self.root / ".claude" / "hooks"), "claude")

    def test_a_repository_with_the_direct_push_topic_is_exempt(self):
        self.git("-C", str(self.work), "remote", "add", "legacy", "git@github-legacy:Acme/Legacy.git")
        hosts = mock.patch.object(review_gate.ProtectedBranches, "ssh_hostname",
                                  side_effect=lambda alias, port=None: {"github-legacy": "github.com"}.get(alias.split("@")[-1], alias))
        self.enterContext(hosts)
        topics = Topics({"acme/legacy": {"agent-direct-push", "dataset"}})
        self.assertIsNone(self.decide("git push legacy main", topics=topics))
        self.assertIn("Acme/Legacy", topics.asked)
        refused = self.decide("git push origin trunk", topics=Topics({"acme/legacy": {"agent-direct-push"}}))
        self.assertEqual(refused["hookSpecificOutput"]["permissionDecision"], "deny")
        listed = Topics()
        self.assertIsNone(self.decide("git push legacy main", {"direct_push_repos": ["acme/legacy"]}, listed))
        self.assertEqual(listed.asked, [])  # the local list answers without asking GitHub

    def test_every_push_url_must_be_exempt_and_ssh_urls_resolve_their_alias(self):
        self.enterContext(mock.patch.object(review_gate.ProtectedBranches, "ssh_hostname",
                                            side_effect=lambda alias, port=None: {"github-work": "github.com"}.get(alias.split("@")[-1], alias)))
        topics = Topics({"o/r": {"agent-direct-push"}})
        self.git("-C", str(self.work), "remote", "add", "mirror", "https://github.com/o/r.git")
        self.git("-C", str(self.work), "remote", "set-url", "--push", "mirror", "git@gitlab.example:o/r.git")
        self.assertEqual(self.decide("git push mirror main", topics=topics)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.git("-C", str(self.work), "remote", "add", "work", "ssh://git@github-work/o/r.git")
        self.assertIsNone(self.decide("git push work main", topics=topics))

    def test_gh_api_writes_to_another_host_get_no_topic_exemption(self):
        topics = Topics({"o/r": {"agent-direct-push"}})
        for command, environment in (("gh api --hostname ghe.example -X PUT repos/o/r/contents/a -f message=x", {}),
                                     ("gh api -X PUT repos/o/r/contents/a -f message=x", {"GH_HOST": "ghe.example"})):
            with self.subTest(command=command), mock.patch.dict(os.environ, environment):
                self.assertEqual(self.decide(command, topics=topics)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(topics.asked, [])
        self.assertIsNone(self.decide("gh api -X PUT repos/o/r/contents/a -f message=x", topics=topics))

    def test_gh_api_writes_elsewhere_get_no_exemption_through_origin(self):
        self.git("-C", str(self.work), "remote", "set-url", "origin", "https://github.com/o/r.git")
        topics = Topics({"o/r": {"agent-direct-push"}})
        for command in ("gh api --hostname ghe.example -X PUT 'repos/{owner}/{repo}/contents/a' -f message=x",
                        "GH_HOST=ghe.example gh api -X PUT repos/o/r/contents/a -f message=x",
                        "export GH_HOST=ghe.example; gh api -X PUT repos/o/r/contents/a -f message=x"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command, topics=topics)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(self.decide("gh api -X PUT 'repos/{owner}/{repo}/contents/a' -f message=x", topics=topics))

    def test_a_pr_update_with_evidence_does_not_ask_github_about_topics(self):
        self.git("-C", str(self.work), "remote", "set-url", "origin", "https://github.com/o/r.git")
        topics = Topics({"o/r": {"agent-direct-push"}})
        payload = {"tool_name": "Bash", "cwd": str(self.work), "tool_input": {"command": "git push origin feature"}}
        passed = mock.Mock(**{"verdict.return_value": mock.Mock(passed=True, problems=[], warnings=[])})
        with mock.patch.object(review_gate, "Repository"), mock.patch.object(review_gate, "Evidence", return_value=passed):
            answer = review_gate.decide(payload, PullRequests({f"{self.work}@feature"}),
                                        review_gate.ProtectedBranches(review_gate.HookConfig({}), topics))
        self.assertIsNone(answer)
        self.assertEqual(topics.asked, [])

    def test_github_is_asked_only_for_a_push_to_a_protected_branch_of_a_repository_on_it(self):
        self.enterContext(mock.patch.object(review_gate.ProtectedBranches, "ssh_hostname",
                                            side_effect=lambda alias, port=None: {"github-work": "github.com"}.get(alias.split("@")[-1], alias)))
        for name, url in (("lab", "git@gitlab.example:o/r.git"), ("web", "https://gitlab.com/o/r.git"),
                          ("local", (self.root / "remote.git").as_posix()), ("work", "git@github-work:o/r.git")):
            self.git("-C", str(self.work), "remote", "add", name, url)
        topics = Topics({"o/r": {"agent-direct-push"}})
        for remote in ("lab", "web", "local"):
            with self.subTest(remote=remote):
                self.assertEqual(self.decide(f"git push {remote} main", topics=topics)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(self.decide("git push work feature", topics=topics))
        self.assertEqual(topics.asked, [])
        self.assertIsNone(self.decide("git push work main", topics=topics))
        self.assertEqual(topics.asked, ["o/r"])
        # The local list answers for any host.
        self.assertIsNone(self.decide("git push lab main", {"direct_push_repos": ["o/r"]}, topics))

    def test_a_failure_to_tell_an_exemption_is_no_exemption(self):
        class Broken(Topics):
            def of(self, slug):
                raise TypeError("broken")

        self.git("-C", str(self.work), "remote", "add", "hub", "https://github.com/o/r.git")
        self.assertEqual(self.decide("git push hub main", topics=Broken())["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_an_exempt_repository_is_recognized_by_its_remote_url(self):
        self.git("-C", str(self.work), "remote", "add", "legacy", "git@github-legacy:Acme/Legacy.git")
        self.assertIsNone(self.decide("git push legacy main", {"direct_push_repos": ["acme/legacy"]}))
        self.assertEqual(self.decide("git push origin trunk", {"direct_push_repos": ["acme/legacy"]})["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(review_gate.repository_slug("https://github.com/o/r.git"), "o/r")
        self.assertEqual(review_gate.repository_slug("github-x:dsfox-idea/xray-gate-client.git"), "dsfox-idea/xray-gate-client")


if __name__ == "__main__":
    unittest.main()
