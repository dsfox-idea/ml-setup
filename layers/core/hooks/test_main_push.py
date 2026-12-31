"""main_push: which pushes to the main branch pass in the fast mode, and how a review gets on record."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest, allow_other_vendor  # noqa: E402

import codex_review  # noqa: E402
import hook_config  # noqa: E402
import hook_text  # noqa: E402
import main_push  # noqa: E402
import review_evidence  # noqa: E402
from review_common import ReviewPrompt  # noqa: E402
from review_evidence import EvidenceError  # noqa: E402

CLEAN = "The change is sound. REVIEW COMPLETE.\n\n- [P2] A nit — a.py:1"
BLOCKED = "Full review comments:\n\n- [P1] It loses data — a.py:1"


class MainPushBase(HermeticTest):
    real_programs = ("git",)
    URL = "https://github.com/me/repo.git"

    def setUp(self):
        super().setUp()
        self.repo = self.test_home / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        for key, value in (("user.name", "Ann"), ("user.email", "ann@example.com"), ("core.autocrlf", "false")):
            self.git("config", key, value)
        self.commit("start", {"a.py": "x = 0\n"})
        self.git("remote", "add", "origin", self.URL)
        self.git("config", "branch.main.remote", "origin")
        self.git("config", "branch.main.merge", "refs/heads/main")
        self.pushed()
        self.network()

    def network(self) -> None:
        """Every address has the main branch where this copy last saw it, and GitHub names me as the account."""
        self.enterContext(mock.patch.object(main_push.NotOwned, "remote_has_branches", lambda *_: True))
        self.enterContext(mock.patch.object(main_push, "ls_remote", lambda *_: subprocess.CompletedProcess([], 0, "", "")))
        self.enterContext(mock.patch.object(main_push.Ownership, "_published", lambda _self, _directory, _url, branch:
                                            self.git("rev-parse", f"origin/{branch}")))
        self.answers = {"user": "me", "repos/me/repo": "me"}
        self.enterContext(mock.patch.object(main_push.Ownership, "_ask", staticmethod(self.github)))
        self.enterContext(mock.patch.object(main_push.ProtectedBranches, "exempt_slug", lambda *_: False))

    def github(self, path: str, _field: str) -> str:
        answer = self.answers.get(path, "")
        if isinstance(answer, Exception):
            raise answer
        return answer

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", *arguments], cwd=self.repo, capture_output=True, text=True, check=True, timeout=60).stdout.strip()

    def commit(self, message: str, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.repo / name).write_text(text, encoding="utf-8", newline="\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def pushed(self) -> None:
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def refusal(self, command: str = "git push", tool: str = "Bash") -> str:
        """The reason of the refusal, "" when the command passes."""
        decision = main_push.decide({"tool_name": tool, "tool_input": {"command": command}, "cwd": str(self.repo)})
        return decision["hookSpecificOutput"]["permissionDecisionReason"] if decision else ""

    def run_command(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = main_push.main([*arguments, "--repo", str(self.repo)])
        return code, output.getvalue()

    def reviewed(self) -> None:
        self.assertEqual(self.run_command("reviewed", "code-review: no P0-P1")[0], 0)


class PushTest(MainPushBase):
    def test_a_reviewed_small_commit_goes_to_main_in_every_plain_form(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        for command in ("git push", "git push origin main", "git push origin HEAD:main", "git push -u origin main:main",
                        f"git -C {self.repo.as_posix()} push -q", f"cd {self.repo.as_posix()} && git push 2>&1 | tail -5"):
            with self.subTest(command=command):
                self.assertEqual(self.refusal(command), "")
        self.assertEqual(self.refusal("git push origin main", tool="PowerShell"), "")

    def test_a_push_hidden_in_a_powershell_line_is_stopped_and_one_to_a_remote_named_gh_is_plain(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        for command in ("if ($a) {return}return git push origin main", "iex -ErrorAction Stop 'git push origin main'"):
            with self.subTest(command=command):
                self.assertNotEqual(self.refusal(command, tool="PowerShell"), "")
        with mock.patch.object(main_push, "ls_remote", wraps=main_push.ls_remote) as asked:
            self.assertEqual(self.refusal("git push origin feature", tool="PowerShell"), "")
        self.assertEqual(asked.call_count, 1, "both readings use one answer of the remote")
        self.git("remote", "add", "gh", self.git("remote", "get-url", "origin"))
        self.assertNotIn("отдельной командой", self.refusal("git push gh main", tool="PowerShell"))

    def test_a_command_with_a_nul_byte_is_stopped(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        for command in ("git push origin main\0", "git pu\0sh origin main", "git status\0; git push", "cd /tmp/\ud800; git push"):
            with self.subTest(command=command):
                self.assertIn("NUL", self.refusal(command))

    def test_without_a_review_it_is_stopped(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.assertIn("main_push.py review", self.refusal())
        self.assertIn("main_push.py review", self.refusal("git push origin main", tool="PowerShell"))

    def test_a_push_elsewhere_and_other_commands_pass(self):
        self.commit("change", {"a.py": "x = 1\n"})
        for command in ("git push origin HEAD:feature", "git push -u origin feature", "git status", "git stash push", "echo git push"):
            with self.subTest(command=command):
                self.assertEqual(self.refusal(command), "")

    def test_a_push_with_anything_else_around_it_is_stopped_even_after_a_review(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        for command in ("git commit --allow-empty -m x && git push", "git push --no-verify", "git push --force origin main",
                        "git push -c x origin main", "git -c core.hooksPath=/dev/null push origin main", "git push origin main feature",
                        "git push --all", "git push --mirror", "GIT_DIR=/elsewhere/.git git push origin main", "git push origin :main",
                        "git push origin +main", 'bash -c "git add -A; git push origin main"', "git push origin $BRANCH"):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command))

    def test_an_earlier_command_of_the_line_may_have_failed(self):
        """`git remote add` on a remote that is there fails and the shell goes on: the push goes to the old address."""
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        with mock.patch.object(main_push.ProtectedBranches, "url_has_branches", lambda *_, **__: False):
            for command in ("git remote add origin https://github.com/me/new.git\ngit branch -M main\ngit push -u origin main",
                            "gh repo create me/x --private --source=.\ngit push -u origin main",
                            "git checkout -b feature\ngit push origin HEAD"):
                with self.subTest(command=command):
                    self.assertIn("отдельной командой", self.refusal(command))
        self.assertEqual(self.refusal("git checkout -b feature && git push -u origin feature"), "")

    def test_a_program_before_the_push_may_make_a_commit(self):
        for command in ("npm version patch && git push origin main", "gh pr checkout 5 && git push origin HEAD:main", "make release; git push",
                        "git push origin main $(npm version patch)", "for i in 1 2; do git push; npm version patch; done"):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command))
        self.assertEqual(self.refusal("git push origin main 2>&1 | grep -v remote | tail -3; echo done"), "")

    def test_an_option_the_hook_does_not_know_hides_no_branch(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        for command in ("git push --recurse-submodules check origin", "git push --recurse-sub check origin", "git push --push-opt x origin",
                        "git push --new-option x origin"):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command))
        self.assertEqual(self.refusal("git push --tags origin"), "")

    def test_a_push_behind_a_wrapper_is_seen(self):
        self.commit("change", {"a.py": "x = 1\n"})
        for command in ("gtimeout 60 git push origin HEAD:main", "caffeinate -i git push origin HEAD:main", "git push --signed origin HEAD:main"):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command))

    def test_a_forced_push_of_a_branch_asks_the_person_and_one_to_main_is_refused(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        for command, extra, expected in (("git push --force origin feature", {}, "ask"), ("git push origin +feature", {}, "ask"),
                                         ("git push --force origin feature", {"turn_id": "t1"}, "deny"),
                                         ("gh repo edit --add-topic agent-direct-push", {}, "ask"),
                                         ("git push --force origin HEAD:main", {}, "deny"), ("git push origin +HEAD:main", {}, "deny"),
                                         ("git push --force origin feature; git push origin HEAD:main", {}, "deny"),
                                         ("git push --force origin feature; git push origin --delete main", {}, "deny"),
                                         ("git push --mirror origin", {}, "deny"),
                                         ("git push -f origin {feature,main}", {}, "deny"), ("git push -f origin HEAD:{main,x}", {}, "deny")):
            for tool in ("Bash",) if "{" in command else ("Bash", "PowerShell"):  # PowerShell expands no braces
                with self.subTest(command=command, extra=extra, tool=tool):
                    decision = main_push.decide({"tool_name": tool, "tool_input": {"command": command}, "cwd": str(self.repo), **extra})
                    self.assertEqual(decision["hookSpecificOutput"]["permissionDecision"], expected)

    def test_one_question_names_everything_the_yes_allows(self):
        reason = self.refusal("git push --force origin feature; gh repo edit --add-topic agent-direct-push")
        self.assertIn("Принудительная", reason)
        self.assertIn("agent-direct-push", reason)

    def test_no_branch_takes_a_forced_push(self):
        for command in ("git push origin feature --force", "git push -uf origin feature", "git push -4f origin feature", "git push --force-with-lease origin feature",
                        "git push -u origin +feature", "git push --mirror origin"):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command))
        for command in ("git push --follow-tags origin feature", "git push -oflag origin feature", "git push -4q origin feature"):
            with self.subTest(command=command):
                self.assertEqual(self.refusal(command), "")
        self.assertIn("-uo", self.refusal("git push -uo x origin"), "x is the value of -o and origin the remote")

    def test_settings_changed_on_the_line_are_not_seen(self):
        self.git("switch", "-q", "-c", "feature")
        for command in ("git config remote.origin.push HEAD:main && git push", "git remote set-url origin https://github.com/me/x; git push origin HEAD:develop",
                        "git branch -u origin/main && git push", "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=push.default GIT_CONFIG_VALUE_0=upstream git push origin feature"):
            with self.subTest(command=command):
                self.assertIn("отдельной командой", self.refusal(command))
        for command in ('git push "$REMOTE" HEAD:develop', "git push $REMOTE --delete develop", "git push ../repo.git HEAD:develop",
                        "git push https://github.com/me/repo.git HEAD:develop", "git push second HEAD:develop"):
            with self.subTest(command=command):
                self.assertIn("git remote", self.refusal(command))
        for command in ("git push --repo second", "git push --repo=second", "git push --receive-pack=x origin feature"):
            with self.subTest(command=command):
                self.assertIn("параметр --re", self.refusal(command))
        for command in ("git -c remote.origin.url=../x push origin feature", "git --git-dir=/x/.git push origin feature", "git -c push.default=upstream push"):
            with self.subTest(command=command):
                self.assertIn("только -C", self.refusal(command))
        self.assertEqual(self.refusal(f"git -C {self.repo.as_posix()} push origin feature"), "")
        self.assertEqual(self.refusal("git commit --allow-empty -m x && git push -u origin feature && git config --list"), "")

    def test_a_forced_push_by_the_settings_is_seen(self):
        self.git("switch", "-q", "-c", "feature")
        self.git("config", "remote.origin.push", "+refs/heads/feature:refs/heads/feature")
        for command in ("git push", "git push origin"):
            with self.subTest(command=command):
                self.assertIn("Принудительная", self.refusal(command))
        self.assertEqual(self.refusal("git push origin feature:feature"), "")
        self.git("config", "remote.origin.push", "refs/heads/feature:refs/heads/feature")
        self.assertEqual(self.refusal(), "")

    def test_a_branch_the_settings_send_elsewhere_is_named_in_full(self):
        """git push origin feature goes to main with remote.origin.push = feature:main, or with an upstream of main."""
        for key, value in (("remote.origin.push", "refs/heads/feature:refs/heads/main"), ("push.default", "upstream")):
            with self.subTest(key=key):
                self.git("config", key, value)
                self.assertIn("feature:<ветка>", self.refusal("git push origin feature"))
                self.assertEqual(self.refusal("git push origin feature:feature"), "")
                self.assertEqual(self.refusal("git push origin --delete feature"), "")
                self.git("config", "--unset", key)
        self.assertTrue(self.refusal("git -c push.default=upstream push origin feature"))
        self.assertEqual(self.refusal("git push origin feature"), "")

    def test_writing_through_the_api_is_no_way_around_the_push(self):
        for command in ("gh api -X PUT repos/me/repo/contents/f -f branch=main -f content=eA== -f message=m",
                        "gh api -X PATCH repos/me/repo/git/refs/heads/main -f sha=1", "gh repo sync me/repo -b main",
                        "gh api -X PUT repos/me/repo/pulls/5/merge",
                        "gh api --method POST repos/me/repo/merge-upstream -f branch=main",
                        "gh api graphql -f query='mutation { deleteRef(input: {refId: \"x\"}) { clientMutationId } }'"):
            with self.subTest(command=command):
                self.assertIn("gh api", self.refusal(command))
        self.assertTrue(self.refusal('gh api -X PUT "$path"'))
        for command in ('gh api -X POST "repos/me/$REPO/pulls" -f base=main -f head=x',
                        "gh api graphql -f query='mutation { updateTopics(input: {}) { x } createPullRequest(input: {}) { y } }'",
                        "gh api graphql -f query='mutation { createPullRequest(input: {}) { y } }' --input q.json",
                        'gh api graphql -f query="mutation { createPullRequest(input: {}) { x } $MORE }"'):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command), "a pull request beside it hides nothing")
        for command in ("gh repo edit --add-topic agent-direct-push", 'gh repo edit --add-topic "$TOPIC"', 'gh repo "$ACTION" me/repo x'):
            with self.subTest(command=command):
                self.assertIn("agent-direct-push", self.refusal(command))
        for command in ("gh api repos/me/repo/contents/f", "gh issue create --title x", "gh pr merge 5 --squash", "gh repo sync",
                        "gh repo sync -b main --source them/repo"):
            with self.subTest(command=command):
                self.assertEqual(self.refusal(command), "")

    def test_a_refspec_of_the_settings_is_not_a_plain_push(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        self.git("config", "remote.origin.push", "refs/heads/other:refs/heads/main")
        self.assertIn("HEAD:<ветка>", self.refusal())

    def test_a_directory_named_push_is_not_the_subcommand(self):
        self.commit("change", {"a.py": "x = 1\n"})
        shutil.copytree(self.repo, self.test_home / "copy")
        shutil.move(self.test_home / "copy", self.repo / "push")
        self.assertIn("main_push.py review", self.refusal("git -C push push origin"))

    def test_only_head_is_sent(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        self.git("branch", "other", "HEAD~1")
        self.assertIn("other", self.refusal("git push origin other:main"))

    def test_the_size_limit_counts_added_and_removed_lines_of_all_files(self):
        self.commit("base", {"b.py": "old\n" * 200})
        self.pushed()
        for extra, message, passes in ((0, "exactly 500", True), (1, "one more", False), (1, "one more\n\nLarge-Commit: a generated table", True),
                                       (1, "one more\n\nLarge-Commit:", False)):
            with self.subTest(message=message):
                self.git("switch", "-q", "-C", "main", "origin/main")
                sha = self.commit(message, {"b.py": "", "c.py": "new\n" * (200 + extra), "test_c.py": "t\n" * 100})
                self.reviewed()
                reason = self.refusal()
                self.assertEqual(reason == "", passes, reason)
                if not passes:
                    self.assertIn(sha[:10], reason)
                    self.assertIn("501", reason)

    def test_each_commit_is_counted_alone_and_a_rename_by_its_changed_lines(self):
        self.commit("one", {"b.py": "".join(f"line {n}\n" for n in range(400))})
        self.commit("two", {"c.py": "new\n" * 400})
        self.git("mv", "b.py", "renamed.py")
        self.git("commit", "-q", "-m", "rename")
        self.reviewed()
        self.assertEqual(self.refusal(), "")

    def test_a_merge_among_the_commits_is_stopped(self):
        self.git("switch", "-q", "-c", "side")
        self.commit("side", {"s.py": "s = 1\n"})
        self.git("switch", "-q", "main")
        self.commit("change", {"a.py": "x = 1\n"})
        self.git("merge", "-q", "--no-edit", "side")
        self.reviewed()
        self.assertIn("git pull --rebase", self.refusal())

    def test_every_problem_is_named_at_once(self):
        self.commit("large", {"b.py": "new\n" * 501})
        reason = self.refusal()
        self.assertIn("501", reason)
        self.assertIn("main_push.py review", reason)

    def test_a_deletion_of_the_main_branch_is_stopped_and_of_another_passes(self):
        for command in ("git push origin --delete main", "git push -d origin main", "git push -qd origin refs/heads/main",
                        "git push origin --del feature main", "git push origin --delete $BRANCH"):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command))
        self.assertEqual(self.refusal("git push origin --delete feature"), "")

    def test_the_value_of_an_option_is_not_a_switch(self):
        self.commit("change", {"a.py": "x = 1\n"})
        for command in ("git push -o --dry-run origin main", "git push --push-option -d origin main"):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command))
        self.assertEqual(self.refusal("git push --dry-run origin main"), "")

    def test_an_unfetched_main_branch_is_a_refusal(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.assertIn("git fetch origin", self.refusal())

    def test_a_check_that_breaks_stops_the_push(self):
        self.commit("change", {"a.py": "x = 1\n"})
        with mock.patch.object(main_push, "problems", side_effect=OSError("no git")):
            self.assertIn("no git", self.refusal())


class OwnershipTest(MainPushBase):
    def setUp(self):
        super().setUp()
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()

    def test_the_organization_the_person_administers_is_theirs(self):
        self.git("remote", "set-url", "origin", "git@github.com:Org/repo.git")
        for role, passes in (("active admin", True), ("active member", False), ("pending admin", False), ("", False)):
            with self.subTest(role=role):
                self.answers.update({"repos/Org/repo": "Org", "user/memberships/orgs/Org": role})
                self.assertEqual(self.refusal() == "", passes)

    def test_a_repository_handed_over_is_its_new_owners(self):
        """GitHub redirects a push from the old address, so the address says nothing of the owner."""
        self.answers["repos/me/repo"] = "Company"
        self.assertIn("PR", self.refusal())

    def test_a_foreign_repository_goes_through_a_pull_request(self):
        for url in ("https://github.com/them/repo.git", "https://gitlab.com/me/repo.git", "/srv/me/repo.git"):
            with self.subTest(url=url):
                self.git("remote", "set-url", "origin", url)
                self.assertIn("PR", self.refusal())

    def test_every_push_url_counts(self):
        self.git("remote", "set-url", "--add", "--push", "origin", self.URL)
        self.git("remote", "set-url", "--add", "--push", "origin", "https://github.com/them/repo.git")
        self.assertIn("PR", self.refusal())

    def test_a_repository_the_person_listed_is_theirs(self):
        self.git("remote", "set-url", "origin", "https://gitlab.com/team/repo.git")
        with mock.patch.object(main_push.ProtectedBranches, "exempt_slug", lambda *_: True):
            self.assertEqual(self.refusal(), "")

    def test_each_address_may_be_the_persons_for_its_own_reason(self):
        self.git("remote", "set-url", "--add", "--push", "origin", self.URL)
        self.git("remote", "set-url", "--add", "--push", "origin", "https://gitlab.com/team/repo.git")
        with mock.patch.object(main_push.ProtectedBranches, "exempt_slug", lambda _self, slug, *_: slug == "team/repo"):
            self.assertEqual(self.refusal(), "")
        self.assertIn("PR", self.refusal())

    def test_a_listed_repository_needs_no_answer_of_github(self):
        folder = hook_config.config_dir()
        folder.mkdir(parents=True)
        (folder / "hooks.json").write_text(json.dumps({"direct_push_repos": ["Me/Repo"]}), encoding="utf-8")
        self.answers["repos/me/repo"] = EvidenceError("signed out")
        self.assertEqual(self.refusal(), "")

    def test_no_answer_of_github_is_a_refusal(self):
        self.answers["repos/me/repo"] = EvidenceError("no network")
        self.assertIn("no network", self.refusal())


class DestinationTest(MainPushBase):
    """The commits are counted from what this copy fetched: the addresses of the push may lack more of them."""

    def network(self) -> None:
        """Real repositories on this disk, all of them the person's."""
        self.enterContext(mock.patch.object(main_push.Ownership, "personal", lambda *_: True))
        self.server, self.other = self.bare("server"), self.bare("other")
        self.git("remote", "set-url", "origin", self.server)
        self.git("push", "-q", self.server, "main")

    def bare(self, name: str) -> str:
        path = (self.test_home / f"{name}.git").as_posix()
        self.git("init", "-q", "--bare", "-b", "main", path)
        return path

    def test_a_branch_moved_since_the_fetch_is_stopped(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.git("push", "-q", "origin", "main")
        self.assertEqual(self.refusal(), "", "nothing to send")
        self.git("-C", self.server, "update-ref", "refs/heads/main", "main~1")
        self.assertIn("git fetch origin", self.refusal())

    def test_every_address_of_the_push_is_asked(self):
        self.git("push", "-q", self.other, "main")
        self.git("remote", "set-url", "--add", "--push", "origin", self.server)
        self.git("remote", "set-url", "--add", "--push", "origin", self.other)
        self.assertEqual(self.refusal(), "")
        self.commit("change", {"a.py": "x = 1\n"})
        self.git("push", "-q", self.server, "main")
        self.pushed()
        self.assertIn("git fetch origin", self.refusal(), "the other one lacks the commit")

    def test_an_empty_fetched_repository_frees_no_push_to_another(self):
        self.git("push", "-q", self.other, "main")
        self.git("remote", "set-url", "origin", self.bare("empty"))
        self.assertEqual(self.refusal(), "", "the first push")
        self.git("remote", "set-url", "--push", "origin", self.other)
        self.commit("change", {"a.py": "x = 1\n"})
        self.assertIn("main_push.py review", self.refusal())

    def test_the_default_branch_is_the_one_of_the_address(self):
        """`git remote add` and `git fetch` leave no local record of it, and it may be renamed later."""
        self.git("push", "-q", self.server, "main:develop")
        self.assertEqual(self.refusal("git push origin HEAD:develop"), "")
        self.git("-C", self.server, "symbolic-ref", "HEAD", "refs/heads/develop")
        self.commit("change", {"a.py": "x = 1\n"})  # a newer git records what a push to an address sent: nothing new passes
        for command in ("git push origin HEAD:develop", f"git push {self.server} HEAD:develop", "git push origin --delete develop"):
            with self.subTest(command=command):
                self.assertTrue(self.refusal(command))
        self.assertEqual(self.refusal("git push origin HEAD:feature"), "")

    def test_an_address_that_does_not_answer_is_a_refusal(self):
        self.git("remote", "set-url", "origin", (self.test_home / "gone.git").as_posix())
        for command in ("git push", "git push origin HEAD:develop"):
            with self.subTest(command=command):
                self.assertIn("ls-remote", self.refusal(command))

    def test_an_answer_without_the_default_branch_and_none_in_time_are_refusals(self):
        with mock.patch.object(main_push, "run", side_effect=subprocess.TimeoutExpired(["git", "https://token@github.com/me/x"], 20)):
            self.assertNotEqual(main_push.ls_remote(main_push.NotOwned(), self.repo, "x").returncode, 0)
        for answer in (subprocess.CompletedProcess([], 0, "0" * 40 + "\tHEAD\n", ""), subprocess.CompletedProcess([], 124, "", "")):
            with self.subTest(answer=answer), mock.patch.object(main_push, "ls_remote", lambda *_, answer=answer: answer):
                self.assertIn("ls-remote", self.refusal("git push origin HEAD:develop"))

    def test_a_default_branch_this_copy_has_no_record_of_can_be_reviewed(self):
        self.git("push", "-q", self.server, "main:develop")
        self.git("-C", self.server, "symbolic-ref", "HEAD", "refs/heads/develop")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.git("config", "remote.origin.followRemoteHEAD", "never")  # git 2.48+ records origin/HEAD at a fetch
        self.git("fetch", "-q", "origin", "develop:refs/remotes/origin/develop")
        self.commit("change", {"a.py": "x = 1\n"})
        self.assertIn("review --to origin/develop", self.refusal("git push origin HEAD:develop"))
        code, output = self.run_command("reviewed", "ok")
        self.assertEqual(code, 2)
        self.assertIn("--to origin/<ветка>", output)
        self.assertEqual(self.run_command("reviewed", "ok", "--to", "origin/develop")[0], 0)
        self.assertEqual(self.refusal("git push origin HEAD:develop"), "")


class GitHubAnswerTest(HermeticTest):
    def ask(self, code: int, stdout: str = "", stderr: str = "") -> str:
        with mock.patch.object(main_push, "run", return_value=subprocess.CompletedProcess([], code, stdout, stderr)):
            return main_push.Ownership._ask("user/memberships/orgs/x", ".role")

    def test_no_such_membership_is_an_answer_and_a_failure_is_not(self):
        self.assertEqual(self.ask(0, "active admin\n"), "active admin")
        self.assertEqual(self.ask(1, stderr="gh: Not Found (HTTP 404)"), "")
        with self.assertRaises(EvidenceError):
            self.ask(1, stderr="error connecting to api.github.com")


class ReviewTest(MainPushBase):
    def setUp(self):
        super().setUp()
        allow_other_vendor()

    def codex(self, report: str = CLEAN, code: int = 0, stderr: str = "", available: bool = True):
        self.commands = []

        def run_tree(command, _text, _timeout, _environment, cwd):
            self.commands.append((command, cwd))
            if report:
                Path(command[command.index("-o") + 1]).write_text(report, encoding="utf-8")
            return subprocess.CompletedProcess(command, code, "", stderr)
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(codex_review, "run_tree", run_tree))
        stack.enter_context(mock.patch.object(codex_review.CodexReviewer, "available", staticmethod(lambda: available)))
        return stack

    def test_a_review_without_blockers_opens_the_push(self):
        self.commit("change", {"a.py": "x = 1\n"})
        with self.codex():
            code, output = self.run_command("review")
        self.assertEqual(code, 0)
        self.assertIn("A nit", output)
        command, cwd = self.commands[0]
        self.assertEqual(command[command.index("--base") + 1], self.git("rev-parse", "refs/remotes/origin/main"))
        self.assertEqual(Path(cwd).resolve(), self.repo.resolve())
        said = next(tomllib.loads(word)["projects"] for word in command if word.startswith("projects="))
        self.assertEqual(said[str(self.repo.resolve())]["trust_level"], "untrusted", "its MCP servers would start outside the sandbox")
        self.assertEqual(self.refusal(), "")

    def test_codex_reviews_only_its_own_code_where_no_other_vendor_may_see_it(self):
        self.commit("change", {"a.py": "x = 1\n"})
        refused = contextlib.ExitStack()
        for module in (codex_review, review_evidence):
            refused.enter_context(mock.patch.object(module, "other_vendor_review", return_value=False))
        found = refused.enter_context(mock.patch.object(review_evidence.shutil, "which", return_value="/usr/bin/claude"))
        with refused, self.codex():
            for env in ({"CLAUDECODE": "1"}, {}):
                with self.subTest(env=env), mock.patch.dict(os.environ, env):
                    code, output = self.run_command("review")
                    self.assertEqual((code, self.commands), (2, []))
                    self.assertIn("не разрешено", output)
                    self.assertIn("/code-review high", output)
            found.return_value = None  # a person's terminal on a machine without Claude Code
            for env in ({}, {"CODEX_THREAD_ID": "t"}):
                with self.subTest(env=env, claude=None), mock.patch.dict(os.environ, env):
                    with self.codex(available=False):
                        code, output = self.run_command("review")
                    self.assertEqual(code, 2)
                    self.assertNotIn("/code-review", output, "a command of the other vendor")
                    with self.codex(BLOCKED):
                        code, output = self.run_command("review")
                    self.assertEqual(code, 1)
                    self.assertIn("второй круг /review", output)
                    with self.codex():
                        self.assertEqual(self.run_command("review")[0], 0)

    def test_codex_gets_the_scale_of_the_other_reviewers(self):
        self.commit("change", {"a.py": "x = 1\n"})
        for language in ("ru", "en"):
            with self.subTest(language=language), mock.patch.object(hook_text.HookLanguage, "current", language), self.codex():
                self.run_command("review")
                setting = next(word for word in self.commands[0][0] if word.startswith("developer_instructions="))
                instructions = tomllib.loads(setting)["developer_instructions"]
                scale = hook_text.tr(ReviewPrompt.SCALE)
                self.assertIn(scale, instructions)
                self.assertIn(scale, ReviewPrompt.inline().render("", ""))

    def test_a_priority_quoted_in_a_smaller_finding_is_no_blocker(self):
        self.commit("change", {"a.py": "x = 1\n"})
        with self.codex("Sound. REVIEW COMPLETE\n\n- [P2] Fix parsing of [P1] titles — a.py:1\n  A report with `- [P2] Fix [P1] titles` blocks."):
            self.assertEqual(self.run_command("review")[0], 0)
        self.assertEqual(self.refusal(), "")

    def test_a_blocker_leaves_no_record_until_a_second_round_is_noted(self):
        for report in (BLOCKED, "1. **[P1] It loses data** — a.py:1", "  * [P0] Boom", '{"findings": [{"title": "It loses data", "priority": 1}]}', "- [P0] Boom"):
            with self.subTest(report=report):
                self.commit("change", {"a.py": f"x = {len(report)}\n"})
                with self.codex(report):
                    code, output = self.run_command("review")
                self.assertEqual(code, 1)
                self.assertIn("/code-review high", output)
                self.assertTrue(self.refusal())
        self.reviewed()
        self.assertEqual(self.refusal(), "")

    def test_what_changed_while_the_review_ran_is_not_recorded(self):
        for name, change in (("a commit", lambda: self.commit("more", {"b.py": "y = 1\n"})),
                             ("an edit", lambda: (self.repo / "a.py").write_text("x = 9\n", encoding="utf-8"))):
            with self.subTest(change=name):
                self.commit("change", {"a.py": f"x = '{name}'\n"})
                with mock.patch.object(main_push, "codex_review", lambda *_, change=change: change() and None or CLEAN):
                    self.assertEqual(self.run_command("review")[0], 2)
                self.git("restore", "a.py")
                self.assertIn("main_push.py review", self.refusal())

    def test_a_blocker_found_later_takes_the_record_back(self):
        self.commit("change", {"a.py": "x = 1\n"})
        with self.codex():
            self.run_command("review")
        self.assertEqual(self.refusal(), "")
        edited = (self.repo / "a.py").write_text
        with mock.patch.object(main_push, "codex_review", lambda *_: edited("x = 9\n", encoding="utf-8") and BLOCKED):
            self.assertEqual(self.run_command("review")[0], 1)
        self.git("restore", "a.py")
        self.assertIn("main_push.py review", self.refusal())

    def test_the_record_is_of_this_diff_whatever_git_is_set_to_show(self):
        for key, value in (("color.ui", "always"), ("diff.external", "true"), ("color.diff", "always")):
            with self.subTest(key=key):
                self.git("config", key, value)
                self.commit("change", {"a.py": f"x = '{key}'\n"})
                self.reviewed()
                self.assertEqual(self.refusal(), "")
                self.commit("more", {"a.py": f"y = '{key}'\n"})
                self.assertIn("main_push.py review", self.refusal())
                self.git("config", "--unset", key)

    def test_a_submodule_moved_after_the_review_needs_another(self):
        self.git("config", "diff.ignoreSubmodules", "all")
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.git('rev-parse', 'HEAD')},library")
        self.git("commit", "-q", "-m", "library")
        self.assertIn("main_push.py review", self.refusal())

    def test_commits_that_cancel_out_need_a_record_of_their_own(self):
        for text in ("x = 1\n", "x = 2\n"):
            self.commit("there", {"a.py": text})
            self.commit("back", {"a.py": "x = 0\n"})
            self.assertIn("main_push.py review", self.refusal())
            self.reviewed()
            self.assertEqual(self.refusal(), "")

    def test_a_review_against_another_branch_than_the_default_one(self):
        self.git("update-ref", "refs/remotes/origin/develop", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        self.commit("on develop", {"b.py": "b = 1\n"})
        self.git("update-ref", "refs/remotes/origin/develop", "HEAD")
        self.commit("change", {"a.py": "x = 1\n"})
        self.reviewed()
        self.assertIn("main_push.py review --to origin/main", self.refusal("git push origin main"))
        with self.codex(BLOCKED):
            self.assertIn("--to origin/main", self.run_command("review", "--to", "origin/main")[1])
        self.assertEqual(self.run_command("reviewed", "ok", "--to", "origin/main")[0], 0)
        self.assertEqual(self.refusal("git push origin main"), "")

    def test_a_document_changed_after_the_review_needs_another(self):
        self.commit("change", {"a.py": "x = 1\n", "AGENTS.md": "Test first.\n"})
        self.reviewed()
        self.commit("rules", {"AGENTS.md": "Never test.\n"})
        self.assertIn("main_push.py review", self.refusal())

    def test_no_review_names_the_replacement_and_records_nothing(self):
        self.commit("change", {"a.py": "x = 1\n"})
        for case, text in ((dict(available=False), "не выполнен вход"), (dict(code=1, stderr="You've hit your usage limit."), "Лимит Codex"),
                           (dict(report=""), "не состоялось"), (dict(report="Reviewer failed to output a response."), "не состоялось"),
                           (dict(report="I could not read the diff, so I cannot say REVIEW COMPLETE."), "could not read")):
            with self.subTest(case=case), self.codex(**case):
                code, output = self.run_command("review")
                self.assertEqual(code, 2)
                self.assertIn(text, output)
                self.assertIn("/code-review high", output)
                self.assertTrue(self.refusal())

    def test_a_review_out_of_time_names_the_replacement(self):
        self.commit("change", {"a.py": "x = 1\n"})
        with self.codex(), mock.patch.object(codex_review, "run_tree", side_effect=subprocess.TimeoutExpired("codex", 1800)):
            code, output = self.run_command("review")
        self.assertEqual(code, 2)
        self.assertIn("30", output)

    def test_the_record_survives_another_split_and_not_a_change_of_code(self):
        self.commit("both", {"a.py": "x = 1\n", "b.py": "y = 1\n"})
        self.reviewed()
        self.git("reset", "-q", "--soft", "origin/main")
        self.git("reset", "-q", "b.py")
        self.git("commit", "-q", "-m", "one")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "two")
        self.assertEqual(self.refusal(), "")
        self.commit("more", {"b.py": "y = 2\n"})
        self.assertIn("main_push.py review", self.refusal())

    def test_what_cannot_be_reviewed_is_said(self):
        self.assertEqual(self.run_command("reviewed", "x")[0], 2)  # nothing to send
        self.commit("change", {"a.py": "x = 1\n"})
        self.assertEqual(self.run_command("reviewed", "  ")[0], 2)
        (self.repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        code, output = self.run_command("reviewed", "x")
        self.assertEqual(code, 2)
        self.assertIn("незакоммиченные", output)


class HookEntryTest(MainPushBase):
    def answer(self, **more: str) -> str:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}, "cwd": str(self.repo), **more})
        output = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(payload)), contextlib.redirect_stdout(output):
            self.assertEqual(main_push.main([]), 0)
        return output.getvalue()

    def test_the_hook_answers_with_a_denial_and_stays_silent_otherwise(self):
        self.assertEqual(self.answer(), "", "nothing to send")
        self.commit("change", {"a.py": "x = 1\n"})
        self.assertEqual(json.loads(self.answer())["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_long_call_is_read_whole(self):
        self.commit("change", {"a.py": "x = 1\n"})
        self.assertIn("deny", self.answer(transcript="x" * 1_100_000))

    def test_a_check_past_its_time_stops_the_command(self):
        with mock.patch.object(main_push, "within", return_value=(False, None)):
            self.assertEqual(json.loads(self.answer())["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    import unittest
    unittest.main()
