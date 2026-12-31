"""Findings confirmed by a run: what blocks, how a proof is checked, where reproductions run."""

from __future__ import annotations

import contextlib
import copy
import inspect
import io
import json
import re
import os
import shutil
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest  # noqa: E402

import review_common  # noqa: E402
import review_evidence  # noqa: E402
from review_common import GitAdapter, ProofCheck, ReviewSandbox, VcsAdapter, blocks  # noqa: E402


def finding(priority="P1", command="", observed="", **extra) -> dict:
    return {"priority": priority, "file": "a.py", "line": 1, "title": "t", "body": "b",
            "proof": {"command": command, "observed": observed, "expected": ""}, **extra}


def git(*argv: str, cwd: Path) -> str:
    return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *argv], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


class BlocksTest(HermeticTest):
    def test_only_a_confirmed_p0_p1_blocks_and_old_receipts_still_do(self):
        self.assertTrue(blocks(finding(confirmed=True)))
        self.assertFalse(blocks(finding(confirmed=False)))
        self.assertFalse(blocks(finding("P2", confirmed=True)))
        self.assertTrue(blocks({"priority": "P0"}), "a receipt from before confirmation keeps blocking")


class ChangedLinesTest(HermeticTest):
    def test_only_lines_inside_hunks_count_whatever_they_start_with(self):
        from review_common import PatchSet

        patch = ("diff --git a/a.cc b/a.cc\n--- a/a.cc\n+++ b/a.cc\n@@ -1,2 +1,3 @@\n ctx\n-old\n+++counter;\n"
                 "+s = \"a\u2028+b\"\n---x;\n"
                 "diff --git a/b.py b/b.py\nnew file mode 100644\n--- /dev/null\n+++ b/b.py\n@@ -0,0 +1 @@\n+y = 1\n")
        self.assertEqual(PatchSet(patch).changed_lines(), 5)


class CarriageReturnTest(HermeticTest):
    def test_a_lone_cr_in_code_does_not_pass_the_rest_for_a_document(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repo = Path(directory.name)
        git("init", "-q", cwd=repo)
        digests = []
        for number in range(3):
            (repo / "a.py").write_bytes(b"x = '\rdiff --git a/x.md b/x.md'\ny = %d\n" % number)
            git("add", "-A", cwd=repo)
            git("commit", "-qm", str(number), cwd=repo)
            if number:
                patches = review_common.PatchSet(GitAdapter().patch(review_common.Publication("git", "layer", repo, None, "HEAD~1", None, head="HEAD")))
                self.assertEqual((patches.files, patches.doc_files), (["a.py"], []))
                self.assertIn(f"+y = {number}", "".join(patches.parts))
                digests.append(patches.digest())
        self.assertNotEqual(*digests)


class SpacedPathsTest(HermeticTest):
    """A file whose path holds a space is in the review and the digest like any other: git does not quote spaces,
    and a header that did not parse used to drop the file, so a change to it passed unreviewed."""

    def test_a_file_with_a_space_counts_in_a_real_diff(self):
        from review_common import PatchSet

        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            git("init", "-q", "-b", "main", cwd=repo)
            (repo / "two words.py").write_text("a = 1\n")
            (repo / "old name.py").write_text("x = 1\n" * 20)
            git("add", ".", cwd=repo)
            git("commit", "-q", "-m", "base", cwd=repo)
            git("checkout", "-q", "-b", "feature", cwd=repo)
            (repo / "two words.py").write_text("a = 2\n")
            git("mv", "old name.py", "new name.py", cwd=repo)
            (repo / "new name.py").write_text("x = 1\n" * 19 + "x = 2\n")
            git("commit", "-qam", "change", cwd=repo)
            patches = review_evidence.Repository(repo).patch("main")
            self.assertEqual(sorted(patches.files), ["new name.py", "two words.py"])
            changed = PatchSet(patches.text().replace("a = 2", "a = 3"))
            self.assertNotEqual(changed.digest(), patches.digest(), "a change to the spaced file changes the digest")

    def test_a_header_that_does_not_parse_is_kept(self):
        from review_common import PatchSet

        for odd in ("diff --git a/x b/y z\n@@ -1 +1 @@\n-a\n+b\n", "diff --git unknown format.md\n@@ -1 +1 @@\n-a\n+b\n"):
            with self.subTest(odd=odd):
                self.assertEqual(len(PatchSet(odd).parts), 1, "a header that does not parse stays, .md or not")
        renamed = ('diff --git a/old one.py b/new one.py\n--- a/old one.py\n+++ b/new one.py\n@@ -1 +1 @@\n-a\n+b\n'
                   'diff --git a/a b.txt b/c d.md\nsimilarity index 100%\nrename from a b.txt\nrename to "c d.md"\n'
                   'diff --git a/x\u2028y.py b/x\u2028y.py\n--- a/x\u2028y.py\n+++ b/x\u2028y.py\n@@ -1 +1 @@\n-a\n+b\n')
        self.assertEqual(PatchSet(renamed).files, ["new one.py", "x\u2028y.py"], "the new name; a document renamed to stays out")


class MinorFindingsTest(HermeticTest):
    def test_at_most_three_p3_stay_and_only_p0_p1_are_run(self):
        findings = [finding("P3", command=f"python3 p{index}.py", observed="x") for index in range(5)]
        findings.insert(2, finding("P2", command="python3 two.py", observed="y"))
        findings.append(finding("P1", command="python3 one.py", observed="z"))
        findings.append(finding("P0", command="python3 zero.py", observed="w"))
        review_common.cap_minor(findings)
        self.assertEqual([item["priority"] for item in findings], ["P3", "P3", "P2", "P3", "P1", "P0"])
        self.assertEqual([item["proof"]["command"] for item in findings], ["", "", "", "", "python3 one.py", "python3 zero.py"])

    def test_p2_p3_carry_no_proof_label(self):
        self.assertEqual(review_common.proof_label({"priority": "P2", "confirmed": False}), "")
        self.assertEqual(review_common.proof_label({"priority": "P3", "confirmed": True}), "")
        self.assertTrue(review_common.proof_label({"priority": "P1", "confirmed": False}))

    def test_the_first_three_p3_stay_in_place_even_when_two_are_equal(self):
        findings = [finding("P3", title=title) for title in ("A", "B", "C", "A")]
        review_common.cap_minor(findings)
        self.assertEqual([item["title"] for item in findings], ["A", "B", "C"])

    def test_both_reviewers_cap_the_answer_before_running_proofs(self):
        answer = {"completed": True, "summary": "s", "fixed": [], "findings": [finding("P3") for _ in range(6)]}
        self.assertEqual(len(review_common.ClaudeReviewer._checked(json.loads(json.dumps(answer)))["findings"]), 3)
        for sandbox in ("no sandbox", ""):
            reviewer = review_common.CodexReviewer(Path("/tmp"))
            with self.subTest(sandbox=sandbox), \
                    mock.patch.object(review_common.SandboxSupport, "codex", return_value=sandbox), \
                    mock.patch.object(reviewer, "_exec", return_value=json.loads(json.dumps(answer))), \
                    mock.patch.object(review_common.ProofCheck, "confirm",
                                      lambda check, findings: self.assertLessEqual(len(findings), 3)):
                self.assertEqual(len(reviewer.review_and_prove("d", "p", Path("/tmp"), Path("/tmp"))["findings"]), 3)


class ProofCheckTest(HermeticTest):
    def test_a_finding_is_confirmed_only_when_the_rerun_prints_what_was_quoted(self):
        calls = []

        def rerun(prompt, schema):
            calls.append(prompt)
            return {"results": [{"index": 1, "exit_code": 1, "output": "Traceback ...\nAssertionError:   2  !=  3\n"},
                                {"index": 2, "exit_code": 0, "output": "all good"}]}

        findings = [finding(command="python3 repro.py", observed="AssertionError: 2 != 3"),
                    finding(command="python3 other.py", observed="KeyError"),
                    finding(command="", observed="")]
        ProofCheck(rerun).confirm(findings)
        self.assertEqual([item["confirmed"] for item in findings], [True, False, False])
        self.assertEqual(len(calls), 1)
        self.assertIn("1. python3 repro.py", calls[0])
        self.assertNotIn("3. ", calls[0], "a finding without a proof is not rerun")
        self.assertEqual(findings[0]["proof_check"]["exit_code"], 1)

    def test_nothing_to_rerun_asks_nobody(self):
        findings = [finding()]
        ProofCheck(lambda prompt, schema: self.fail("no rerun expected")).confirm(findings)
        self.assertFalse(findings[0]["confirmed"])

    def test_a_missing_rerun_result_leaves_the_finding_unconfirmed(self):
        findings = [finding(command="make test", observed="FAIL")]
        ProofCheck(lambda prompt, schema: {"results": []}).confirm(findings)
        self.assertFalse(findings[0]["confirmed"])


class ReviewSandboxTest(HermeticTest):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve() / "repo"
        (self.repo / "pkg").mkdir(parents=True)
        git("init", "--quiet", cwd=self.repo)
        git("config", "core.autocrlf", "false", cwd=self.repo)  # Git for Windows turns it on for the machine
        (self.repo / "pkg" / "a.py").write_bytes(b"committed\n")
        git("add", ".", cwd=self.repo)
        git("commit", "--quiet", "-m", "one", cwd=self.repo)
        (self.repo / "pkg" / "a.py").write_text("uncommitted edit\n")

    def worktrees(self) -> int:
        return git("worktree", "list", cwd=self.repo).count("\n")

    def test_a_git_review_runs_in_a_worktree_at_head_that_goes_away(self):
        with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()) as cwd:
            self.assertNotEqual(cwd, self.repo / "pkg")
            self.assertEqual((cwd / "a.py").read_text(), "committed\n")
            (cwd / "repro.py").write_text("print('x')\n")
            self.assertEqual(self.worktrees(), 2)
        self.assertFalse(cwd.exists())
        self.assertEqual(self.worktrees(), 1)
        self.assertEqual((self.repo / "pkg" / "a.py").read_text(), "uncommitted edit\n")

    def test_a_reset_puts_the_copy_back_to_its_commit_without_the_projects_hooks(self):
        (self.repo / ".gitignore").write_text("*.db\n")
        git("add", ".gitignore", cwd=self.repo)
        git("commit", "--quiet", "-m", "ignore", cwd=self.repo)
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)  # a git without hook templates makes no hooks folder
        hook.write_text("#!/bin/sh\ntouch \"$(git rev-parse --show-toplevel)/pkg/hooked.db\"\n")
        hook.chmod(0o755)
        sandbox = ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter())
        with sandbox as cwd:
            (cwd / "a.py").write_text("changed by a proof\n")
            (cwd / "repro.py").write_text("print('x')\n")
            (cwd / "state.db").write_text("ignored state\n")
            (cwd / "__pycache__").mkdir()
            (cwd / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"")
            (cwd / "node_modules").mkdir()
            cwd.parent.joinpath("node_modules").mkdir()
            self.assertEqual(sorted(ReviewSandbox.changed(cwd.parent)), ["pkg/a.py", "pkg/repro.py"])
            sandbox.reset("HEAD", keep=("node_modules",))
            self.assertEqual((cwd / "a.py").read_text(), "committed\n")
            self.assertFalse((cwd / "repro.py").exists())
            self.assertFalse((cwd / "state.db").exists(), "an ignored file a proof made goes too")
            self.assertFalse((cwd / "hooked.db").exists(), "the project's post-checkout hook did not run")
            self.assertTrue((cwd / "node_modules").is_dir())
            self.assertEqual(ReviewSandbox.changed(cwd.parent), [])

    def test_a_reset_undoes_what_a_proof_staged_committed_or_made_a_repository_of(self):
        head = git("rev-parse", "HEAD", cwd=self.repo).strip()
        sandbox = ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter())
        with sandbox as cwd:
            def stage(name: str, content: str) -> None:
                (cwd / name).write_text(content)
                git("add", "-A", cwd=cwd)

            def commit() -> None:
                stage("a.py", "committed by a proof\n")
                git("commit", "-qm", "proof", cwd=cwd)

            def nested() -> None:
                (cwd / "nested").mkdir()
                git("init", "-q", cwd=cwd / "nested")
                (cwd / "nested" / "f.py").write_text("x\n")

            def hidden(flag: str) -> None:
                git("update-index", flag, "a.py", cwd=cwd)
                (cwd / "a.py").write_text("hidden from git\n")

            def line_ends() -> None:
                (cwd.parent / ".gitattributes").write_text("* text eol=crlf\n")
                (cwd / "a.py").unlink()
                git("checkout", "a.py", cwd=cwd)
                self.assertEqual((cwd / "a.py").read_bytes(), b"committed\r\n")

            for name, spoil in (("skip-worktree", lambda: hidden("--skip-worktree")), ("assume-unchanged", lambda: hidden("--assume-unchanged")),
                                ("sparse checkout", lambda: git("sparse-checkout", "set", "--no-cone", "/nothing", cwd=cwd.parent)),
                                ("line ends", line_ends),
                                ("staged edit", lambda: stage("a.py", "staged\n")), ("staged new file", lambda: stage("new.py", "x\n")),
                                ("commit", commit), ("nested repository", nested)):
                with self.subTest(name):
                    spoil()
                    sandbox.reset(head)
                    self.assertEqual((cwd / "a.py").read_bytes(), b"committed\n")
                    self.assertEqual(sorted(path.name for path in cwd.iterdir()), ["a.py"])
                    self.assertEqual(git("rev-parse", "HEAD", cwd=cwd).strip(), head)
                    self.assertEqual(git("status", "--porcelain", cwd=cwd), "")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo).strip(), head, "the repository's own branch stays")

    def test_a_sparse_copy_stays_as_sparse_as_it_was_made(self):
        (self.repo / "big").mkdir()
        (self.repo / "big" / "b.py").write_text("x\n")
        git("add", "big", cwd=self.repo)
        git("commit", "--quiet", "-m", "two", cwd=self.repo)
        git("checkout", "--quiet", "--", "pkg/a.py", cwd=self.repo)
        git("sparse-checkout", "set", "pkg", cwd=self.repo)
        sandbox = ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter())
        with sandbox as cwd:
            if (cwd.parent / "big").exists():
                self.skipTest("this git makes a full copy of a sparse one")
            for spoil in (["sparse-checkout", "disable"], ["sparse-checkout", "set", "big"]):
                with self.subTest(spoil):
                    git(*spoil, cwd=cwd.parent)
                    sandbox.reset("HEAD")
                    self.assertEqual((cwd / "a.py").read_text(), "committed\n")
                    self.assertFalse((cwd.parent / "big").exists())
                    self.assertEqual(git("status", "--porcelain", cwd=cwd.parent), "")

    def test_a_copy_git_cannot_put_back_or_read_is_an_error(self):
        real = review_common.run
        for broken, call in (("checkout", lambda sandbox: sandbox.reset("HEAD")), ("clean", lambda sandbox: sandbox.reset("HEAD")),
                             ("status", lambda sandbox: sandbox.changed(sandbox.worktree))):
            def run(args, *rest, **options):
                if broken in args:
                    return subprocess.CompletedProcess(args, 1, "", f"fatal: {broken} is broken")
                return real(args, *rest, **options)

            sandbox = ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter())
            with self.subTest(broken), sandbox, \
                    mock.patch.object(review_common, "run", run), self.assertRaisesRegex(RuntimeError, f"{broken} is broken"):
                call(sandbox)

    def test_the_worktree_goes_away_also_when_the_review_fails(self):
        with self.assertRaises(RuntimeError):
            with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()) as cwd:
                raise RuntimeError("reviewer crashed")
        self.assertFalse(cwd.exists())
        self.assertEqual(self.worktrees(), 1)

    def test_a_copy_left_by_an_ended_run_goes_away_with_the_next_review(self):
        def leftover(age: float) -> Path:
            folder = Path(tempfile.mkdtemp(prefix="review-worktree-"))
            git("worktree", "add", "--detach", "--quiet", str(folder), "HEAD", cwd=self.repo)
            os.utime(folder, (time.time() - age, time.time() - age))
            self.addCleanup(lambda: subprocess.run(["git", "worktree", "remove", "--force", str(folder)], cwd=self.repo,
                                                   capture_output=True, timeout=60))
            return folder

        stale, running = leftover(ReviewSandbox.STALE + 60), leftover(60)
        with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()):
            pass
        self.assertFalse(stale.exists())
        self.assertTrue(running.exists(), "a copy of a review that may still run stays")
        self.assertEqual(self.worktrees(), 2)

    def test_a_reviewer_that_changes_a_working_copy_in_place_voids_the_review(self):
        status = self.repo / "status.txt"
        status.write_text("clean\n")

        class InPlace(VcsAdapter):
            names = ("inplace",)

            def status_command(self, untracked):
                return [sys.executable, "-c", f"print(open({str(status)!r}).read())"]

        with ReviewSandbox(self.repo, self.repo, InPlace()) as cwd:
            self.assertEqual(cwd, self.repo)
        with self.assertRaisesRegex(RuntimeError, "изменил рабочую копию"):
            with ReviewSandbox(self.repo, self.repo, InPlace()):
                status.write_text("M some/file\n")

    def test_a_limit_does_not_hide_a_working_copy_changed_in_place(self):
        """The next reviewer would take the changed copy for the reviewed one."""
        class InPlace(VcsAdapter):
            def status_command(self, untracked: bool = True) -> list[str]:
                return ["git", "status", "--porcelain"]

        with self.assertRaises(review_common.WorkingCopyChanged):
            with ReviewSandbox(self.repo, self.repo, InPlace()) as cwd:
                (cwd / "stray.txt").write_text("left by the first reviewer")
                raise review_common.LimitReached("resets at five")
        with self.assertRaises(review_common.LimitReached), ReviewSandbox(self.repo, self.repo, InPlace()):
            raise review_common.LimitReached("resets at five")

    def test_a_proof_that_prints_the_folder_of_its_copy_is_compared_without_it(self):
        def status(observed: str, output: str) -> str:
            answer = {"results": [{"index": 1, "exit_code": 0, "output": output}]}
            return ProofCheck(lambda prompt, schema: answer).recheck([finding("P1", command="python check.py", observed=observed)])[0]
        one, two = "/var/t/review-worktree-a_1", "/private/var/t/review-worktree-b2"
        self.assertEqual(status(f"{one}/pkg/a.py: bad import", f"checked\n{two}/pkg/a.py: bad import\n"), "open")
        self.assertEqual(status("C:\\t\\review-worktree-a1\\a.py: bad", "C:\\t\\review-worktree-b2\\a.py: bad"), "open")
        self.assertEqual(status(f"{one}/pkg/a.py: bad import", f"{two}/pkg/a.py: fine"), "fixed")
        self.assertEqual(status(f"{one}/pkg/a.py: bad import", f"{two}/other/a.py: bad import"), "fixed", "the same in another file")
        self.assertEqual(status(f"{one}/a.py: bad import", f"{two}/pkg/a.py: bad import"), "fixed", "a file of the top folder")
        self.assertEqual(status(f"{one}/", "fine"), "fixed")

    def test_a_limit_during_the_rerun_is_named_and_keeps_the_findings_blocking(self):
        def out_of_limit(prompt, schema):
            raise review_common.LimitReached("codex exit 1: You've hit your usage limit, try again at 5:33 PM")

        check, item = ProofCheck(out_of_limit), finding("P1", command="python -c 1", observed="boom")
        check.confirm([item])
        self.assertTrue(blocks(item))
        again = ProofCheck(out_of_limit)
        self.assertEqual(again.recheck([item]), ["unknown"])
        for problem in (check.problem, again.problem):
            self.assertIn("try again at 5:33 PM", problem)
            self.assertFalse(review_common.settled([problem]), "the next review of the same diff runs again")

    def test_the_status_after_a_review_in_place_gets_the_budget_it_was_given(self):
        class InPlace(VcsAdapter):
            names = ("inplace",)

            def status_command(self, untracked):
                return [sys.executable, "-c", "print('clean')"]

        timeouts = []
        real_run = review_common.run

        def run(command, cwd, timeout):
            timeouts.append(timeout)
            return real_run(command, cwd, timeout)

        with mock.patch.object(review_common, "run", run):
            with ReviewSandbox(self.repo, self.repo, InPlace(), status=7):
                timeouts.clear()
        self.assertEqual(timeouts, [7])


class EvidenceVerdictTest(HermeticTest):
    def verdict(self, findings: list[dict]) -> review_evidence.Verdict:
        repository = mock.Mock(root=Path("/r"), default_base=lambda: "main")
        store = mock.Mock(review_pointer=lambda head: {"digest": "d", "base": "main"}, tests=lambda head: [],
                          review_at=lambda digest: {"reviewer": "R", "findings": findings, "disputes": {}, "files": []})
        evidence = review_evidence.Evidence(repository, store)
        verdict = review_evidence.Verdict([], [], [])
        evidence._judge_review("h" * 40, verdict)
        return verdict

    def test_an_unconfirmed_p1_is_shown_but_does_not_stop_the_publication(self):
        verdict = self.verdict([finding(confirmed=False)])
        self.assertTrue(verdict.passed)
        self.assertTrue(any("не подтверждена запуском" in warning for warning in verdict.warnings))

    def test_a_confirmed_p1_stops_it(self):
        self.assertFalse(self.verdict([finding(confirmed=True)]).passed)

    def test_the_commands_it_names_run_in_a_folder_with_a_space(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "my repo"
            root.mkdir()
            git("init", "-q", cwd=root)
            (root / "a.py").write_text("x = 1\n")
            git("add", "-A", cwd=root)
            git("commit", "-qm", "one", cwd=root)
            evidence = review_evidence.Evidence(review_evidence.Repository(root), review_evidence.ReceiptStore(Path(directory) / "receipts"))
            problems = evidence.verdict().problems
        self.assertEqual(len(problems), 2)
        for problem in problems:
            self.assertIn(f"--repo {shlex.quote(str(root))} ", problem)


class ReviewAfterPushTest(HermeticTest):
    """A push moves origin/HEAD to HEAD: the diff from it is empty, and only an earlier base can be reviewed."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        top = Path(directory.name).resolve()
        git("init", "--bare", "-q", "-b", "main", str(top / "origin.git"), cwd=top)
        git("clone", "-q", str(top / "origin.git"), "work", cwd=top)
        self.work = top / "work"
        git("config", "user.email", "t@example.com", cwd=self.work)
        git("config", "user.name", "T", cwd=self.work)
        self.first = self.commit("a.py", "x = 1\n")
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("remote", "set-head", "origin", "main", cwd=self.work)
        self.store = review_evidence.ReceiptStore(top / "receipts")
        self.requirements = top / "req.md"
        self.requirements.write_text("change x\n")
        reviewer = mock.Mock(label="R", cost_usd=0, warnings=[])
        reviewer.review_and_prove.return_value = {"summary": "ok", "findings": []}
        patcher = mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=reviewer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def commit(self, name: str, content: str) -> str:
        (self.work / name).write_text(content)
        git("add", "-A", cwd=self.work)
        git("commit", "-qm", name, cwd=self.work)
        return git("rev-parse", "HEAD", cwd=self.work).strip()

    def cli(self) -> review_evidence.EvidenceCommands:
        return review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)

    def covered(self) -> bool:
        repository = review_evidence.Repository(self.work)
        return review_evidence.Evidence(repository, self.store).review_for(repository.head()) is not None

    def test_a_pushed_head_is_tested_from_an_earlier_base(self):
        self.commit("test_t.py", "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_t(self):\n        pass\n")
        self.commit("b.py", "y = 2\n")
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        cli = self.cli()
        with contextlib.redirect_stdout(io.StringIO()):
            cli.test([sys.executable, "-m", "unittest"], None, 120)
            self.assertIn("нечего", self.store.tests(cli.repository.head())[-1]["base_run"]["skipped"])
            cli.test([sys.executable, "-m", "unittest"], None, 120, base=self.first)
        self.assertEqual(self.store.tests(cli.repository.head())[-1]["base_run"]["base"], self.first)

    def test_a_pushed_head_is_reviewed_from_an_earlier_base(self):
        self.commit("b.py", "y = 2\n")
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        with self.assertRaisesRegex(review_evidence.EvidenceError, "no code changes"):
            self.cli().review(self.requirements)
        self.assertEqual(self.cli().review(self.requirements, base=self.first), 0)
        self.assertTrue(self.covered())

    def test_a_reviewer_that_fails_leaves_no_receipt_and_asks_for_a_retry(self):
        self.commit("b.py", "y = 2\n")
        reviewer = review_evidence.ReviewerChoice.make(self.work)
        reviewer.label = "Codex (gpt, medium)"
        for error in (subprocess.TimeoutExpired("codex", 780), FileNotFoundError("codex")):
            reviewer.review_and_prove.side_effect = error
            with self.subTest(error=error), \
                    self.assertRaisesRegex(review_evidence.EvidenceError, f"Codex.*{type(error).__name__}.*review"):
                self.cli().review(self.requirements)
            self.assertFalse(self.covered())

    def limited(self, label: str, reason: str):
        reviewer = mock.Mock(label=label, cost_usd=0, warnings=["of the first attempt"])
        reviewer.review_and_prove.side_effect = review_common.LimitReached(reason)
        return reviewer

    def test_a_reviewer_out_of_its_limit_hands_the_round_to_the_other_one(self):
        self.commit("b.py", "y = 2\n")
        folders = []

        def look(description, patch, cwd, scratch=None, carried=(), deadline=None):
            folders.append((Path(cwd), deadline - time.monotonic(), (Path(cwd) / "stray.txt").exists()))
            return {"summary": "ok", "findings": [finding("P2")]}

        for first, second in (("Codex (gpt, high)", "Claude (opus, high)"), ("Claude (opus, high)", "Codex (gpt, high)")):
            with self.subTest(first=first):
                limited = self.limited(first, "You've hit your usage limit, try again at 5:33 PM")
                refuse = limited.review_and_prove.side_effect

                def leave_a_file(*arguments, **options):
                    (Path(arguments[2]) / "stray.txt").write_text("left by the first reviewer")
                    raise refuse

                limited.review_and_prove.side_effect = leave_a_file
                other = mock.Mock(label=second, cost_usd=0, warnings=[])
                other.review_and_prove.side_effect = look
                self.requirements.write_text(f"change x, {first}\n")  # another requirement: the diff is reviewed anew
                out = io.StringIO()
                with mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=limited), \
                        mock.patch.object(review_evidence.ReviewerChoice, "instead_of", return_value=other) as instead, \
                        contextlib.redirect_stdout(out):
                    self.assertEqual(self.cli().review(self.requirements), 0)
                instead.assert_called_once()
                receipt = self.store.review_by_digest(self.store.review_pointer(self.cli().repository.head())["digest"])
                self.assertEqual((receipt["reviewer"], receipt["reviewers"]), (second, [second]))
                for shown in (out.getvalue(), " ".join(self.warnings())):
                    for part in (first, second, "try again at 5:33 PM"):
                        self.assertIn(part, shown)
                self.assertEqual(len(receipt["switched"]), 1)
                self.assertNotIn("of the first attempt", receipt["warnings"])
                _folder, left, stray = folders[-1]
                self.assertFalse(stray, "the other reviewer reads the commit, not what the first one left")
                self.assertGreater(left, review_evidence.REVIEW_SECONDS - 120, "the other reviewer gets its own time")

    def test_what_the_first_reviewer_proved_fixed_stays_fixed_after_the_handover(self):
        self.commit("b.py", "y = 2\n")
        reviewer = review_evidence.ReviewerChoice.make(self.work)
        reviewer.review_and_prove.return_value = {"summary": "bad", "findings": [
            finding("P1", command="python b.py", observed="boom", title=title, confirmed=True) for title in ("gone", "stays")]}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.cli().review(self.requirements), 1)
        self.commit("b.py", "y = 3\n")
        limited = self.limited("Codex (gpt)", "resets at five")
        limited.recheck.return_value = ["fixed", "open"]
        other = mock.Mock(label="Claude (opus)", cost_usd=0, warnings=[])
        other.recheck.side_effect = lambda items, cwd, deadline: ["unknown"] * len(items)  # no sandbox: it runs nothing
        other.review_and_prove.return_value = {"summary": "ok", "findings": []}
        with mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=limited), \
                mock.patch.object(review_evidence.ReviewerChoice, "instead_of", return_value=other), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.cli().review(self.requirements)
        self.assertEqual([item["title"] for item in other.review_and_prove.call_args.kwargs["carried"]], ["stays"])
        receipt = self.store.review_by_digest(self.store.review_pointer(self.cli().repository.head())["digest"])
        self.assertEqual([item["title"] for item in receipt["resolved"]], ["gone"])

    def test_after_a_handover_to_a_reviewer_without_a_sandbox_its_p1_blocks(self):
        """Codex would have run the proof: a limit must not turn the gate into advice."""
        self.commit("b.py", "y = 2\n")
        answer = {"completed": True, "summary": "bad", "findings": [finding("P1", title="breaks"), finding("P2", title="a nicety")]}
        for reason, code in (("no sandbox here", 1), (None, 0)):  # with a sandbox an unconfirmed finding was run and refuted
            claude = review_common.ClaudeReviewer(self.work)
            self.store = review_evidence.ReceiptStore(self.requirements.parent / f"receipts-{code}")
            with self.subTest(reason=reason), \
                    mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=self.limited("Codex (gpt)", "resets at five")), \
                    mock.patch.object(review_evidence.ReviewerChoice, "instead_of", return_value=claude), \
                    mock.patch.object(review_common.SandboxSupport, "claude", return_value=reason), \
                    mock.patch.object(review_common.HeadlessClaude, "ask", return_value=(json.loads(json.dumps(answer)), 0.1)), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.cli().review(self.requirements), code, out.getvalue())
                self.assertEqual("dispute" in out.getvalue(), bool(reason))

    def test_the_other_reviewer_reads_the_commit_the_round_began_with(self):
        head, seen = self.commit("b.py", "y = 2\n"), []
        limited = self.limited("Codex (gpt)", "resets at five")

        def commit_meanwhile(*arguments, **options):
            self.commit("late.py", "z = 3\n")
            raise review_common.LimitReached("resets at five")

        limited.review_and_prove.side_effect = commit_meanwhile
        other = mock.Mock(label="Claude (opus)", cost_usd=0, warnings=[])
        other.review_and_prove.side_effect = lambda description, patch, cwd, *rest, **options: (
            seen.append(git("rev-parse", "HEAD", cwd=Path(cwd)).strip()) or {"summary": "ok", "findings": []})
        with mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=limited), \
                mock.patch.object(review_evidence.ReviewerChoice, "instead_of", return_value=other), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.cli().review(self.requirements)
        self.assertEqual(seen, [head])

    def warnings(self) -> list[str]:
        return review_evidence.Evidence(self.cli().repository, self.store).verdict(("review",)).warnings

    def test_when_both_reviewers_are_out_of_their_limits_nothing_is_recorded(self):
        self.commit("b.py", "y = 2\n")
        codex, claude = self.limited("Codex (gpt)", "resets at five"), self.limited("Claude (opus)", "resets at six")
        with mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=codex), \
                mock.patch.object(review_evidence.ReviewerChoice, "instead_of", return_value=claude), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(review_evidence.EvidenceError) as caught:
            self.cli().review(self.requirements)
        for part in ("Codex (gpt)", "resets at five", "Claude (opus)", "resets at six"):
            self.assertIn(part, str(caught.exception))
        self.assertEqual((codex.review_and_prove.call_count, claude.review_and_prove.call_count), (1, 1))
        self.assertFalse(self.covered())

    def test_without_another_reviewer_the_limit_is_the_error(self):
        self.commit("b.py", "y = 2\n")
        with mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=self.limited("Codex (gpt)", "resets at five")), \
                mock.patch.object(review_evidence.ReviewerChoice, "instead_of", return_value=None), \
                self.assertRaisesRegex(review_evidence.EvidenceError, "Codex \\(gpt\\).*resets at five"):
            self.cli().review(self.requirements)
        self.assertFalse(self.covered())

    def test_another_failure_does_not_change_the_reviewer(self):
        self.commit("b.py", "y = 2\n")
        reviewer = review_evidence.ReviewerChoice.make(self.work)
        for error in (RuntimeError("codex exit 1: exceeded retry limit, last status: 429"), subprocess.TimeoutExpired("codex", 1)):
            reviewer.review_and_prove.side_effect = error
            with self.subTest(error=error), mock.patch.object(review_evidence.ReviewerChoice, "instead_of") as instead, \
                    self.assertRaises(review_evidence.EvidenceError):
                self.cli().review(self.requirements)
            instead.assert_not_called()

    def test_a_base_that_leaves_out_an_unpublished_commit_is_refused(self):
        hidden = self.commit("b.py", "y = 2\n")
        self.commit("c.py", "z = 3\n")
        with self.assertRaisesRegex(review_evidence.EvidenceError, "не покрывает"):
            self.cli().review(self.requirements, base=hidden)
        self.assertFalse(self.covered())
        self.store.put_review({"kind": "review", "head": git("rev-parse", "HEAD", cwd=self.work).strip(), "base": hidden,
                               "digest": "d", "files": [], "findings": [], "disputes": {}, "completed": True})
        self.assertFalse(self.covered(), "a receipt from such a base does not open the gate")


class TestsFailOnBaseTest(HermeticTest):
    """A change of the code needs a test that fails on the code before it: run with HEAD's tests on the base."""

    real_programs = ("git",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        top = Path(directory.name).resolve()
        git("init", "--bare", "-q", "-b", "main", str(top / "origin.git"), cwd=top)
        git("clone", "-q", str(top / "origin.git"), "work", cwd=top)
        self.work = top / "work"
        git("config", "user.email", "t@example.com", cwd=self.work)
        git("config", "user.name", "T", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 1\n", "test_m.py": self.unit_test(1)})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("remote", "set-head", "origin", "main", cwd=self.work)
        self.store = review_evidence.ReceiptStore(top / "receipts")

    @staticmethod
    def unit_test(value: int) -> str:
        return f"import unittest\nfrom m import f\n\n\nclass T(unittest.TestCase):\n    def test_f(self):\n        self.assertEqual(f(), {value})\n"

    def commit(self, files: dict[str, str]) -> None:
        for name, content in files.items():
            (self.work / name).write_text(content)
        git("add", "-A", cwd=self.work)
        git("commit", "-qm", "change", cwd=self.work)

    def run_tests(self, **options) -> review_evidence.Verdict:
        repository = review_evidence.Repository(self.work)
        cli = review_evidence.EvidenceCommands(repository, self.store)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.test([sys.executable, "-m", "unittest", "discover", "-s", "."], None, 120, **options)
        return review_evidence.Evidence(repository, self.store).verdict(("test",))

    def test_a_change_said_to_keep_the_behaviour_passes_with_its_reason_on_record(self):
        self.commit({"m.py": "def f():\n    return 2 - 1\n"})
        verdict = self.run_tests(no_behavior_change="refactoring: the same value, written differently")
        self.assertEqual(verdict.problems, [])
        receipt = self.store.tests(review_evidence.Repository(self.work).head())[-1]
        self.assertEqual(receipt["base_run"]["reason"], "refactoring: the same value, written differently")

    def test_a_base_that_fails_without_the_new_tests_proves_nothing(self):
        # The tests need a file git ignores: the copy at the base has none and fails whatever the tests are.
        (self.work / ".gitignore").write_text("local_settings.py\n")
        (self.work / "local_settings.py").write_text("VALUE = 1\n")
        self.commit({"test_m.py": "import local_settings\n" + self.unit_test(1)})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 2 - 1\n", "test_m.py": "import local_settings\n" + self.unit_test(1) + "# touched\n"})
        verdict = self.run_tests()
        self.assertEqual(verdict.problems, [])
        self.assertTrue(any("невозможна" in warning for warning in verdict.warnings), verdict.warnings)
        receipt = self.store.tests(review_evidence.Repository(self.work).head())[-1]
        self.assertNotEqual(receipt["base_run"]["control_exit"], 0)

    def test_the_control_run_does_not_get_the_file_a_project_hook_would_make(self):
        # The project's post-checkout hook makes the ignored file the tests need: the copy is made without hooks, and
        # the control run's reset must not run it either, or a failure for want of that file passes for a real one.
        (self.work / ".gitignore").write_text("local_settings.py\n")
        (self.work / "local_settings.py").write_text("VALUE = 1\n")
        self.commit({"test_m.py": "import local_settings\n" + self.unit_test(1)})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        hook = self.work / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(exist_ok=True)  # a git without hook templates makes no hooks folder
        hook.write_text("#!/bin/sh\necho 'VALUE = 1' > \"$(git rev-parse --show-toplevel)/local_settings.py\"\n")
        hook.chmod(0o755)
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": "import local_settings\n" + self.unit_test(2)})
        verdict = self.run_tests()
        receipt = self.store.tests(review_evidence.Repository(self.work).head())[-1]
        self.assertNotEqual(receipt["base_run"]["control_exit"], 0, receipt["base_run"])
        self.assertTrue(any("невозможна" in warning for warning in verdict.warnings), verdict.warnings)

    def base_commands(self, **options) -> tuple[review_evidence.Verdict, list[list[str]]]:
        """The verdict and the commands run in the copy of the base."""
        commands = []
        real = review_evidence.BaseRun._run

        def spy(argv, folder, timeout, top=None):
            commands.append(list(argv))
            return real(argv, folder, timeout, top)
        with mock.patch.object(review_evidence.BaseRun, "_run", staticmethod(spy)):
            verdict = self.run_tests(**options)
        return verdict, commands

    def test_a_suite_without_changed_tests_is_not_run_on_the_base(self):
        self.commit({"m.py": "def f():\n    return 2 - 1\n"})
        verdict, commands = self.base_commands()
        self.assertEqual(commands, [])
        self.assertTrue(any("проходят и на базе" in problem for problem in verdict.problems), verdict.problems)

    def test_only_the_changed_test_modules_run_on_the_base(self):
        self.commit({"test_other.py": "import unittest\n\n\nclass O(unittest.TestCase):\n    def test_o(self):\n        pass\n"})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        verdict, commands = self.base_commands()
        self.assertEqual(verdict.problems, [])
        runner = [sys.executable, "-m", "unittest", "discover", "-s", "."]
        self.assertEqual(commands, [[*runner, "-k", "*test_m.*"], [*runner, "-k", "*test_m.*"]], "the run and its control")

    def test_a_new_test_module_passes_the_control_run_that_finds_no_test(self):
        test_g = "import unittest\nfrom m import g\n\n\nclass G(unittest.TestCase):\n    def test_g(self):\n        self.assertEqual(g(), 3)\n"
        self.commit({"m.py": "def f():\n    return 1\n\n\ndef g():\n    return 3\n", "test_g.py": test_g})
        verdict = self.run_tests()
        self.assertEqual((verdict.problems, [w for w in verdict.warnings if "невозможна" in w]), ([], []))

    def test_a_failed_set_up_in_the_control_run_is_no_pass(self):
        # The base lacks a file git ignores: the narrowed control fails in setUpClass with exit 5, which is no "no test".
        (self.work / ".gitignore").write_text("local_settings.py\n")
        (self.work / "local_settings.py").write_text("VALUE = 1\n")
        db = ("import unittest\n\n\nclass DB(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n"
              "        import local_settings\n\n    def test_db(self):\n        pass\n")
        self.commit({"test_db.py": db})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 2 - 1\n", "test_db.py": db + "\n\nclass More(unittest.TestCase):\n    def test_more(self):\n        import local_settings\n"})
        verdict = self.run_tests()
        self.assertTrue(any("невозможна" in warning for warning in verdict.warnings), (verdict.warnings, verdict.problems))

    def test_suites_finishing_together_keep_both_receipts(self):
        threads = [threading.Thread(target=self.store.add_test, args=("abc", {"command": [str(index)]})) for index in range(20)]
        with mock.patch.object(review_evidence.time, "time", return_value=1.0):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(len(self.store.tests("abc")), 20)

    def test_a_changed_helper_alone_runs_the_whole_suite_on_the_base(self):
        self.commit({"m.py": "def f():\n    return 2 - 1\n", "test_helpers.py": "VALUE = 1\n"})
        _verdict, commands = self.base_commands()
        runner = [sys.executable, "-m", "unittest", "discover", "-s", "."]
        self.assertEqual(commands, [[*runner, "-k", "*test_helpers.*"], runner])

    def test_an_empty_run_of_an_older_python_runs_the_whole_suite_too(self):
        """Before Python 3.12 unittest ends with 0 when it finds no test, and that is no pass on the base."""
        old = "\n" + "-" * 70 + "\nRan 0 tests in 0.000s\n\nOK\n"  # as Python 3.9 prints it
        user = "import unittest\nfrom m import f\nfrom test_helpers import VALUE\n\n\nclass T(unittest.TestCase):\n    def test_f(self):\n        self.assertEqual(f(), VALUE)\n"
        self.commit({"m.py": "def f():\n    return 1\n", "test_m.py": user, "test_helpers.py": "VALUE = 1\n"})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 2\n", "test_helpers.py": "VALUE = 2\n"})
        real = review_evidence.BaseRun._run

        def older(argv, folder, timeout, top=None):
            code, output = real(argv, folder, timeout, top)
            return (0, old) if "NO TESTS RAN" in output else (code, output)
        with mock.patch.object(review_evidence.BaseRun, "_run", staticmethod(older)):
            self.assertEqual(self.run_tests().problems, [])

    def test_only_a_run_that_found_no_test_is_an_empty_one(self):
        for code, output, empty in ((5, "Ran 0 tests in 0.1s\n\nNO TESTS RAN\n", True), (0, "Ran 0 tests in 0.1s\n\nOK\n", True),
                                    (1, "Ran 0 tests in 0.1s\n\nFAILED (errors=1)\n", False),  # setUpClass, before 3.12
                                    (5, "Ran 0 tests in 0.1s\n\nFAILED (errors=1)\n", False),
                                    (0, "Ran 0 tests in 0.1s\n\nOK (skipped=1)\n", False),  # setUpClass, in every version
                                    (0, "Ran 0 tests in 0.1s\n\nOK\nRan 3 tests in 0.1s\n\nOK\n", False), (0, "", False)):
            with self.subTest(code=code, output=output):
                self.assertEqual(review_evidence.UnittestDiscovery.found_none(code, output), empty)

    def test_other_runners_and_a_runner_with_its_own_filter_run_whole_on_the_base(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        for runner in ([sys.executable, "-m", "unittest", "test_m"], [sys.executable, "-m", "unittest", "discover", "-s", ".", "-k", "test_f"]):
            with self.subTest(runner=runner):
                commands = []
                real = review_evidence.BaseRun._run

                def spy(argv, folder, timeout, top=None):
                    commands.append(list(argv))
                    return real(argv, folder, timeout, top)
                repository = review_evidence.Repository(self.work)
                with mock.patch.object(review_evidence.BaseRun, "_run", staticmethod(spy)), \
                        contextlib.redirect_stdout(io.StringIO()):
                    review_evidence.EvidenceCommands(repository, self.store).test(runner, None, 120)
                self.assertEqual(commands[0][-len(runner) + 1:], runner[1:])

    def test_the_suggested_exception_command_parses(self):
        self.commit({"m.py": "def f():\n    return 2 - 1\n"})
        problem = next(p for p in self.run_tests().problems if "проходят и на базе" in p)
        suggested = problem[problem.index("test --no-behavior-change"):].split(" -- ")[0].split()
        with mock.patch.object(review_evidence.EvidenceCommands, "test", return_value=0) as test:
            review_evidence.main([*suggested, "--repo", str(self.work), "--", sys.executable, "-m", "unittest"])
        self.assertTrue(test.call_args.args[3])

    def test_a_new_test_with_a_non_ascii_name_is_run_on_the_base(self):
        test_g = "import unittest\nfrom m import g\n\n\nclass G(unittest.TestCase):\n    def test_g(self):\n        self.assertEqual(g(), 3)\n"
        self.commit({"m.py": "def f():\n    return 1\n\n\ndef g():\n    return 3\n", "test_ëm.py": test_g})
        verdict = self.run_tests()
        self.assertEqual(verdict.problems, [], "the new test fails on the base, so the change is tested")

    def test_tests_of_a_new_folder_run_in_that_folder_on_the_base(self):
        (self.work / "pkg").mkdir()
        self.commit({"pkg/n.py": "def n():\n    return 5\n",
                     "pkg/test_n.py": "import unittest\nfrom n import n\n\n\nclass N(unittest.TestCase):\n"
                                      "    def test_n(self):\n        self.assertEqual(n(), 5)\n"})
        repository = review_evidence.Repository(self.work)
        with contextlib.redirect_stdout(io.StringIO()):
            review_evidence.EvidenceCommands(repository, self.store).test(
                [sys.executable, "-m", "unittest", "discover", "-s", "."], "pkg", 120)
        verdict = review_evidence.Evidence(repository, self.store).verdict(("test",))
        self.assertEqual(verdict.problems, [])

    @unittest.skipIf(os.name == "nt", "a venv keeps its Python in Scripts\\python.exe there")
    def test_a_runner_given_by_a_relative_path_runs_on_the_base_too(self):
        venv = self.work / ".venv" / "bin"
        venv.mkdir(parents=True)
        (self.work / ".gitignore").write_text(".venv/\n")
        (venv / "python").symlink_to(sys.executable)
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        repository = review_evidence.Repository(self.work)
        with contextlib.redirect_stdout(io.StringIO()):
            review_evidence.EvidenceCommands(repository, self.store).test(
                [".venv/bin/python", "-m", "unittest", "discover", "-s", "."], None, 120)
        self.assertEqual(review_evidence.Evidence(repository, self.store).verdict(("test",)).problems, [])

    def test_a_receipt_from_before_completed_was_recorded_is_not_used(self):
        # It may hold a review that stopped short; the next `review` of that diff runs in full.
        self.store.put_review({"kind": "review", "head": "h", "base": "b", "digest": "old", "files": [], "findings": []})
        self.store.put_review({"kind": "review", "head": "h", "base": "b", "digest": "new", "files": [], "findings": [],
                               "completed": True})
        self.assertIsNone(self.store.review_by_digest("old"))
        self.assertEqual(self.store.review_by_digest("new")["digest"], "new")

    def test_a_review_made_before_the_behaviour_claim_does_not_count(self):
        self.commit({"m.py": "def f():\n    return 2 - 1\n"})
        repository = review_evidence.Repository(self.work)
        head = repository.head()
        self.store.put_review({"kind": "review", "head": head, "base": repository.default_base(), "digest": "d",
                               "files": [], "findings": [], "disputes": {}, "reviewer": "R", "warnings": [],
                               "completed": True})
        self.run_tests(no_behavior_change="refactoring")
        verdict = review_evidence.Evidence(repository, self.store).verdict()
        self.assertTrue(any("refactoring" in problem for problem in verdict.problems), verdict.problems)

    def test_dependencies_git_ignores_reach_the_copy_of_the_base(self):
        # npm runners and their packages live in node_modules, which git ignores: the copy of the base needs it.
        (self.work / ".gitignore").write_text("node_modules/\n__pycache__/\n")
        (self.work / "node_modules").mkdir()
        (self.work / "node_modules" / "dep.py").write_text("VALUE = 1\n")
        self.commit({"test_m.py": "import sys\nsys.path.insert(0, 'node_modules')\nimport dep\n" + self.unit_test(1)})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 2 - 1\n"})
        repository = review_evidence.Repository(self.work)
        verdict = self.run_tests()
        receipt = self.store.tests(repository.head())[-1]
        self.assertNotIn("unsupported", receipt["base_run"], receipt["base_run"])
        self.assertTrue(any("проходят и на базе" in problem for problem in verdict.problems), verdict.problems)
        # A new test that fails on the base starts the control run: it must keep the links too.
        self.commit({"m.py": "def f():\n    return 3\n", "test_m.py": "import sys\nsys.path.insert(0, 'node_modules')\n"
                                                                     "import dep\n" + self.unit_test(3)})
        verdict = self.run_tests()
        receipt = self.store.tests(repository.head())[-1]
        self.assertEqual((verdict.problems, receipt["base_run"].get("unsupported")), ([], None), receipt["base_run"])

    def test_the_base_runs_its_own_code_also_where_the_environment_points_at_heads(self):
        # An editable install puts HEAD's src/ on every path of the shared venv; the copy of the base must win.
        (self.work / "src").mkdir()
        self.commit({"src/k.py": "def k():\n    return 1\n"})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        site = self.work.parent / "site"
        site.mkdir()
        (site / "head.pth").write_text(str(self.work / "src") + "\n")
        self.commit({"src/k.py": "def k():\n    return 2\n",
                     "test_k.py": "import site, unittest\nsite.addsitedir(" + repr(str(site)) + ")\nfrom k import k\n\n\n"
                                  "class K(unittest.TestCase):\n    def test_k(self):\n        self.assertEqual(k(), 2)\n"})
        self.assertEqual(self.run_tests().problems, [])

    def test_tests_in_a_jest_folder_count_as_tests(self):
        self.assertTrue(review_evidence.TEST_FILE.search("src/__tests__/x.js"))
        self.assertTrue(review_evidence.TEST_FILE.search("spec/models/user_spec.rb"))

    def test_a_run_started_by_git_leaves_its_repository_alone(self):
        """`git rebase --exec` and a hook of a linked worktree pass GIT_DIR on: the copies' commands would work there."""
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        state = [git(*command, cwd=self.work) for command in (("rev-parse", "--abbrev-ref", "HEAD"), ("rev-parse", "HEAD"))]
        self.enterContext(mock.patch.dict(os.environ, {"GIT_DIR": str(self.work / ".git"), "GIT_INDEX_FILE": str(self.work / ".git" / "index")}))
        with contextlib.redirect_stdout(io.StringIO()):
            code = review_evidence.main(["test", "--repo", str(self.work), "--", sys.executable, "-m", "unittest", "discover", "-s", "."])
        self.assertEqual(code, 0)
        self.assertEqual([git(*command, cwd=self.work) for command in (("rev-parse", "--abbrev-ref", "HEAD"), ("rev-parse", "HEAD"))], state)
        self.assertEqual(git("status", "--porcelain", cwd=self.work), "")

    def test_a_copy_of_the_base_git_cannot_put_back_gives_no_receipt(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        with mock.patch.object(ReviewSandbox, "reset", side_effect=RuntimeError("git clean: broken")), \
                self.assertRaisesRegex(review_evidence.EvidenceError, "git clean: broken"):
            self.run_tests()
        self.assertEqual(self.store.tests(git("rev-parse", "HEAD", cwd=self.work).strip()), [])

    def test_a_change_of_tests_alone_needs_no_run_on_the_base(self):
        self.commit({"test_m.py": self.unit_test(1) + "\n# one more note\n"})
        self.assertEqual(self.run_tests().problems, [])


class ReviewRoundsTest(HermeticTest):
    """Rounds: a full review, then each one reads the changes since the last with its findings to check. From the second
    round on what stays open goes to the backlog (see PublishTest); a later commit gets its round without asking."""

    real_programs = ("git",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        top = Path(directory.name).resolve()
        git("init", "--bare", "-q", "-b", "main", str(top / "origin.git"), cwd=top)
        git("clone", "-q", str(top / "origin.git"), "work", cwd=top)
        self.work = top / "work"
        git("config", "user.email", "t@example.com", cwd=self.work)
        git("config", "user.name", "T", cwd=self.work)
        self.commit("a.py", "x = 1\n")
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("remote", "set-head", "origin", "main", cwd=self.work)
        self.store = review_evidence.ReceiptStore(top / "receipts")
        self.requirements = top / "req.md"
        self.requirements.write_text("change things\n")
        self.calls = []
        self.carried = []
        self.answers = []
        self.deadlines = []

        self.rechecks = []  # what each rerun of earlier proofs answers; "open" for every finding without one
        self.rechecked = []

        def review_and_prove(description, patch, cwd, scratch=None, carried=(), deadline=None):
            self.deadlines.append(deadline)
            self.calls.append((description, patch))
            self.carried.append(list(carried))
            answer = self.answers.pop(0) if self.answers else {"completed": True, "summary": "ok", "findings": []}
            review_common.carry(answer["findings"], carried)  # as the reviewers do after their own findings
            return answer

        def recheck(items, cwd, deadline=None):
            self.rechecked.append([(item["title"], item["proof"]["command"]) for item in items])
            return self.rechecks.pop(0) if self.rechecks else ["open"] * len(items)
        reviewer = mock.Mock(label="R", cost_usd=0, warnings=[])
        reviewer.review_and_prove.side_effect = review_and_prove
        reviewer.recheck.side_effect = recheck
        patcher = mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=reviewer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def commit(self, name: str, content: str) -> None:
        (self.work / name).write_text(content)
        git("add", "-A", cwd=self.work)
        git("commit", "-qm", name, cwd=self.work)

    def review(self, large_diff: str | None = None) -> int:
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.review(self.requirements, large_diff=large_diff)
        self.output = out.getvalue()
        return code

    def receipt(self) -> dict:
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        return self.store.review_by_digest(self.store.review_pointer(head)["digest"])

    def test_a_diff_over_the_limit_is_not_reviewed_without_a_reason(self):
        limit = review_evidence.SPLIT_LINES
        self.commit("big.py", "".join(f"v{index} = {index}\n" for index in range(limit)))
        self.assertEqual(self.review(), 0, "exactly the limit is still reviewed")
        self.commit("more.py", "w = 1\n")
        calls = len(self.calls)
        with self.assertRaisesRegex(review_evidence.EvidenceError, "--large-diff"):
            self.review()
        self.assertEqual(len(self.calls), calls, "the reviewer was not run")

    def test_the_reason_for_a_large_diff_comes_first_for_the_reviewer_and_is_needed_in_every_round(self):
        self.requirements.write_text("x" * 9000)
        self.commit("big.py", "".join(f"v{index} = {index}\n" for index in range(review_evidence.SPLIT_LINES + 1)))
        self.assertEqual(self.review(large_diff="one generated table"), 0)
        self.assertTrue(self.calls[-1][0].startswith(review_evidence.tr("Дифф")), self.calls[-1][0][:200])
        self.assertIn("one generated table", self.calls[-1][0][:8000])
        self.assertEqual(self.receipt()["large_diff"], "one generated table")
        repository = review_evidence.Repository(self.work)
        verdict = review_evidence.Evidence(repository, self.store).verdict(("review",))
        self.assertEqual(sum("one generated table" in warning for warning in verdict.warnings), 1, verdict.warnings)
        self.commit("c.py", "second = 2\n")
        with self.assertRaisesRegex(review_evidence.EvidenceError, "--large-diff"):
            self.review()
        self.assertEqual(self.review(large_diff="one generated table"), 0)

    def test_the_digest_of_a_change_does_not_depend_on_abbreviated_ids(self):
        self.commit("b.py", "b = 1\n")
        repository = review_evidence.Repository(self.work)
        digests = []
        for abbrev in ("7", "12"):
            git("config", "core.abbrev", abbrev, cwd=self.work)
            digests.append(repository.patch(repository.default_base()).digest())
        self.assertEqual(digests[0], digests[1])

    def test_an_old_receipt_of_a_later_round_leaves_its_earlier_reviewers_unknown(self):
        commands = review_evidence.EvidenceCommands
        self.assertEqual(commands._reviewers({"reviewer": "Codex", "round": 2}), ["unknown"])
        self.assertEqual(commands._reviewers({"reviewer": "Codex", "round": 1}), ["Codex"])
        self.assertEqual(commands._reviewers({"reviewer": "Codex", "reviewers": ["Claude", "Codex"], "round": 2}),
                         ["Claude", "Codex"])

    def test_each_round_records_who_reviewed_it(self):
        reviewer = review_evidence.ReviewerChoice.make.return_value
        reviewer.label = "Claude (claude-opus-5-5, high)"
        self.commit("b.py", "first = 1\n")
        self.review()
        reviewer.label = "Codex (gpt, medium)"
        self.commit("c.py", "second = 2\n")
        self.review()
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        receipt = self.store.review_by_digest(self.store.review_pointer(head)["digest"])
        self.assertEqual(receipt["reviewers"], ["Claude (claude-opus-5-5, high)", "Codex (gpt, medium)"])

    def test_the_second_round_sees_only_what_changed_and_the_earlier_findings(self):
        self.commit("b.py", "first = 1\n")
        self.answers.append({"summary": "s", "findings": [finding("P2", title="b.py is wrong")]})
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()
        description, patch = self.calls[1]
        self.assertIn("c.py", patch)
        self.assertNotIn("b.py", patch)
        self.assertIn("b.py is wrong", description)
        receipt = review_evidence.Evidence(review_evidence.Repository(self.work), self.store).review_for(
            review_evidence.Repository(self.work).head())
        self.assertEqual(receipt["round"], 2)

    def test_the_receipt_names_the_skill_files_the_reviewer_opened(self):
        reviewer = review_evidence.ReviewerChoice.make()
        self.commit("b.py", "first = 1\n")
        reviewer.skills_read = ["code-review-skill/SKILL.md", "code-review-skill/references/python.md"]
        started = time.monotonic()
        self.review()
        self.assertEqual(self.receipt()["skills_read"], reviewer.skills_read)
        # Outside a hook the reviewer gets the command line's own time, longer than the publish hook's.
        self.assertGreater(self.deadlines[-1] - started, review_evidence.REVIEW_SECONDS - 60)
        summary = review_evidence.Evidence(review_evidence.Repository(self.work), self.store).verdict().summary
        self.assertIn("прочитаны скиллы: code-review-skill/SKILL.md, code-review-skill/references/python.md", summary)
        self.commit("c.py", "second = 2\n")
        reviewer.skills_read = []
        self.review()
        summary = review_evidence.Evidence(review_evidence.Repository(self.work), self.store).verdict().summary
        self.assertIn("ревьюер не открыл ни одного скилла", summary)
        # A reviewer that reports nothing about the files it opened (Claude): no claim either way.
        del reviewer.skills_read
        self.commit("d.py", "third = 3\n")
        self.review()
        self.assertNotIn("skills_read", self.receipt())
        summary = review_evidence.Evidence(review_evidence.Repository(self.work), self.store).verdict().summary
        self.assertFalse(any("скилл" in line for line in summary))

    def other_vcs(self, counts_rounds: bool) -> None:
        """The working copy as a system other than git sees it: git underneath, its own adapter on top."""
        git_adapter = review_common.GitAdapter()

        class OtherVcs(review_common.VcsAdapter):
            names = ("other",)
            root_command = ["git", "rev-parse", "--show-toplevel"]

            def head_command(self):
                return ["git", "rev-parse", "HEAD"]

            def __getattribute__(self, name):
                own = name in ("names", "root_command", "head_command", "__class__")
                if own or (not counts_rounds and name in ("rounds_identity", "is_ancestor")):
                    return object.__getattribute__(self, name)
                return getattr(git_adapter, name)

        patcher = mock.patch.object(review_common.VcsRegistry, "adapters", return_value=[OtherVcs()])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_another_system_that_names_its_rounds_gets_a_second_round(self):
        self.other_vcs(counts_rounds=True)
        self.commit("b.py", "first = 1\n")
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()
        self.assertEqual(self.receipt()["round"], 2)
        self.assertNotIn("b.py", self.calls[1][1], "the second round reads only what changed")

    def test_a_system_that_cannot_name_its_rounds_reviews_each_time_as_round_one(self):
        self.other_vcs(counts_rounds=False)
        self.commit("b.py", "first = 1\n")
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()
        self.assertEqual(self.receipt()["round"], 1)

    def test_the_round_number_comes_from_the_receipt_not_the_local_history(self):
        self.commit("b.py", "first = 1\n")
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()
        # The same diff reviewed in full from another working copy: the shared receipt says round 1 again.
        self.store.put_review({**self.receipt(), "round": 1})
        self.commit("d.py", "third = 3\n")
        self.assertEqual(self.review(), 0)
        self.assertEqual(self.receipt()["round"], 2)

    def test_a_commit_after_the_second_round_gets_a_third_without_asking(self):
        self.commit("b.py", "first = 1\n")
        self.review()
        self.commit("c.py", "second = 2\n")
        self.answers.append({"summary": "s", "findings": [finding("P1", title="a blocker", confirmed=True)]})
        self.review()
        self.assertIn("в бэклог", self.output, "the second round says publish files what it leaves")
        self.assertNotIn("пользовател", self.output)
        self.commit("c.py", "second = 3\n")
        self.review()
        self.assertEqual(self.receipt()["round"], 3)
        self.assertIn("a blocker", self.calls[2][0], "the third round checks the fix of the second's blocker")
        self.assertNotIn("extra-round", review_evidence.EvidenceCommands.PUBLISH_RULES)

    def test_an_open_blocker_of_the_first_round_is_run_again_in_the_second(self):
        self.commit("b.py", "first = 1\n")
        self.answers.append({"summary": "s", "findings": [finding("P1", title="a blocker", confirmed=True)]})
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()
        self.assertEqual([item["title"] for item in self.carried[1]], ["a blocker"])
        self.assertEqual([title for title, _ in self.rechecked[0]], ["a blocker"])

    def reviewed_with_a_blocker(self, title: str = "a blocker", rerun_failed: bool = False) -> None:
        """A review of HEAD that ends with one P1: confirmed by its run, or left unchecked by a rerun that failed."""
        reviewer = review_evidence.ReviewerChoice.make.return_value
        state = {"proof_unchecked": True, "confirmed": False} if rerun_failed else {"confirmed": True}
        self.answers.append({"summary": "s", "findings": [
            {**finding("P1", title=title, command="python3 -m unittest test_b", observed="boom"), **state}]})
        reviewer.warnings = [review_common.tr("перепроверка не прошла ({name}), находки с доказательством P0–P1 блокируют",
                                              name="timeout")] if rerun_failed else []
        self.assertEqual(self.review(), 1)
        self.assertEqual(self.receipt()["proof_problem"], rerun_failed)
        reviewer.warnings = []

    def dispute(self, number: int) -> None:
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.dispute(number, "the caller checks it")

    def test_a_confirmed_blocker_survives_a_repeated_review_of_the_same_code(self):
        self.commit("b.py", "first = 1\n")
        for number in (1, 2):
            with self.subTest(round=number):
                self.reviewed_with_a_blocker(f"blocker {number}")
                self.rechecked.clear()
                before = self.receipt()["findings"][-1]
                self.assertEqual(self.review(), 1, "the same requirements: the receipt stands")
                self.assertIn(f"blocker {number}", self.output)
                self.requirements.write_text(f"other words {number}\n")
                if number == 2:
                    self.rechecks.append(["fixed"])  # round one's, run again as in any second round
                self.assertEqual(self.review(), 1, "another description fixes nothing")
                self.assertEqual((self.receipt()["findings"], self.receipt()["round"]), ([before], number))
                self.assertNotIn(f"blocker {number}", str(self.rechecked), "the code is the same: nothing to run again")
                description = self.calls[-1][0]
                self.assertIn(f"other words {number}", description, "the new requirements are reviewed")
                self.assertEqual(description.count(f"- P1 a.py blocker {number}"), 1)
            self.rechecks.append(["fixed"])
            self.commit("b.py", f"first = {number + 1}\n")
        self.assertEqual(self.review(), 0, "a commit that fixes it clears it")

    def test_a_blocker_whose_rerun_failed_is_run_again_by_a_repeated_review(self):
        for status, code, confirmed, unchecked in (("open", 1, True, False), ("unknown", 1, False, True), ("fixed", 0, False, False)):
            with self.subTest(status=status):
                self.commit(f"{status}.py", "first = 1\n")
                self.store = review_evidence.ReceiptStore(self.work.parent / f"receipts-{status}")
                self.reviewed_with_a_blocker(rerun_failed=True)
                self.rechecks.append([status])
                calls = len(self.calls)
                self.assertEqual(self.review(), code)
                self.assertEqual(len(self.calls), calls, "the diff was reviewed: only its proof runs")
                receipt = self.receipt()
                [item] = receipt["findings"]
                self.assertEqual((item["confirmed"], bool(item.get("proof_unchecked"))), (confirmed, unchecked))
                self.assertEqual((receipt["resolved"], receipt["warnings"]), ([], []), "nothing was fixed; the failure is over")

    def test_a_rerun_that_fails_again_leaves_the_blocker_for_the_next_review(self):
        self.commit("b.py", "first = 1\n")
        self.reviewed_with_a_blocker(rerun_failed=True)
        failure = review_common.tr("перепроверка не прошла ({name}), находки с доказательством P0–P1 блокируют", name="timeout")
        reviewer = review_evidence.ReviewerChoice.make.return_value
        reviewer.warnings = [failure]
        self.rechecks += [["unknown"], ["open"]]
        self.assertEqual(self.review(), 1)
        self.assertEqual((self.receipt()["proof_problem"], self.receipt()["warnings"]), (True, [failure]))
        reviewer.warnings = []
        self.assertEqual(self.review(), 1)
        self.assertTrue(self.receipt()["findings"][0]["confirmed"])

    def test_a_dispute_survives_a_repeated_review_of_the_same_code(self):
        first = {**finding("P1", title="a blocker", command="python3 -m unittest one", observed="boom"), "confirmed": True}
        other_proof = {**first, "proof": {**first["proof"], "command": "python3 -m unittest two"}}
        unconfirmed = {**first, "confirmed": False}
        for name, before, after, code in (("alone", first, [], 0), ("unconfirmed", unconfirmed, [], 0),
                                          ("another line", first, [{**first, "line": 80}], 1), ("same line", first, [other_proof], 1)):
            with self.subTest(name):
                self.commit("b.py", f"name = {name!r}\n")
                self.store = review_evidence.ReceiptStore(self.work.parent / f"receipts-{name}")
                self.answers.append({"summary": "s", "findings": json.loads(json.dumps([before]))})
                self.review()
                self.dispute(1)
                self.requirements.write_text(f"other words, {name}\n")
                self.answers.append({"summary": "s", "findings": json.loads(json.dumps(after))})
                self.assertEqual(self.review(), code, "a new finding of the same name needs its own answer")
                receipt = self.receipt()
                [(index, reason)] = receipt["disputes"].items()
                self.assertEqual((receipt["findings"][int(index) - 1], reason), ({**before, "cwd": "."}, "the caller checks it"))
                self.assertEqual(len(receipt["findings"]), len(after) + 1)
                self.assertIn("- P1 a.py a blocker", self.calls[-1][0], "the reviewer is told")

    def test_a_dispute_of_one_blocker_leaves_the_other_open(self):
        self.commit("b.py", "first = 1\n")
        twin = {**finding("P1", title="a blocker", command="python3 -m unittest", observed="boom"), "confirmed": True}
        self.answers.append({"summary": "s", "findings": [{**twin, "line": 1}, {**twin, "line": 80}]})
        self.review()
        self.dispute(1)
        self.requirements.write_text("other words\n")
        self.assertEqual(self.review(), 1)
        self.assertEqual(list(self.receipt()["disputes"]), ["1"])

    def test_a_dispute_of_an_earlier_rounds_blocker_survives_a_repeated_second_round(self):
        self.blocker_of_round_one("open")
        self.dispute(1)
        self.requirements.write_text("other words\n")
        self.assertEqual(self.review(), 0)
        self.assertEqual([item["title"] for item in self.receipt()["findings"]], ["a blocker"])
        self.assertEqual(list(self.receipt()["disputes"].values()), ["the caller checks it"])

    def test_a_return_to_code_with_an_open_blocker_finds_it_again(self):
        self.blocker_of_round_one("open")
        self.commit("c.py", "second = 3\n")
        self.rechecks.append(["fixed"])
        self.assertEqual(self.review(), 0)
        for words in ("change things\n", "other words\n"):
            with self.subTest(words):
                self.requirements.write_text(words)
                self.commit("c.py", "second = 2\n")
                self.assertEqual(self.review(), 1)
                self.assertEqual([item["title"] for item in self.receipt()["findings"] if blocks(item)], ["a blocker"])
                self.commit("d.py", "unrelated = 1\n")
                self.assertEqual(self.review(), 1, "the next round starts from the code that is back")
                git("reset", "-q", "--keep", "HEAD~1", cwd=self.work)
                self.commit("c.py", "second = 3\n")
                self.rechecks.append(["fixed"])
                self.review()

    def test_a_merge_of_the_base_runs_the_proof_on_the_merged_tree(self):
        self.commit("b.py", "first = 1\n")
        for status, words, code, titles in (("open", "other", 1, ["a blocker"]), ("fixed", "other", 0, []), ("fixed", "", 0, [])):
            with self.subTest(status=status, words=words):
                self.store = review_evidence.ReceiptStore(self.work.parent / f"receipts-{status}{words}")
                self.reviewed_with_a_blocker()
                branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.work).strip()
                git("fetch", "-q", cwd=self.work)
                git("checkout", "-q", "--detach", "origin/main", cwd=self.work)
                self.commit(f"other_{status}{words}.py", "other = 1\n")
                git("push", "-q", "origin", "HEAD:main", cwd=self.work)
                git("checkout", "-q", branch, cwd=self.work)
                git("fetch", "-q", cwd=self.work)
                git("merge", "-q", "--no-edit", "origin/main", cwd=self.work)
                if words:
                    self.requirements.write_text(f"other words, {status}\n")
                self.rechecks.append([status])
                self.assertEqual(self.review(), code)
                self.assertEqual([item["title"] for item in self.receipt()["findings"]], titles)
                self.assertEqual(self.receipt()["round"], 2)
                calls = len(self.calls)
                self.assertEqual(self.review(), code)
                self.assertEqual((len(self.calls), self.receipt()["round"]), (calls, 2), "the merged HEAD is reviewed once")

    def test_a_failed_rerun_is_repeated_in_the_folder_of_its_review(self):
        for folder in ("src", "other"):
            (self.work / folder).mkdir()
        self.commit("other/a.py", "x = 1\n")
        self.review()
        self.commit("src/b.py", "first = 1\n")
        self.reviewed_with_a_blocker(rerun_failed=True)
        self.assertEqual(self.receipt()["findings"][0]["cwd"], "src")
        self.rechecks.append(["open"])
        self.assertEqual(self.review(), 1)
        self.assertEqual([title for title, _ in self.rechecked[-1]], ["a blocker"])
        self.assertTrue(self.receipt()["findings"][0]["confirmed"])

    def test_an_earlier_blocker_whose_repeated_rerun_is_clean_is_resolved_not_filed(self):
        self.commit("b.py", "first = 1\n")
        both = [{**finding("P1", title=title, command=f"python3 -m unittest {title}", observed="boom"), "confirmed": True}
                for title in ("fixed", "disputed")]
        self.answers.append({"summary": "s", "findings": both})
        self.review()
        self.commit("c.py", "second = 2\n")
        reviewer = review_evidence.ReviewerChoice.make.return_value
        reviewer.warnings = [review_common.tr("перепроверка не прошла ({name}), находки с доказательством P0–P1 блокируют", name="timeout")]
        self.rechecks.append(["unknown", "unknown"])
        self.assertEqual(self.review(), 1)
        reviewer.warnings = []
        self.dispute(2)
        task = {"priority": "P1", "file": "a.py", "line": 1, "title": "disputed", "url": "https://x/issues/1"}
        self.store.put_review({**self.receipt(), "filed": {"2": task}})
        self.rechecks.append(["fixed"])
        self.assertEqual(self.review(), 0)
        receipt = self.receipt()
        self.assertEqual(receipt["filed"], {"1": task}, "a task follows its finding")
        self.assertEqual([item["title"] for item in receipt["findings"]], ["disputed"])
        self.assertEqual((receipt["disputes"], [item["title"] for item in receipt["resolved"]]), ({"1": "the caller checks it"}, ["fixed"]))
        self.assertIn(self.fixed_line(1, "fixed", "python3 -m unittest fixed"), self.output, "by the number it was shown under")

    @staticmethod
    def fixed_line(number: int, title: str, command: str) -> str:
        return review_evidence.tr("исправлена #{number} прошлого ревью (найдена в круге {since}), ревьюер ее не видел: {priority} {file} — {title}\n"
                                  "   больше не показывает дефект: {command}",
                                  number=number, since=1, priority="P1", file="a.py", title=title, command=command)

    def blocker_of_round_one(self, status: str) -> None:
        self.commit("b.py", "first = 1\n")
        self.answers.append({"summary": "s", "findings": [
            finding("P1", title="a blocker", confirmed=True, command="python3 -m unittest test_b", observed="boom"),
            finding("P2", title="a nicety")]})
        self.review()
        self.commit("c.py", "second = 2\n")
        self.rechecks.append([status])
        self.review()

    def test_a_fixed_blocker_is_not_shown_to_the_next_reviewer(self):
        self.blocker_of_round_one("fixed")
        self.assertNotIn("a blocker", self.calls[1][0])
        self.assertIn("- P2 a.py a nicety", self.calls[1][0], "what is open is named, once, by its title")
        self.assertEqual(self.receipt()["findings"], [])
        self.assertEqual([(entry["title"], entry["since"]) for entry in self.receipt()["resolved"]], [("a blocker", 1)])
        self.assertIn(self.fixed_line(1, "a blocker", "python3 -m unittest test_b"), self.output)

    def test_a_blocker_still_shown_by_its_proof_stays_confirmed_with_its_round(self):
        self.blocker_of_round_one("open")
        [carried] = self.receipt()["findings"]
        self.assertEqual((carried["title"], carried["since"], carried["confirmed"]), ("a blocker", 1, True))
        self.assertIn(review_evidence.tr("воспроизводится с круга {round}", round=1), self.output)
        self.assertIn("- P1 a.py a blocker", self.calls[1][0])

    def test_a_blocker_whose_proof_does_not_run_stays_blocking_and_says_how_to_clear_it(self):
        self.blocker_of_round_one("unknown")
        [carried] = self.receipt()["findings"]
        self.assertTrue(carried["proof_unchecked"] and blocks(carried))
        self.assertEqual(carried["title"], "a blocker", "the title stays: the backlog names it the same")
        self.assertIn("dispute", self.output)

    def test_a_proof_of_another_folder_is_not_run_and_stays_unchecked(self):
        (self.work / "pkg").mkdir()
        (self.work / "other").mkdir()
        self.commit("pkg/b.py", "first = 1\n")
        self.answers.append({"summary": "s", "findings": [
            finding("P1", title="a blocker", confirmed=True, command="python3 -m unittest discover", observed="boom")]})
        self.review()
        self.commit("other/c.py", "second = 2\n")
        self.review()
        self.assertEqual(self.rechecked, [], "run from other/ it would test other code")
        [carried] = self.receipt()["findings"]
        self.assertTrue(carried["proof_unchecked"] and blocks(carried))

    def test_a_proof_that_needs_the_reviewers_own_files_is_not_called_fixed_later(self):
        # The reviewer wrote its regression test into the copy, which goes away; rerun without it, a suite-wide
        # command would pass and call the blocker fixed.
        original = review_evidence.ReviewerChoice.make.return_value.review_and_prove.side_effect

        def review_and_prove(description, patch, cwd, scratch=None, carried=(), deadline=None):
            if not self.calls:
                (Path(cwd) / "test_repro.py").write_text("raise SystemExit('boom')\n")
            return original(description, patch, cwd, scratch, carried, deadline)

        review_evidence.ReviewerChoice.make.return_value.review_and_prove.side_effect = review_and_prove
        self.commit("b.py", "first = 1\n")
        self.answers.append({"summary": "s", "findings": [
            finding("P1", title="a blocker", confirmed=True, command="python3 -m unittest discover", observed="boom")]})
        self.review()
        self.assertEqual(self.receipt()["findings"][0]["proof_files"], ["test_repro.py"])
        self.commit("c.py", "second = 2\n")
        self.rechecks.append(["fixed"])
        self.review()
        self.assertEqual(self.rechecked, [], "its proof cannot run as written")
        [carried] = self.receipt()["findings"]
        self.assertTrue(carried["proof_unchecked"] and blocks(carried))
        self.assertEqual(self.receipt()["resolved"], [])

    def test_a_proof_of_another_folder_stays_unchecked_in_a_system_without_throwaway_copies(self):
        self.other_vcs(counts_rounds=True)
        self.test_a_proof_of_another_folder_is_not_run_and_stays_unchecked()

    def test_the_reviewer_reads_the_commit_not_what_the_proofs_changed(self):
        seen = []
        original = review_evidence.ReviewerChoice.make.return_value.review_and_prove.side_effect

        def review_and_prove(description, patch, cwd, scratch=None, carried=(), deadline=None):
            seen.append(((Path(cwd) / "b.py").read_text(), (Path(cwd) / "left.txt").exists(), (Path(cwd) / ".venv").is_dir()))
            return original(description, patch, cwd, scratch, carried, deadline)

        def recheck(items, cwd, deadline=None):
            (Path(cwd) / "b.py").write_text("changed by a proof\n")
            (Path(cwd) / "left.txt").write_text("a proof's output\n")
            (Path(cwd) / ".venv").mkdir()
            (Path(cwd) / ".venv" / "dep.py").write_text("installed\n")
            return ["open"] * len(items)
        reviewer = review_evidence.ReviewerChoice.make.return_value
        reviewer.review_and_prove.side_effect = review_and_prove
        reviewer.recheck.side_effect = recheck
        self.commit("b.py", "first = 1\n")
        self.answers.append({"summary": "s", "findings": [
            finding("P1", title="a blocker", confirmed=True, command="python3 -m unittest", observed="boom")]})
        self.review()
        self.commit("c.py", "second = 2\n")
        self.answers.append({"summary": "s", "findings": [
            finding("P1", title="another", confirmed=True, command="python3 -m unittest", observed="boom")]})
        self.review()
        [another] = [item for item in self.receipt()["findings"] if item["title"] == "another"]
        self.assertNotIn("proof_files", another, "the installed dependencies are not the reviewer's files")
        self.assertEqual(seen[-1], ("first = 1\n", False, True), "the dependencies a proof installed stay for the next one")

    def test_what_is_known_open_is_not_forgotten_by_a_third_round(self):
        self.blocker_of_round_one("fixed")
        self.commit("d.py", "third = 3\n")
        self.review()
        self.assertIn("- P2 a.py a nicety", self.calls[2][0])
        self.assertNotIn("a blocker", self.calls[2][0])

    def test_the_reviewer_reads_the_documents_of_a_change_with_code(self):
        self.commit("b.py", "first = 1\n")
        self.commit("RULES.md", "REV-9. A new rule.\n")
        self.assertEqual(self.review(), 0)
        self.assertIn("REV-9. A new rule.", self.calls[-1][1])
        self.assertEqual(self.receipt()["files"], ["b.py"], "the code decides the digest")

    def test_a_document_edit_after_the_review_keeps_the_receipt(self):
        self.commit("b.py", "first = 1\n")
        self.commit("RULES.md", "REV-9. A new rule.\n")
        self.review()
        self.commit("RULES.md", "REV-9. A new rule, reworded.\n")
        self.assertEqual(self.review(), 0)
        self.assertEqual(len(self.calls), 1, "a document edit after the review was reviewed again")

    def blocker_in_the_rules(self, name: str = "docs/RULES.md") -> None:
        """Round 1 of a change of src/b.py and a document ends with a P1 about the document."""
        for folder in ("src", "docs"):
            (self.work / folder).mkdir(exist_ok=True)
        self.commit("src/b.py", "first = 1\n")
        self.commit(name, "REV-9. A rule with a mistake.\n")
        self.answers.append({"summary": "s", "findings": [
            {**finding("P1", title="a blocker", command="python3 -m unittest test_b", observed="boom", confirmed=True), "file": name}]})
        self.assertEqual(self.review(), 1)

    def test_a_blocker_fixed_in_its_document_gets_the_next_round(self):
        self.blocker_in_the_rules()
        self.assertEqual((self.review(), len(self.calls)), (1, 1), "nothing changed: no new round")
        self.commit("docs/RULES.md", "REV-9. A rule put right.\n")
        self.rechecks.append(["fixed"])
        self.assertEqual(self.review(), 0)
        self.assertEqual([title for title, _ in self.rechecked[-1]], ["a blocker"], "its proof runs again in its own folder")
        description, patch = self.calls[-1]
        self.assertIn("A rule put right.", patch)
        self.assertNotIn("b.py", patch, "the round reads the fix")
        self.assertIn("только изменения после круга 1", description)
        self.assertEqual((self.receipt()["findings"], self.receipt()["round"]), ([], 2))
        self.assertEqual((self.review(), len(self.calls)), (0, 2), "the same HEAD is reviewed once")
        self.commit("docs/RULES.md", "REV-9. A rule with a mistake.\n")
        self.review()
        self.assertEqual(len(self.calls), 3, "the fix is gone again: the clean receipt does not cover it")

    def test_a_blocker_its_document_still_has_stays_open(self):
        self.blocker_in_the_rules()
        self.commit("docs/RULES.md", "REV-9. Another mistake.\n")
        self.rechecks.append(["open"])
        self.assertEqual(self.review(), 1)
        self.assertEqual([item["title"] for item in self.receipt()["findings"]], ["a blocker"])

    def test_an_edit_of_another_document_spends_no_round_on_an_open_blocker(self):
        self.commit("b.py", "first = 1\n")
        self.reviewed_with_a_blocker()
        self.commit("README.md", "a word\n")
        self.assertEqual((self.review(), len(self.calls), self.receipt()["round"]), (1, 1, 1))

    def test_a_fix_of_a_document_does_not_hide_that_the_code_grew(self):
        self.blocker_in_the_rules()
        self.commit("src/c.py", "second = 2\nthird = 3\n")
        self.assertEqual(self.review(), 1)
        self.commit("docs/RULES.md", "REV-9. Another mistake.\n")
        self.assertEqual(self.review(), 1)
        self.assertEqual((self.receipt()["round"], self.receipt()["convergence"]),
                         (3, {"before": 1, "added": 2, "removed": 0, "now": 1}))

    def test_a_round_after_a_merge_of_the_base_is_told_it_reads_the_whole_diff(self):
        self.commit("b.py", "first = 1\n")
        self.review()
        branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.work).strip()
        git("fetch", "-q", cwd=self.work)
        git("checkout", "-q", "--detach", "origin/main", cwd=self.work)
        self.commit("other.py", "other = 1\n")
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("checkout", "-q", branch, cwd=self.work)
        git("fetch", "-q", cwd=self.work)
        git("merge", "-q", "--no-edit", "origin/main", cwd=self.work)
        self.commit("c.py", "second = 2\n")
        self.review()
        description, patch = self.calls[1]
        self.assertIn("b.py", patch)
        self.assertNotIn("только изменения после круга", description)
        self.assertIn("весь дифф PR", description)

    def test_a_change_of_documents_alone_is_reviewed(self):
        self.commit("RULES.md", "REV-9. A new rule.\n")
        self.assertEqual(self.review(), 0)
        self.assertIn("REV-9. A new rule.", self.calls[-1][1])
        self.commit("RULES.md", "REV-9. A new rule, reworded.\n")
        self.review()
        self.assertEqual(len(self.calls), 2, "without code the documents decide the digest")

    def test_documents_after_a_clean_second_round_need_no_third(self):
        self.commit("b.py", "first = 1\n")
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()
        self.commit("NOTES.md", "what changed\n")
        self.assertEqual(self.review(), 0)
        self.assertEqual(len(self.calls), 2, "a change of documents alone was reviewed again")

    def test_a_review_from_the_command_line_waits_for_the_status_as_long_as_before_it(self):
        budgets = []
        real = review_evidence.ReviewSandbox

        class Sandbox(real):
            def __enter__(self):
                budgets.append(self.status)
                return super().__enter__()

        self.commit("b.py", "first = 1\n")
        with mock.patch.object(review_evidence, "ReviewSandbox", Sandbox):
            self.review()
        # A full status of a large arc working copy takes minutes; outside a hook nothing limits the review to 90 s.
        before = inspect.signature(real._snapshot).parameters["timeout"].default
        self.assertEqual(budgets, [before])

    def two_clean_rounds(self) -> None:
        self.commit("b.py", "first = 1\n")
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()

    def test_tests_alone_after_the_last_round_reuse_its_receipt(self):
        self.two_clean_rounds()
        self.commit("test_c.py", "import unittest\n")
        self.assertEqual(self.review(), 0)
        self.assertEqual(len(self.calls), 2)
        repository = review_evidence.Repository(self.work)
        receipt = review_evidence.Evidence(repository, self.store).review_for(repository.head())
        self.assertTrue(any("только тесты" in warning for warning in receipt["warnings"]))
        # The publish hook finds a review by the diff it publishes: HEAD's whole diff, tests included.
        whole = repository.patch(repository.default_base()).digest()
        self.assertEqual(self.store.review_by_digest(whole)["head"], repository.head())

    def test_tests_alone_after_the_first_round_leave_its_blocker_and_the_second_round(self):
        self.commit("b.py", "first = 1\n")
        self.reviewed_with_a_blocker()
        for content in ("import unittest\n", "import unittest  # more\n"):
            self.commit("test_c.py", content)
            self.assertEqual((self.review(), len(self.calls)), (1, 1), "no round is spent")
            self.assertIn("a blocker", self.output)
            self.assertEqual((self.receipt()["round"], len(self.receipt()["warnings"])), (1, 1))
        self.commit("README.md", "a word\n")
        self.assertEqual((self.review(), len(self.calls)), (1, 1))
        self.commit("b.py", "first = 2\n")
        self.rechecks.append(["fixed"])
        self.assertEqual(self.review(), 0)
        self.assertEqual(self.receipt()["round"], 2)
        self.assertIn("b.py", self.calls[-1][1])
        self.assertIn("test_c.py", self.calls[-1][1], "the round reads the tests no round has read")

    def test_a_dispute_made_after_a_commit_of_tests_holds_in_the_next_round(self):
        self.commit("b.py", "first = 1\n")
        self.reviewed_with_a_blocker()
        self.commit("test_c.py", "import unittest\n")
        self.assertEqual(self.review(), 1)
        self.dispute(1)
        repository = review_evidence.Repository(self.work)
        verdict = review_evidence.Evidence(repository, self.store).verdict(("review",))
        self.assertEqual(len(verdict.problems), 1, "nobody has read the tests yet")
        self.assertEqual((self.review(), len(self.calls)), (0, 2), "nothing holds the round now: it reads them")
        self.assertIn("test_c.py", self.calls[-1][1])
        self.assertNotIn("b.py", self.calls[-1][1])
        self.assertTrue(review_evidence.Evidence(repository, self.store).verdict(("review",)).passed)
        self.assertEqual((self.review(), len(self.calls)), (0, 2))
        self.commit("c.py", "second = 2\n")
        self.assertEqual(self.review(), 0)
        self.assertEqual(self.rechecked, [], "the disputed one is not open")

    def test_a_rewritten_history_does_not_hide_the_tests_no_round_has_read(self):
        self.commit("b.py", "first = 1\n")
        self.reviewed_with_a_blocker()
        self.commit("test_c.py", "import unittest\n")
        self.assertEqual(self.review(), 1)
        git("reset", "--soft", "origin/main", cwd=self.work)
        git("commit", "-qm", "the same in one commit", cwd=self.work)
        self.assertEqual((self.review(), len(self.calls)), (1, 1), "the same diff")
        self.commit("test_d.py", "import unittest\n")
        self.assertEqual((self.review(), len(self.calls)), (1, 1), "tests alone again")
        self.commit("b.py", "first = 2\n")
        self.rechecks.append(["fixed"])
        self.assertEqual((self.review(), self.receipt()["round"]), (0, 2))
        for name in ("b.py", "test_c.py", "test_d.py"):
            self.assertIn(f"+++ b/{name}", self.calls[-1][1])

    def test_a_document_fixed_after_a_commit_of_tests_gets_the_next_round(self):
        self.blocker_in_the_rules()
        self.commit("test_c.py", "import unittest\n")
        self.assertEqual((self.review(), len(self.calls)), (1, 1))
        self.commit("docs/RULES.md", "REV-9. A rule put right.\n")
        self.rechecks.append(["fixed"])
        self.assertEqual((self.review(), len(self.calls)), (0, 2))

    def branch_with(self, name: str, document: str, code: str = "first = 1\n") -> None:
        git("checkout", "-q", "-b", name, "origin/main", cwd=self.work)
        (self.work / "README.md").write_text(document)
        self.commit("b.py", code)

    def verdict(self) -> bool:
        return review_evidence.Evidence(review_evidence.Repository(self.work), self.store).verdict(("review",)).passed

    def test_two_branches_of_one_code_and_other_documents_keep_their_own_findings(self):
        self.branch_with("one", "good words\n")
        self.assertEqual(self.review(), 0)
        self.branch_with("two", "worse words\n")
        self.answers.append({"summary": "s", "findings": [{**finding("P1", title="wrong words", confirmed=True), "file": "README.md"}]})
        self.assertEqual(self.review(), 1)
        git("checkout", "-q", "one", cwd=self.work)
        self.assertEqual((self.verdict(), self.review(), len(self.calls)), (True, 0, 2), "the finding of the other branch is not its own")
        git("checkout", "-q", "two", cwd=self.work)
        self.assertFalse(self.verdict())
        self.dispute(1)
        self.commit("README.md", "words of two, later\n")
        self.assertEqual((self.review(), len(self.calls)), (0, 2), "its documents may change after its review")

    def test_a_blocker_in_the_code_follows_the_code_to_another_branch(self):
        self.branch_with("one", "good words\n")
        self.reviewed_with_a_blocker()
        self.branch_with("two", "other words\n")
        self.assertEqual((self.review(), len(self.calls)), (1, 2))
        self.assertEqual([item["title"] for item in self.receipt()["findings"]], ["a blocker"])
        self.dispute(1)
        self.assertTrue(self.verdict())
        git("checkout", "-q", "one", cwd=self.work)
        self.assertFalse(self.verdict(), "a dispute on one branch decides nothing on the other")

    def test_a_commit_of_tests_after_the_last_round_does_not_drop_a_blocker_on_record_for_the_same_diff(self):
        for documents in ("the same words\n", "other words\n"):
            with self.subTest(documents):
                self.store = review_evidence.ReceiptStore(self.work.parent / f"receipts-{documents[:5].strip()}")
                git("checkout", "-q", "--detach", "origin/main", cwd=self.work)
                git("branch", "-D", "-q", "one", "two", cwd=self.work) if documents[0] == "o" else None
                self.branch_with("one", "the same words\n")
                self.commit("c.py", "second = 2\n")
                self.commit("test_c.py", "import unittest\n")
                self.reviewed_with_a_blocker()
                self.branch_with("two", documents)
                self.assertEqual(self.review(), 0)
                self.commit("c.py", "second = 2\n")
                self.assertEqual(self.review(), 0)
                self.commit("test_c.py", "import unittest\n")
                self.requirements.write_text(f"other requirements {documents}")
                self.assertEqual(self.review(), 1)
                git("checkout", "-q", "one", cwd=self.work)
                self.assertFalse(self.verdict())

    def test_a_disputed_blocker_of_the_same_diff_leaves_a_branch_past_its_last_round_a_way_out(self):
        self.branch_with("one", "words\n")
        self.commit("c.py", "second = 2\n")
        self.commit("test_c.py", "import unittest\n")
        self.reviewed_with_a_blocker()
        self.branch_with("two", "words\n")
        self.assertEqual(self.review(), 0)
        self.commit("c.py", "second = 2\n")
        self.assertEqual(self.review(), 0)
        self.commit("test_c.py", "import unittest\n")
        self.requirements.write_text("other requirements\n")
        self.assertEqual(self.review(), 1)
        self.dispute(1)
        self.assertEqual(self.review(), 0)
        self.assertTrue(self.verdict(), "the diff was reviewed whole on the other branch: its tests too")

    def test_a_blocker_in_a_document_is_found_from_a_detached_head_and_from_a_renamed_branch(self):
        self.branch_with("one", "good words\n")
        self.assertEqual(self.review(), 0)
        self.branch_with("two", "worse words\n")
        self.answers.append({"summary": "s", "findings": [{**finding("P1", title="wrong words", confirmed=True), "file": "README.md"}]})
        self.assertEqual(self.review(), 1)
        for move in (("checkout", "-q", "--detach"), ("checkout", "-q", "-b", "renamed"), ("commit", "-q", "--amend", "-m", "other words")):
            with self.subTest(move[:3]):
                git(*move, cwd=self.work)
                self.assertEqual((self.review(), len(self.calls)), (1, 2))
        self.commit("NOTES.md", "of another document\n")
        self.assertEqual((self.review(), len(self.calls)), (1, 2), "the review found under another name is now this branch's")
        git("checkout", "-q", "-b", "three", "two", cwd=self.work)
        git("commit", "-q", "--amend", "-m", "the same diff in another commit", cwd=self.work)
        self.assertEqual((self.review(), len(self.calls)), (1, 2))

    def test_a_clean_review_of_a_fixed_document_says_nothing_about_the_document_before_the_fix(self):
        wrong = {"summary": "s", "findings": [{**finding("P1", title="wrong words", confirmed=True), "file": "README.md"}]}
        self.branch_with("one", "good words\n")
        self.assertEqual(self.review(), 0)
        self.branch_with("two", "worse words\n")
        self.answers.append(wrong)
        self.assertEqual(self.review(), 1)
        self.commit("README.md", "words put right\n")
        self.rechecks.append(["fixed"])
        self.assertEqual((self.review(), len(self.calls)), (0, 3))
        receipts = self.store.root
        for number, amend in enumerate((False, True), 4):  # the very commit of the wrong document, then the same diff in another
            with self.subTest(amend=amend):
                git("checkout", "-q", "-b", f"later-{number}", "two~1", cwd=self.work)
                if amend:
                    git("commit", "-q", "--amend", "-m", "the same diff in another commit", cwd=self.work)
                self.store = review_evidence.ReceiptStore(shutil.copytree(receipts, self.work.parent / f"receipts-{number}"))
                self.assertEqual(self.verdict(), False, "publish asks this first")
                self.answers[:] = [wrong]
                self.assertEqual((self.review(), len(self.calls)), (1, number), "nobody has read this document since")

    def test_a_commit_of_tests_that_meets_another_branchs_review_keeps_its_own_blocker(self):
        self.branch_with("one", "good words\n")
        self.commit("test_c.py", "import unittest\n")
        self.reviewed_with_a_blocker("found on one")
        self.branch_with("two", "other words\n")
        self.reviewed_with_a_blocker("found on two")
        self.commit("test_c.py", "import unittest\n")
        self.assertEqual(self.review(), 1)
        self.assertEqual(sorted(item["title"] for item in self.receipt()["findings"]), ["found on one", "found on two"])
        self.assertEqual(self.receipt()["round"], 1)

    def test_an_amended_commit_with_another_document_keeps_the_branchs_own_blocker(self):
        self.branch_with("one", "good words\n")
        self.assertEqual(self.review(), 0)
        self.branch_with("two", "worse words\n")
        self.answers.append({"summary": "s", "findings": [{**finding("P1", title="wrong words", confirmed=True), "file": "README.md"}]})
        self.assertEqual(self.review(), 1)
        for name in ("two", None):
            with self.subTest(branch=name):
                if name is None:  # a detached HEAD: nobody can tell whose the review on record is
                    self.store = review_evidence.ReceiptStore(self.work.parent / "receipts-detached")
                    git("checkout", "-q", "--detach", cwd=self.work)
                    self.reviewed_with_a_blocker("wrong words")
                (self.work / "README.md").write_text(f"worse words, amended on {name}\n")
                git("commit", "-qa", "--amend", "--no-edit", cwd=self.work)
                calls = len(self.calls)
                self.assertEqual((self.review(), len(self.calls)), (1, calls))
                self.assertEqual([item["title"] for item in self.receipt()["findings"]], ["wrong words"])

    def test_other_requirements_after_a_commit_of_tests_do_not_spend_the_round(self):
        self.commit("b.py", "first = 1\n")
        self.reviewed_with_a_blocker()
        self.commit("test_c.py", "import unittest\n")
        self.review()
        self.requirements.write_text("other words\n")
        self.assertEqual(self.review(), 1)
        self.assertEqual(self.receipt()["round"], 1)

    def test_a_blocker_about_the_changed_test_or_document_gets_its_round(self):
        for name in ("test_b.py", "RULES.md"):
            with self.subTest(name):
                self.commit("b.py", f"first = '{name}'\n")
                self.store = review_evidence.ReceiptStore(self.work.parent / f"receipts-{name}")
                self.calls.clear()
                self.answers.append({"summary": "s", "findings": [{**finding("P1", title="wrong", confirmed=True), "file": name}]})
                self.review()
                (self.work / "test_b.py").write_text(f"import unittest  # {name}\n")
                self.commit(name, f"import unittest  # {name}, put right\n")
                self.rechecks.append(["fixed"])
                self.assertEqual((self.review(), len(self.calls)), (0, 2))

    def test_the_fix_of_one_finding_does_not_hide_another_of_its_title(self):
        self.commit("b.py", "first = 1\n")
        self.answers.append({"summary": "s", "findings": [
            {**finding("P1", title="not closed", confirmed=True), "line": 4}, {**finding("P2", title="not closed"), "line": 40}]})
        self.review()
        self.commit("c.py", "second = 2\n")
        self.rechecks.append(["fixed"])
        self.review()
        self.assertIn("- P2 a.py not closed", self.calls[1][0])
        self.assertNotIn("- P1 a.py not closed", self.calls[1][0])

    def test_the_same_code_with_other_documents_on_another_branch_is_reviewed(self):
        def branch(name: str, document: str) -> None:
            git("checkout", "-q", "-b", name, "origin/main", cwd=self.work)
            (self.work / "README.md").write_text(document)
            self.commit("b.py", "first = 1\n")

        branch("one", "good words\n")
        self.assertEqual(self.review(), 0)
        branch("two", "good words\n")
        self.assertEqual((self.review(), len(self.calls)), (0, 1), "the same documents: the review stands")
        self.commit("README.md", "words of two\n")
        self.assertEqual((self.review(), len(self.calls)), (0, 1), "and stands while they change on the branch")
        branch("three", "worse words\n")
        self.answers.append({"summary": "s", "findings": [{**finding("P1", title="wrong words", confirmed=True), "file": "README.md"}]})
        self.assertEqual((self.review(), len(self.calls)), (1, 2), "nobody has read these documents")
        self.assertIn("worse words", self.calls[-1][1])
        self.assertEqual((self.receipt()["round"], self.review(), len(self.calls)), (1, 1, 2))

    def test_a_head_that_moves_while_the_diff_is_read_is_refused(self):
        self.commit("b.py", "first = 1\n")
        real = review_evidence.Repository.patch

        def patch(repository, base):
            found = real(repository, base)
            self.commit("c.py", "someone = 1\n")
            return found

        with mock.patch.object(review_evidence.Repository, "patch", patch), \
                self.assertRaisesRegex(review_evidence.EvidenceError, "HEAD"):
            self.review()
        self.assertEqual(self.calls, [])

    def test_a_copy_used_in_place_that_moved_during_the_review_voids_it(self):
        self.commit("b.py", "first = 1\n")
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        reviewer = review_evidence.ReviewerChoice.make.return_value

        def moved(*arguments, **options):
            self.commit("c.py", "someone = 1\n")
            return {"summary": "s", "findings": []}

        def in_place(sandbox):
            sandbox.before = sandbox._snapshot()
            return sandbox.workdir

        with mock.patch.object(ReviewSandbox, "__enter__", in_place), \
                mock.patch.object(reviewer, "review_and_prove", side_effect=moved), \
                self.assertRaisesRegex(review_evidence.EvidenceError, "HEAD"):
            self.review()
        self.assertIsNone(self.store.review_pointer(head))

    def test_when_git_cannot_name_the_reviewers_files_its_proofs_are_not_run_again(self):
        self.commit("b.py", "first = 1\n")
        with mock.patch.object(ReviewSandbox, "changed", side_effect=RuntimeError("git status: broken")):
            self.reviewed_with_a_blocker()
        self.commit("c.py", "second = 2\n")
        self.assertEqual(self.review(), 1, "its proof may have failed for a file that is gone: it is not fixed")
        self.assertEqual(self.rechecked, [])
        self.assertTrue(self.receipt()["findings"][0]["proof_unchecked"])

    def test_a_review_whose_copy_git_cannot_put_back_is_not_recorded(self):
        self.commit("b.py", "first = 1\n")
        self.reviewed_with_a_blocker()
        self.commit("c.py", "second = 2\n")
        with mock.patch.object(ReviewSandbox, "reset", side_effect=RuntimeError("git clean: broken")), \
                self.assertRaisesRegex(review_evidence.EvidenceError, "git clean: broken"):
            self.review()
        self.assertEqual(len(self.calls), 1)

    def test_a_long_description_does_not_hide_the_earlier_findings(self):
        # A round can leave dozens of findings: the next round must see every one to mark it fixed.
        self.requirements.write_text("context " * 3000)
        self.commit("b.py", "first = 1\n")
        self.answers.append({"completed": True, "summary": "s",
                             "findings": [finding(priority="P2", title=f"finding {index}") for index in range(1, 31)]})
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()
        self.assertIn("- P2 a.py finding 30", review_common.ReviewPrompt("c").render(self.calls[-1][0], "diff", runs=False))
        # A long reason for a large diff takes the description's room, not the findings'.
        self.commit("d.py", "third = 3\n")
        self.answers.append({"completed": True, "summary": "s", "findings": [finding(priority="P1", title="open", confirmed=True)]})
        self.review()
        self.commit("e.py", "".join(f"value_{index} = {index}\n" for index in range(900)))
        self.review(large_diff="why " * 5000)
        self.assertIn("- P1 a.py open", review_common.ReviewPrompt("c").render(self.calls[-1][0], "diff", runs=False))

    def test_a_module_moved_to_a_test_file_is_not_a_change_of_tests_alone(self):
        self.two_clean_rounds()
        git("mv", "c.py", "test_c.py", cwd=self.work)
        git("commit", "-qm", "move", cwd=self.work)
        self.review()
        self.assertEqual(len(self.calls), 3, "the moved module got a round of its own")

    def test_tests_alone_that_take_a_pr_over_the_limit_need_the_reason_too(self):
        self.two_clean_rounds()
        lines = "".join(f"    def test_{index}(self):\n        pass\n" for index in range(review_evidence.SPLIT_LINES // 2))
        self.commit("test_big.py", "import unittest\n\n\nclass Big(unittest.TestCase):\n" + lines)
        with self.assertRaisesRegex(review_evidence.EvidenceError, "--large-diff"):
            self.review()
        self.assertEqual(self.review(large_diff="a generated test table"), 0)
        self.assertEqual(len(self.calls), 2, "the receipt of the last round is reused")
        self.assertEqual(self.receipt()["large_diff"], "a generated test table")

    def test_a_large_change_reviewed_with_a_reason_shows_it(self):
        self.commit("big.py", "".join(f"value_{index} = {index}\n" for index in range(900)))
        self.review(large_diff="a vendored file")
        self.assertIn("a vendored file", self.output)


class SandboxSupportTest(HermeticTest):
    def test_without_a_sandbox_the_review_reads_only_and_says_why(self):
        calls = []

        def ask(self, prompt, schema):
            calls.append((self.tools, self.settings))
            return {"completed": True, "summary": "s", "findings": [finding(command="x", observed="y")]}, None

        with mock.patch.object(review_common.SandboxSupport, "claude", return_value="no bubblewrap"), \
                mock.patch.object(review_common.HeadlessClaude, "ask", ask):
            reviewer = review_common.ClaudeReviewer(Path("/tmp"))
            answer = reviewer.review_and_prove("req", "diff", Path("/tmp"))
        self.assertEqual(calls, [("Read,Grep,Glob", None)])
        self.assertFalse(answer["findings"][0]["confirmed"])
        self.assertTrue(any("no bubblewrap" in warning for warning in reviewer.warnings))

    def test_with_a_sandbox_the_reviewer_and_the_rerun_get_bash_inside_it(self):
        calls = []

        def ask(self, prompt, schema):
            calls.append((self.model, self.tools, self.settings))
            if "Выполни по очереди" in prompt:
                return {"results": [{"index": 1, "exit_code": 1, "output": "boom"}]}, None
            return {"completed": True, "summary": "s", "findings": [finding(command="python3 r.py", observed="boom")]}, None

        with mock.patch.object(review_common.SandboxSupport, "claude", return_value=None), \
                mock.patch.object(review_common.HeadlessClaude, "ask", ask):
            answer = review_common.ClaudeReviewer(Path("/tmp")).review_and_prove("req", "diff", Path("/tmp"))
        self.assertEqual([call[1] for call in calls], ["Read,Grep,Glob,Bash", "Bash"])
        self.assertTrue(all(call[2]["sandbox"]["allowUnsandboxedCommands"] is False for call in calls))
        self.assertEqual(calls[1][0], review_common.PROOF_MODEL)
        self.assertTrue(answer["findings"][0]["confirmed"])


class CarriedBlockerTest(HermeticTest):
    """An open P0-P1 of the earlier round joins the next round's findings, still blocking, as its rerun found it."""

    def answer_with(self, answer: dict, status: str = "open") -> dict:
        def ask(self, prompt, schema):
            if "Выполни по очереди" in prompt:
                return {"results": []}, None
            return answer, None

        carried = [{**finding("P1", command="python3 r.py", observed="boom", title="still there?", confirmed=True),
                    "_number": 3, "_status": status, "since": 1}]
        with mock.patch.object(review_common.SandboxSupport, "claude", return_value=None), \
                mock.patch.object(review_common.HeadlessClaude, "ask", ask):
            return review_common.ClaudeReviewer(Path("/tmp")).review_and_prove("req", "diff", Path("/tmp"), carried=carried)

    def test_a_blocker_its_rerun_still_shows_keeps_blocking_as_confirmed(self):
        [item] = self.answer_with({"completed": True, "summary": "s", "findings": []})["findings"]
        self.assertEqual((item["title"], item["confirmed"], item["since"]), ("still there?", True, 1))
        self.assertTrue(blocks(item))
        self.assertFalse(any(key.startswith("_") for key in item))

    def test_a_blocker_whose_rerun_did_not_run_keeps_blocking_unchecked(self):
        [item] = self.answer_with({"completed": True, "summary": "s", "findings": []}, status="unknown")["findings"]
        self.assertTrue(item["proof_unchecked"] and blocks(item))

    def test_a_carried_blocker_outranks_the_reviewers_unproven_report_of_it(self):
        for status in ("open", "unknown"):
            with self.subTest(status=status):
                answer = self.answer_with({"completed": True, "summary": "s", "findings": [finding("P1", title="still there?")]}, status)
                self.assertEqual(len(answer["findings"]), 1)
                self.assertTrue(blocks(answer["findings"][0]))

    def test_the_answer_has_no_fixed_field(self):
        schema = json.loads(review_common.SCHEMA.read_text(encoding="utf-8"))
        self.assertNotIn("fixed", schema["properties"])
        self.assertNotIn("fixed", schema["required"])


class ProofRecheckTest(HermeticTest):
    """The proof of an earlier finding, run again as written on the new code."""

    def statuses(self, results, items=None, error=None):
        sent = []

        def rerun(prompt, schema):
            sent.append(prompt)
            if error:
                raise error
            return {"results": results}
        items = items or [finding("P1", command=f"python3 -m unittest t{index}", observed="boom") for index in range(len(results) or 1)]
        check = review_common.ProofCheck(rerun)
        return check.recheck(items), check, sent

    def test_the_outcomes(self):
        statuses, _, _ = self.statuses([
            {"index": 1, "exit_code": 1, "output": "Traceback ... boom"},
            {"index": 2, "exit_code": 0, "output": "all good"},
            {"index": 3, "exit_code": 1, "output": "AssertionError: 2 != 3"},
            {"index": 4, "exit_code": 127, "output": "sh: x: command not found"},
            {"index": 5, "exit_code": 2, "output": "python3: can't open file 'r.py': [Errno 2] No such file or directory"},
            {"index": 6, "exit_code": 124, "output": "timed out"},
            {"index": 7, "exit_code": 0, "output": "x" * review_common.ProofCheck.CUT},
            {"index": 8, "exit_code": 5, "output": "Ran 0 tests\n\nNO TESTS RAN"},
            {"index": 9, "exit_code": 130, "output": "^C"},
            {"index": 10, "exit_code": 1, "output": "/usr/bin/python3: No module named probe"},
        ])
        self.assertEqual(statuses, ["open", "fixed", "unknown", "unknown", "unknown", "unknown", "unknown", "unknown", "unknown", "unknown"],
                         "fixed only on a clean run: exit 0 without the quote")

    def test_a_proof_naming_an_absolute_path_is_not_run(self):
        items = [finding("P1", command="python3 /tmp/review-worktree-x/repro.py", observed="boom"),
                 finding("P1", command="python3 -m unittest test_a", observed="boom")]
        statuses, _, sent = self.statuses([{"index": 1, "exit_code": 0, "output": "fine"}], items=items)
        self.assertEqual(statuses, ["unknown", "fixed"])
        self.assertNotIn("/tmp/review-worktree-x", sent[0])

    def test_a_failed_rerun_or_a_proof_that_proves_nothing_is_unknown(self):
        statuses, check, _ = self.statuses([], items=[finding("P1", command="python3 r.py", observed="boom")], error=RuntimeError("down"))
        self.assertEqual(statuses, ["unknown"])
        self.assertTrue(check.problem)
        statuses, _, _ = self.statuses([{"index": 1, "exit_code": 0, "output": "x"}],
                                       items=[finding("P1", command="echo boom", observed="boom"), finding("P1")])
        self.assertEqual(statuses, ["unknown", "unknown"])

    def test_fixed_is_no_command(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            review_evidence.main(["--help"])
        self.assertNotIn("fixed", re.search(r"\{([a-z,-]+)\}", out.getvalue()).group(1).split(","))


class ReviewFindingsOfProofTest(HermeticTest):
    def test_the_codex_rerun_gets_the_rest_of_the_hook_budget_with_low_effort(self):
        calls = []

        def fake_exec(self, prompt, schema, sandbox, cwd, timeout=None, effort=None, records_reads=True):
            calls.append((sandbox, timeout, effort))
            if "Выполни по очереди" in prompt:
                return {"results": [{"index": 1, "exit_code": 1, "output": "boom"}]}
            return {"completed": True, "summary": "s", "findings": [finding(command="python3 r.py", observed="boom")]}

        with mock.patch.object(review_common.SandboxSupport, "codex", return_value=None), \
                mock.patch.object(review_common.CodexReviewer, "_exec", fake_exec), \
                mock.patch.object(review_common.CodexReviewer, "configured_models", return_value={}):
            reviewer = review_common.CodexReviewer(Path("/tmp"))
            answer = reviewer.review_and_prove("req", "diff", Path("/tmp"))
        review, rerun = calls
        self.assertEqual(review[::2], ("workspace-write", None))
        self.assertAlmostEqual(review[1], reviewer.TIMEOUT - reviewer.PROOF_TIME, delta=1)
        self.assertEqual((rerun[0], rerun[2]), ("workspace-write", "low"))
        # Rounded: on Windows the clock can return one value twice, and deadline - now is 1800.0000000000002.
        self.assertLessEqual(round(rerun[1], 3), reviewer.TIMEOUT)
        self.assertTrue(answer["findings"][0]["confirmed"])

    def test_a_rerun_that_fails_leaves_the_findings_unconfirmed_with_a_reason(self):
        def rerun(prompt, schema):
            raise subprocess.TimeoutExpired(["codex"], 10)

        findings = [finding(command="make test", observed="FAIL")]
        check = ProofCheck(rerun)
        check.confirm(findings)
        self.assertFalse(findings[0]["confirmed"])
        self.assertIn("перепроверка не прошла", check.problem)
        # A failed rerun does not refute a finding that came with a proof: it keeps blocking.
        self.assertTrue(blocks(findings[0]))
        unproved = [finding()]
        ProofCheck(rerun).confirm(unproved)
        self.assertFalse(blocks(unproved[0]))

    def test_the_time_the_gate_spent_before_the_review_counts(self):
        calls = []

        def fake_exec(self, prompt, schema, sandbox, cwd, timeout=None, effort=None, records_reads=True):
            calls.append(timeout)
            return {"completed": True, "summary": "s", "findings": []}

        with mock.patch.object(review_common.SandboxSupport, "codex", return_value=None), \
                mock.patch.object(review_common.CodexReviewer, "_exec", fake_exec), \
                mock.patch.object(review_common.CodexReviewer, "configured_models", return_value={}):
            reviewer = review_common.CodexReviewer(Path("/tmp"))
            started = time.monotonic() - 300  # the diff and the copy took 300 s
            reviewer.review_and_prove("req", "diff", Path("/tmp"), None, started + reviewer.TIMEOUT)
            self.assertAlmostEqual(calls[0], reviewer.TIMEOUT - reviewer.PROOF_TIME - 300, delta=1)
            with self.assertRaises(RuntimeError):
                reviewer.review_and_prove("req", "diff", Path("/tmp"), None, time.monotonic() + reviewer.PROOF_TIME + 30)

    def test_a_folder_the_change_deletes_gives_its_parent_in_the_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            git("init", "-q", cwd=repo)
            (repo / "pkg" / "old").mkdir(parents=True)
            (repo / "pkg" / "keep.py").write_text("x = 1\n")
            (repo / "pkg" / "old" / "gone.py").write_text("y = 2\n")
            git("add", "-A", cwd=repo)
            git("commit", "-qm", "base", cwd=repo)
            git("rm", "-q", "pkg/old/gone.py", cwd=repo)
            git("commit", "-qm", "drop old", cwd=repo)
            (repo / "pkg" / "old").mkdir(exist_ok=True)  # ignored leftovers keep the folder on disk
            sandbox = ReviewSandbox(repo, repo / "pkg" / "old", GitAdapter())
            with sandbox as cwd:
                self.assertTrue(cwd.is_dir())
                self.assertEqual(cwd.name, "pkg")

    def test_a_slow_cleanup_of_the_copy_does_not_fail_the_review(self):
        sandbox = ReviewSandbox(Path("/tmp"), Path("/tmp"), GitAdapter())
        with tempfile.TemporaryDirectory() as directory:
            sandbox.worktree = Path(directory) / "copy"
            sandbox.worktree.mkdir()
            slow = mock.Mock(side_effect=subprocess.TimeoutExpired(["git"], 1))
            with mock.patch.object(review_common, "run", slow):
                sandbox.__exit__(None, None, None)
            self.assertFalse(sandbox.worktree.exists())
        self.assertLessEqual(sum(call.args[2] for call in slow.call_args_list), ReviewSandbox.CLEANUP)

    def test_a_long_status_budget_does_not_lengthen_the_removal_of_the_copy(self):
        sandbox = ReviewSandbox(Path("/tmp"), Path("/tmp"), GitAdapter(), status=ReviewSandbox.STATUS)
        with tempfile.TemporaryDirectory() as directory:
            sandbox.worktree = Path(directory) / "copy"
            sandbox.worktree.mkdir()
            slow = mock.Mock(side_effect=subprocess.TimeoutExpired(["git"], 1))
            with mock.patch.object(review_common, "run", slow):
                sandbox.__exit__(None, None, None)
        self.assertLessEqual(sum(call.args[2] for call in slow.call_args_list), ReviewSandbox.CLEANUP)

    def test_working_in_place_the_reviewer_writes_into_a_scratch_folder_outside(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve()

            class InPlace(VcsAdapter):
                names = ("inplace",)

                def status_command(self, untracked):
                    return [sys.executable, "-c", "print('clean')"]

            sandbox = ReviewSandbox(repo, repo, InPlace())
            with sandbox as cwd:
                scratch = sandbox.scratch
                self.assertTrue(scratch.is_dir())
                self.assertFalse(scratch.resolve().is_relative_to(repo))
                prompt = review_common.ReviewPrompt.inline().render("d", "p", runs=True, scratch=scratch)
                self.assertIn(str(scratch), prompt)
                self.assertIn("не создавай", prompt)
            self.assertFalse(scratch.exists())

    def test_the_rerun_returns_the_head_of_a_long_output_too(self):
        self.assertIn("первые 4000", review_common.PROOF_PROMPT)


class SecondReviewOfProofTest(HermeticTest):
    def test_a_filter_for_the_quoted_text_still_confirms(self):
        def rerun(output):
            return lambda prompt, schema: {"results": [{"index": 1, "exit_code": 0, "output": output}]}

        filtered = [finding(command="python3 -m unittest tests.test_x 2>&1 | grep FAILED", observed="FAILED")]
        ProofCheck(rerun("FAILED (failures=1)")).confirm(filtered)
        self.assertTrue(filtered[0]["confirmed"])
        alternatives = [finding(command='python3 -m unittest 2>&1 | grep -E "Ran|FAILED"', observed="FAILED")]
        ProofCheck(rerun("Ran 3 tests\nFAILED (failures=1)")).confirm(alternatives)
        self.assertTrue(alternatives[0]["confirmed"])
        echoed = [finding(command="echo FAILED | grep FAILED", observed="FAILED")]
        ProofCheck(rerun("FAILED")).confirm(echoed)
        self.assertFalse(echoed[0]["confirmed"])

    def test_a_script_whose_arguments_contain_the_quoted_text_still_confirms(self):
        findings = [finding(command="python3 -c \"from m import f; print(f({'confirmed': True}))\"", observed="True")]
        ProofCheck(lambda prompt, schema: {"results": [{"index": 1, "exit_code": 0, "output": "True"}]}).confirm(findings)
        self.assertTrue(findings[0]["confirmed"])
        for command in ("python3 r.py; echo True", "/bin/echo True", "(echo True)", "{ echo True; }", "command echo True"):
            with self.subTest(command=command):
                chained = [finding(command=command, observed="True")]
                ProofCheck(lambda prompt, schema: {"results": [{"index": 1, "exit_code": 0, "output": "True"}]}).confirm(chained)
                self.assertFalse(chained[0]["confirmed"])

    def test_a_failure_while_making_the_copy_removes_it(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            git("init", "-q", cwd=repo)
            (repo / "a.py").write_text("x = 1\n")
            git("add", "-A", cwd=repo)
            git("commit", "-qm", "base", cwd=repo)
            sandbox = ReviewSandbox(repo, repo, GitAdapter())
            real_run = review_common.run

            def failing_top(args, cwd, timeout=300):
                if args[:2] == ["git", "rev-parse"]:
                    raise subprocess.TimeoutExpired(args, timeout)
                return real_run(args, cwd, timeout)

            with mock.patch.object(review_common, "run", failing_top), self.assertRaises(subprocess.TimeoutExpired):
                with sandbox:
                    pass
            self.assertFalse(sandbox.worktree.exists())
            self.assertEqual(len(git("worktree", "list", cwd=repo).splitlines()), 1)

    def test_a_command_that_prints_the_quoted_text_itself_confirms_nothing(self):
        findings = [finding(command='echo "AssertionError: 2 != 3"', observed="AssertionError: 2 != 3")]
        ProofCheck(lambda prompt, schema: {"results": [{"index": 1, "exit_code": 0, "output": "AssertionError: 2 != 3"}]}).confirm(findings)
        self.assertFalse(findings[0]["confirmed"])

    def test_a_further_edit_to_an_already_modified_file_voids_the_review(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            edited = repo / "a.py"
            edited.write_text("modified before the review\n")

            class InPlace(VcsAdapter):
                names = ("inplace",)

                def status_command(self, untracked):
                    return [sys.executable, "-c", "print(' M a.py')"]

            with self.assertRaisesRegex(RuntimeError, "изменил рабочую копию"):
                with ReviewSandbox(repo, repo, InPlace()):
                    edited.write_text("changed again by the reviewer\n")

    def test_the_scratch_folder_is_writable_for_both_reviewers(self):
        claude = review_common.HeadlessClaude("m", "low", "Bash", Path("/tmp"), writable=Path("/tmp/scratch"))
        with mock.patch.object(review_common, "run_tree", side_effect=RuntimeError("stop")) as run_tree:
            with self.assertRaises(RuntimeError):
                claude.ask("p", "{}")
        command = run_tree.call_args.args[0]
        self.assertEqual(command[command.index("--add-dir") + 1], str(Path("/tmp/scratch")))  # \\tmp\\scratch on Windows

    def test_a_headless_claude_has_only_the_tools_it_was_given(self):
        for tools in ("Read,Grep,Glob", ""):
            with self.subTest(tools), mock.patch.object(review_common, "run_tree", side_effect=RuntimeError("stop")) as run_tree:
                with self.assertRaises(RuntimeError):
                    review_common.HeadlessClaude("m", "low", tools, Path("/tmp")).ask("p", "{}")
                command = run_tree.call_args.args[0]
                self.assertEqual(command[command.index("--tools") + 1], tools)
                self.assertEqual(command[command.index("--disallowedTools") + 1], "mcp__*")
                self.assertEqual("--allowedTools" in command, bool(tools))


class ReviewedCodeSettingsTest(HermeticTest):
    """The settings of the reviewed code do not reach its reviewer (#691); seen live with marker hooks and MCP servers."""

    real_programs = ("git",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve() / "a \"quoted\" répo" if os.name != "nt" else Path(directory.name).resolve() / "a répo"
        self.git("init", "-q", "-b", "main", str(self.repo), cwd=Path(directory.name))
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "a.py").write_text("x = 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")

    def git(self, *arguments: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *arguments], cwd=cwd or self.repo,
                              capture_output=True, text=True, check=True, timeout=60).stdout.strip()

    def command(self, call) -> list[str]:
        with mock.patch.object(review_common, "run_tree", side_effect=RuntimeError("stop")) as run_tree, \
                self.assertRaisesRegex(RuntimeError, "stop"):
            call()
        return run_tree.call_args.args[0]

    def test_claude_reads_the_persons_settings_only(self):
        command = self.command(lambda: review_common.HeadlessClaude("m", "low", "Read", self.repo).ask("p", "{}"))
        self.assertEqual(command[command.index("--setting-sources") + 1], "user")

    def test_codex_does_not_trust_the_copy(self):
        tomllib = __import__("tomllib")
        with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()) as cwd:
            command = self.command(lambda: review_common.CodexReviewer(cwd)._exec("p", Path("s.json"), "workspace-write", cwd))
            top = self.git("rev-parse", "--show-toplevel", cwd=cwd)
        given = [tomllib.loads(command[index + 1]) for index, word in enumerate(command) if word == "-c"]
        projects = next(setting["projects"] for setting in given if "projects" in setting)
        self.assertLessEqual({cwd.resolve(), Path(top).resolve()}, {Path(folder) for folder in projects})
        self.assertIn(("--add-dir", str(Path(top))), list(zip(command, command[1:])),
                      "Codex keeps .git closed at the top of a folder it may write to, and the reviewer may start below it")
        with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()) as cwd:
            self.assertNotIn("--add-dir", self.command(lambda: review_common.CodexReviewer(cwd)._exec("p", Path("s.json"), "read-only", cwd)))
        self.assertEqual({entry["trust_level"] for entry in projects.values()}, {"untrusted"})
        self.assertIn({"approval_policy": "never"}, given, "without trust Codex would ask before it runs a proof")
        self.assertEqual(command[command.index("-s") + 1], "workspace-write")

    def test_a_repository_in_the_temp_folder_is_closed_to_the_proofs_of_codex(self):
        """Seen live with `codex sandbox`: the whole temp folder is open to a command, the .git of a repository in it too."""
        def options(sandbox: str = "workspace-write", temp: Path | None = None, workdir: Path = self.repo) -> tuple[list[str], dict, Path | None]:
            reviewer = review_common.CodexReviewer(workdir)
            with mock.patch.object(review_common.tempfile, "gettempdir", return_value=str(temp or self.repo.parent)), \
                    mock.patch.object(review_common, "run_tree", side_effect=RuntimeError("stop")) as run_tree:
                for _ in range(2):  # the review and the rerun of its proofs
                    with self.assertRaisesRegex(RuntimeError, "stop"):
                        reviewer._exec("p", Path("s.json"), sandbox, cwd)
            self.assertEqual(run_tree.call_args_list[0].args[3], run_tree.call_args_list[1].args[3], "a proof finds the files of the review")
            return run_tree.call_args.args[0], run_tree.call_args.args[3], reviewer.temp

        elsewhere = self.repo.parent / "elsewhere"
        elsewhere.mkdir()
        with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()) as cwd:
            command, environment, temp = options()
            for key in ("exclude_slash_tmp", "exclude_tmpdir_env_var"):
                self.assertIn(f"sandbox_workspace_write.{key}=true", command)
            self.assertIn(("--add-dir", str(temp)), list(zip(command, command[1:])))
            self.assertEqual({environment[name] for name in ("TMPDIR", "TEMP", "TMP")}, {str(temp)})
            self.assertTrue(temp.is_dir())
            self.assertFalse([word for word in options("read-only")[0] if "sandbox_workspace_write" in word])
            away = Path(os.sep, "home", "repo")
            for top, closed in ((away, False), (elsewhere / "linked", True)):  # a linked worktree, its repository elsewhere
                with self.subTest(top=top), mock.patch.object(
                        review_common, "git_places", side_effect=lambda folder, top=top: (top if folder == away else cwd, cwd, away / ".git")):
                    command, _, temp = options(temp=elsewhere, workdir=away)
                    self.assertEqual(any("sandbox_workspace_write" in word for word in command), closed)
                    self.assertEqual(temp is not None, closed)

    def test_a_folder_outside_git_is_not_trusted_either(self):
        """Codex compares real paths, and takes settings of the folders above as well."""
        folder = self.repo.parent / "plain" / "deep"
        folder.mkdir(parents=True)
        link = self.repo.parent / "link"
        try:
            link.symlink_to(folder, target_is_directory=True)
        except OSError:  # Windows without the right to make one
            link = folder
        said = __import__("tomllib").loads(review_common.CodexReviewer.distrust(link)[-1])["projects"]
        self.assertLessEqual({folder, folder.parent, self.repo.parent}, {Path(name) for name in said})
        self.assertEqual(review_common.claude_sandbox(self.repo.parent, self.repo.parent), review_common.CLAUDE_SANDBOX)

    def test_the_proofs_of_claude_write_neither_to_the_git_directory_nor_to_the_persons_copy(self):
        calls = []

        def ask(self, prompt, schema):
            calls.append(self.settings)
            if len(calls) == 1:
                return {"completed": True, "summary": "s", "findings": [finding(command="python3 r.py", observed="boom")]}, None
            return {"results": [{"index": 1, "exit_code": 1, "output": "boom"}]}, None

        with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()) as cwd, \
                mock.patch.object(review_common.SandboxSupport, "claude", return_value=None), \
                mock.patch.object(review_common.HeadlessClaude, "ask", ask):
            reviewer = review_common.ClaudeReviewer(self.repo / "pkg")
            answer = reviewer.review_and_prove("req", "diff", cwd)
            reviewer.recheck(answer["findings"], cwd)
            top, own = (Path(self.git("rev-parse", "--path-format=absolute", option, cwd=cwd)) for option in ("--show-toplevel", "--git-dir"))
        self.assertEqual(len(calls), 3, "the review, the rerun of its proofs and the proofs of an earlier round")
        for settings in calls:
            closed = {Path(path) for path in settings["sandbox"]["filesystem"]["denyWrite"]}
            self.assertEqual(closed, {top / ".git", own, self.repo / ".git", self.repo})
            self.assertTrue(settings["sandbox"]["enabled"])

    def test_a_copy_for_the_proofs_inside_the_persons_own_stays_writable(self):
        """A temp folder inside the repository."""
        inside = self.repo / "tmp"
        inside.mkdir()
        with mock.patch.object(tempfile, "tempdir", str(inside)), ReviewSandbox(self.repo, self.repo, GitAdapter()) as cwd:
            closed = [Path(path) for path in review_common.claude_sandbox(cwd, self.repo)["sandbox"]["filesystem"]["denyWrite"]]
        self.assertIn(self.repo / ".git", closed)
        self.assertNotIn(self.repo, closed)

    def test_a_git_file_the_proofs_plant_does_not_open_the_git_directory(self):
        with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()) as cwd:
            before = review_common.claude_sandbox(cwd, self.repo)
            for text in ("garbage", f"gitdir: {self.repo.parent / 'evil'}"):
                (cwd / ".git").write_text(text)
                self.assertEqual(review_common.claude_sandbox(cwd, self.repo), before)
            (cwd / ".git").unlink()

    @unittest.skipIf(os.name == "nt", "a shell script as the program")
    def test_git_in_the_copy_runs_no_program_of_the_reviewed_code(self):
        marker, program = self.repo.parent / "ran", self.repo.parent / "program"
        program.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        program.chmod(0o755)
        module = self.git("rev-parse", "HEAD")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{module},mod")
        (self.repo / "hooks").mkdir()
        (self.repo / "hooks" / "post-index-change").write_text(program.read_text())
        (self.repo / "hooks" / "post-index-change").chmod(0o755)
        self.git("add", "hooks")
        self.git("commit", "-qm", "a submodule and a hook")
        self.git("config", "core.hooksPath", "hooks")  # as projects do: the folder of the reviewed code
        head = self.git("rev-parse", "HEAD")

        def evil(folder: Path) -> Path:
            self.git("init", "-q", str(folder))
            self.git("config", "core.fsmonitor", str(program), cwd=folder)
            return folder / ".git"

        with ReviewSandbox(self.repo, self.repo, GitAdapter()) as cwd:
            pass
        sandbox = ReviewSandbox(self.repo, self.repo, GitAdapter())
        with sandbox as cwd:
            marker.unlink(missing_ok=True)
            (cwd / "pkg" / "a.py").touch()
            ReviewSandbox.changed(cwd)
            self.assertFalse(marker.exists(), "the project's own hook")
            shutil.rmtree(cwd / "mod", ignore_errors=True)
            evil(cwd / "mod")
            ReviewSandbox.changed(cwd)
            sandbox.reset(head)
            self.assertFalse(marker.exists(), "a repository planted in place of a submodule")
            pointer = (cwd / ".git").read_text()
            (cwd / ".git").write_text(f"gitdir: {evil(self.repo.parent / 'other')}\n")
            marker.unlink(missing_ok=True)
            ReviewSandbox.changed(cwd)
            with contextlib.suppress(RuntimeError):
                sandbox.reset(head)
            self.assertFalse(marker.exists(), "another git directory")
            (cwd / ".git").write_text(pointer)

    def test_the_reviewer_is_told_where_the_projects_rules_are(self):
        for runs in (True, False):
            text = review_common.ReviewPrompt.inline().render("req", "diff", runs=runs)
            self.assertIn("CLAUDE.md", text)
            self.assertIn("AGENTS.md", text)
            self.assertIn(".claude/CLAUDE.md", text)
            self.assertIn("в каждом каталоге от корня", text, "a monorepo keeps rules between the root and the changed file")

    def test_git_that_does_not_answer_is_an_error_and_no_open_git_directory(self):
        real = review_common.run
        with ReviewSandbox(self.repo, self.repo / "pkg", GitAdapter()) as cwd:
            for answer in (subprocess.CompletedProcess([], 128, "", "fatal: broken"), subprocess.CompletedProcess([], 0, "one line\n", "")):
                with mock.patch.object(review_common, "run", return_value=answer), self.assertRaisesRegex(RuntimeError, "git rev-parse"):
                    review_common.claude_sandbox(cwd, self.repo)

            def old(args, *rest):  # git before 2.31 gives an option it does not know back as a line
                result = real([word for word in args if not word.startswith("--path-format")], *rest)
                result.stdout = "".join(f"{word}\n" for word in args if word.startswith("--path-format")) + result.stdout
                return result

            with mock.patch.object(review_common, "run", old):
                closed = review_common.claude_sandbox(cwd, self.repo)["sandbox"]["filesystem"]["denyWrite"]
        self.assertIn(self.repo / ".git", [Path(path) for path in closed])


class CodexHookFailureTest(HermeticTest):
    """A failure of the publication check: before a publication is recognised it lets the command through,
    after that it denies."""

    real_programs = ("git",)

    @unittest.skipIf(os.name == "nt", "process groups and a sleeping child are POSIX here")
    def test_a_copy_locked_by_a_killed_add_goes_with_the_watchdog_and_with_the_next_review(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            git("init", "-q", cwd=repo)
            (repo / "a.py").write_text("x = 1\n")
            git("add", "-A", cwd=repo)
            git("commit", "-qm", "base", cwd=repo)
            sandbox = ReviewSandbox(repo, repo, GitAdapter())
            self.addCleanup(review_common.LEFTOVERS.sandboxes.clear)
            sandbox.__enter__()
            # What git leaves when it is killed in the middle of `worktree add`.
            git("worktree", "lock", "--reason", "initializing", str(sandbox.worktree), cwd=repo)
            review_common.LEFTOVERS.abandon(budget=5)
            self.assertEqual(git("worktree", "list", cwd=repo).count("\n"), 1)
            stale = Path(tempfile.mkdtemp(prefix="review-worktree-"))
            git("worktree", "add", "--detach", "--quiet", str(stale), "HEAD", cwd=repo)
            git("worktree", "lock", "--reason", "initializing", str(stale), cwd=repo)
            shutil.rmtree(stale)
            with ReviewSandbox(repo, repo, GitAdapter()):
                pass
            self.assertEqual(git("worktree", "list", cwd=repo).count("\n"), 1, "a locked copy with no folder stays")

    def test_a_locked_copy_of_a_linked_worktree_goes_with_the_watchdog(self):
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory).resolve() / "main"
            main.mkdir()
            git("init", "-q", cwd=main)
            (main / "a.py").write_text("x = 1\n")
            git("add", "-A", cwd=main)
            git("commit", "-qm", "base", cwd=main)
            linked = main.parent / "linked"
            git("worktree", "add", "-q", "--detach", str(linked), "HEAD", cwd=main)
            self.addCleanup(review_common.LEFTOVERS.sandboxes.clear)
            sandbox = ReviewSandbox(linked, linked, GitAdapter())
            sandbox.__enter__()
            git("worktree", "lock", "--reason", "initializing", str(sandbox.worktree), cwd=main)
            review_common.LEFTOVERS.abandon(budget=5)
            self.assertEqual(git("worktree", "list", cwd=main).count("\n"), 2, "the locked review copy stays registered")

    def test_the_watchdog_cleanup_keeps_to_its_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            git("init", "-q", cwd=repo)
            (repo / "a.py").write_text("x = 1\n")
            git("add", "-A", cwd=repo)
            git("commit", "-qm", "base", cwd=repo)
            self.addCleanup(review_common.LEFTOVERS.sandboxes.clear)
            sandboxes = [ReviewSandbox(repo, repo, GitAdapter()) for _ in range(3)]
            for sandbox in sandboxes:
                sandbox.__enter__()
            real_rmtree = shutil.rmtree
            with mock.patch.object(review_common.shutil, "rmtree", lambda *args, **kwargs: time.sleep(3)):
                started = time.monotonic()
                review_common.LEFTOVERS.abandon(budget=0.5)
                seconds = time.monotonic() - started
            self.assertLess(seconds, 1.5, "a slow delete of the copy ran past the watchdog's budget")
            self.assertEqual(git("worktree", "list", cwd=repo).count("\n"), 1)
            for sandbox in sandboxes:
                for leftover in Path(tempfile.gettempdir()).glob(f"{sandbox.worktree.name}*"):
                    real_rmtree(leftover, ignore_errors=True)


class CarryTest(HermeticTest):
    def test_a_carried_blocker_stands_unless_reported_again_as_one(self):
        blocker = {**finding(priority="P1", title="t"), "_number": 3, "_status": "unknown", "since": 1}
        for again in ([], [finding(priority="P2", title="t")], [finding(priority="P1", title="t")]):
            with self.subTest(again=again):
                findings = list(again)
                review_common.carry(findings, [blocker])
                self.assertEqual(sum(1 for item in findings if item.get("proof_unchecked")), 1)
                self.assertEqual(sum(1 for item in findings if item.get("priority") == "P1"), 1, "no double")
        # Two blockers of one name: which one was reported again is a guess, so both stay.
        findings = [{**finding(priority="P1", title="t"), "line": 80}]
        review_common.carry(findings, [blocker, {**blocker, "line": 80, "_number": 4}])
        self.assertEqual(sorted(item["line"] for item in findings if item.get("proof_unchecked")), [1, 80])


REAL_PUBLISH = review_common.GitAdapter.publish  # PublishTest replaces it for the publish runs
REAL_BACKLOG = review_common.GitAdapter.backlog


class PublishTest(HermeticTest):
    """publish runs the tests and the review and publishes only when both are through; merge checks the PR's head."""

    real_programs = ("git",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        top = Path(directory.name).resolve()
        git("init", "--bare", "-q", "-b", "main", str(top / "origin.git"), cwd=top)
        git("clone", "-q", str(top / "origin.git"), "work", cwd=top)
        self.work = top / "work"
        git("config", "user.email", "t@example.com", cwd=self.work)
        git("config", "user.name", "T", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 1\n", "test_m.py": self.unit_test(1)})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("remote", "set-head", "origin", "main", cwd=self.work)
        git("checkout", "-q", "-b", "feature", cwd=self.work)
        self.store = review_evidence.ReceiptStore(top / "receipts")
        self.description = top / "pr.md"
        self.description.write_text("# Return two\n\nf returns 2.\n")
        self.answers = []
        # The task's run with the person's approvals: publish refuses without them.
        self.state = top / "state"
        run_dir = self.state / "runs" / "task"
        run_dir.mkdir(parents=True)
        (self.state / "active_run").write_text("task", encoding="utf-8")
        for name in ("spec.md", "plan.md"):
            (run_dir / name).write_text(f"{name}\n", encoding="utf-8")
        self.task = review_evidence.TaskRun(run_dir)
        self.task.approve("test")
        self.enterContext(mock.patch.dict(os.environ, {"STATEM_STATE_DIR": str(self.state)}))

        def review_and_prove(description, patch, cwd, scratch=None, carried=(), deadline=None):
            return self.answers.pop(0) if self.answers else {"completed": True, "summary": "ok", "findings": []}
        reviewer = mock.Mock(label="R", cost_usd=0, warnings=[])
        reviewer.review_and_prove.side_effect = review_and_prove
        reviewer.recheck.side_effect = lambda items, cwd, deadline=None: ["open"] * len(items)
        self.reviewer = reviewer
        self.enterContext(mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=reviewer))
        self.published = []
        self.enterContext(mock.patch.object(review_common.GitAdapter, "publish",
                                            lambda adapter, root, title, body: self.published.append((title, body.read_text())) or "https://x/pull/1"))
        self.issues = []
        self.enterContext(mock.patch.object(review_common.GitAdapter, "backlog",
                                            lambda adapter, root, title, body: self.issues.append((title, body.read_text()))
                                            or f"https://x/issues/{len(self.issues)}"))

    @staticmethod
    def unit_test(value: int) -> str:
        return f"import unittest\nfrom m import f\n\n\nclass T(unittest.TestCase):\n    def test_f(self):\n        self.assertEqual(f(), {value})\n"

    def commit(self, files: dict[str, str]) -> None:
        for name, content in files.items():
            (self.work / name).write_text(content)
        git("add", "-A", cwd=self.work)
        git("commit", "-qm", "change", cwd=self.work)

    def publish(self, description=None, **options) -> int:
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.publish([[sys.executable, "-m", "unittest"]], description or self.description,
                               options.get("title"), None, None, options.get("accept_growth"))
        self.output = out.getvalue()
        return code

    def test_claude_without_its_sandbox_on_codex_code_blocks_on_unproven_blockers(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        found = ({"completed": True, "summary": "bad", "findings": [finding("P1", title="division by zero")]}, 0)
        # Also Claude Code's own code, where no other vendor may see it and Codex cannot run the proofs.
        # Where it was never asked and Codex is not there, Claude alone reviews as it always did.
        for name, env, allowed, asked, codex, blocks in (("codex wrote", {"CODEX_THREAD_ID": "t"}, True, True, True, True),
                                                         ("no", {"CLAUDECODE": "1"}, False, True, False, True),
                                                         ("not asked, codex", {"CLAUDECODE": "1"}, False, False, True, True),
                                                         ("not asked, alone", {"CLAUDECODE": "1"}, False, False, False, False)):
            with self.subTest(name), mock.patch.dict(os.environ, env), \
                    mock.patch.object(review_evidence, "other_vendor_review", return_value=allowed), \
                    mock.patch.object(review_evidence, "other_vendor_asked", return_value=asked), \
                    mock.patch.object(review_evidence.CodexReviewer, "available", return_value=codex), \
                    mock.patch.object(review_common.SandboxSupport, "claude", return_value="no sandbox"), \
                    mock.patch.object(review_common.HeadlessClaude, "ask", lambda *args, **kwargs: copy.deepcopy(found)), \
                    mock.patch.object(review_evidence.ReviewerChoice, "make", lambda *args, **kwargs: review_common.ClaudeReviewer(self.work)):
                self.store = review_evidence.ReceiptStore(self.work.parent / f"receipts-{name}")
                self.assertEqual(self.publish() != 0, blocks, self.output)
                self.assertEqual(self.published == [], blocks, "an unproven P1 of Claude without its sandbox is no reason to publish")

    def without_a_run(self) -> None:
        (self.state / "active_run").unlink()

    def test_documentation_alone_is_published_without_a_run(self):
        (self.work / "docs").mkdir()
        self.commit({"README.md": "Usage\n", "docs/guide.rst": "a note\n"})
        self.without_a_run()
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.published[-1][0], "Return two")
        self.assertEqual(self.reviewer.review_and_prove.call_args.args[0], self.description.read_text())

    def test_a_repository_of_commands_inside_another_needs_a_run(self):
        self.commit({"deploy.md": "do it\n"})
        self.without_a_run()
        outer = self.work.parent / "outer"
        outer.mkdir()
        git("init", "-q", cwd=outer)
        (outer / ".claude").mkdir()
        self.work = self.work.rename(outer / ".claude" / "commands")
        with self.assertRaisesRegex(review_evidence.EvidenceError, "нет активного запуска"):
            self.publish()

    def test_code_on_an_unpushed_main_branch_goes_out_with_the_documentation(self):
        git("remote", "set-head", "origin", "--delete", cwd=self.work)
        git("checkout", "-q", "main", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 1  # one\n"})
        git("checkout", "-q", "-B", "feature", cwd=self.work)
        self.commit({"README.md": "Usage\n"})
        self.without_a_run()
        with self.assertRaisesRegex(review_evidence.EvidenceError, "нет активного запуска"):
            self.publish()

    def test_the_persons_diff_settings_do_not_hide_what_changed(self):
        git("config", "diff.noprefix", "true", cwd=self.work)
        self.commit({"README.md": "Usage\n"})
        self.without_a_run()
        self.assertEqual(self.publish(), 0, self.output)

    def test_code_committed_while_the_diff_is_read_is_not_published_as_documentation(self):
        self.commit({"README.md": "Usage\n"})
        self.without_a_run()
        read = review_evidence.Repository.patch

        def patch(repository, base):
            found = read(repository, base)
            if not (self.work / "late.py").exists():
                self.commit({"late.py": "x = 1\n"})
            return found

        with mock.patch.object(review_evidence.Repository, "patch", patch), \
                self.assertRaisesRegex(review_evidence.EvidenceError, "HEAD сдвинулся"):
            self.publish()
        self.assertEqual(self.published, [])

    def test_a_diff_cut_short_is_no_documentation(self):
        self.commit({"README.md": "Usage\n", "m.py": "def f():\n    return 2\n"})
        self.without_a_run()
        blob = git("rev-parse", "origin/main:m.py", cwd=self.work).strip()
        stored = self.work / ".git" / "objects" / blob[:2] / blob[2:]
        stored.chmod(0o600)  # Windows deletes no read-only file
        stored.unlink()
        with self.assertRaisesRegex(review_evidence.EvidenceError, "git diff"):
            self.publish()
        self.assertEqual(self.published, [])

    def test_documentation_is_not_reviewed_against_a_spec_nobody_approved(self):
        self.commit({"README.md": "Usage\n"})
        self.task.path("spec").write_text("another task, still open\n", encoding="utf-8")
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.reviewer.review_and_prove.call_args.args[0], self.description.read_text())

    def test_a_document_the_agents_rules_link_to_is_not_published_without_a_run(self):
        git("checkout", "-q", "main", cwd=self.work)
        (self.work / "docs").mkdir()
        try:
            (self.work / "CLAUDE.md").symlink_to("docs/guide.md")
        except OSError as error:
            self.skipTest(f"no symlinks here: {error}")
        names = ["docs/guide.md", "docs/правила — все.md", *(['docs/a"b\tc.md'] if os.name != "nt" else [])]  # Git quotes these
        for number, name in enumerate(names[1:]):
            (self.work / f"rules{number}").mkdir()
            (self.work / f"rules{number}" / "AGENTS.md").symlink_to(f"../{name}")
        self.commit({name: "a rule\n" for name in names})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        self.without_a_run()
        for number, name in enumerate(names):
            git("checkout", "-q", "-B", f"feature{number}", "main", cwd=self.work)
            self.commit({name: "another rule\n"})
            with self.subTest(name=name), self.assertRaisesRegex(review_evidence.EvidenceError, "нет активного запуска"):
                self.publish()
            git("checkout", "-q", "-B", f"moved{number}", "main", cwd=self.work)
            git("mv", name, "docs/moved.md", cwd=self.work)
            git("commit", "-qm", "move", cwd=self.work)
            with self.subTest(moved=name), self.assertRaisesRegex(review_evidence.EvidenceError, "нет активного запуска"):
                self.publish()
        self.assertEqual(self.published, [])

    def approve_spec(self, text: str) -> None:
        self.task.path("spec").write_text(text, encoding="utf-8")
        self.task.approve("test")

    def test_documentation_beside_an_approved_task_is_reviewed_against_both_texts(self):
        self.approve_spec("The cart keeps {items} for a week.\n")
        self.commit({"README.md": "Usage\n"})
        self.assertEqual(self.publish(), 0, self.output)
        given = self.reviewer.review_and_prove.call_args.args[0]
        self.assertIn("ТЗ может относиться к другой задаче", given)
        self.assertLess(given.index("f returns 2."), given.index("The cart keeps {items} for a week."))
        self.assertNotIn("The cart", self.published[-1][1], "the PR gets the description alone")

    def test_a_long_description_does_not_push_the_approved_spec_out(self):
        self.commit({"README.md": "Usage\n"})
        self.description.write_text("# Docs\n" + "words " * 5000, encoding="utf-8")
        for size, both in ((0, True), (5000, True), (20000, False)):
            self.approve_spec("x" * size + "Every chapter gets an example.\n")
            self.assertEqual(self.publish(), 0, self.output)
            given = self.reviewer.review_and_prove.call_args.args[0]
            with self.subTest(size=size):
                self.assertEqual("Every chapter gets an example." in given, both)
                self.assertGreater(given.count("words "), 300, "nor does a long spec push the description out")

    def test_code_is_not_reviewed_as_documentation_after_a_manual_review(self):
        self.commit({"README.md": "Usage\n"})
        self.assertEqual(self.publish(), 0, self.output)
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.review(self.task.directory / "review-requirements.md")
        self.assertEqual(self.publish(), 0, self.output)
        self.assertTrue(self.reviewer.review_and_prove.call_args.args[0].startswith("spec.md\n"))

    def test_a_pushed_documentation_branch_is_published_again_without_a_diff(self):
        """The workplace base can be the pushed branch: nothing is left to compare, the review still stands."""
        pushed = mock.patch.object(review_common.GitAdapter, "default_base", return_value="HEAD")
        self.commit({"README.md": "Usage\n"})
        self.approve_spec("Every chapter gets an example.\n")
        self.assertEqual(self.publish(), 0, self.output)
        with pushed:
            self.assertEqual(self.publish(), 0, self.output)
            self.description.write_text("# Return two\n\nA corrected text.\n", encoding="utf-8")
            self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("A corrected text.", self.published[-1][1])
        self.assertEqual(self.reviewer.review_and_prove.call_count, 1)
        self.approve_spec("another spec\n")
        with pushed, self.assertRaisesRegex(review_evidence.EvidenceError, "no code changes"):
            self.publish()

    def test_a_pushed_branch_of_a_no_spec_run_is_published_again_without_a_diff(self):
        self.commit({"README.md": "Usage\n"})
        self.task.path("spec").write_text("a draft\n", encoding="utf-8")
        self.task.declare_exception("words only")
        self.assertEqual(self.publish(), 0, self.output)
        with mock.patch.object(review_common.GitAdapter, "default_base", return_value="HEAD"):
            self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.reviewer.review_and_prove.call_count, 1)

    def test_the_draft_of_a_no_spec_run_is_not_called_an_approved_spec(self):
        self.commit({"README.md": "Usage\n"})
        self.task.path("spec").write_text("a draft\n", encoding="utf-8")
        self.task.declare_exception("words only")
        self.assertEqual(self.publish(), 0, self.output)
        given = self.reviewer.review_and_prove.call_args.args[0]
        self.assertTrue(given.startswith(self.description.read_text()), given)
        self.assertNotIn("a draft", given)

    def test_a_missing_description_is_named(self):
        self.commit({"README.md": "Usage\n"})
        with self.assertRaisesRegex(review_evidence.EvidenceError, "gone.md is missing"):
            self.publish(self.description.with_name("gone.md"))

    def test_documentation_is_reviewed_again_when_either_text_changes(self):
        self.commit({"README.md": "Usage\n"})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.reviewer.review_and_prove.call_count, 1, "nothing changed")
        self.description.write_text("# Return two\n\nSaid better.\n", encoding="utf-8")
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.reviewer.review_and_prove.call_count, 2, "a new description")
        self.approve_spec("another spec\n")
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.reviewer.review_and_prove.call_count, 3, "a new spec")
        for count, end in ((4, "one end"), (5, "another end")):
            self.description.write_text("# Return two\n\n" + "words " * 5000 + end, encoding="utf-8")
            self.assertEqual(self.publish(), 0, self.output)
            self.assertEqual(self.reviewer.review_and_prove.call_count, count, "the end of a long description")

    def test_the_spec_alone_is_given_for_documentation_without_a_description_and_for_code(self):
        self.approve_spec("Every chapter gets an example.\n")
        self.commit({"README.md": "Usage\n"})
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.publish([[sys.executable, "-m", "unittest"]], None, None, None, None, None), 0)
        self.assertEqual(self.reviewer.review_and_prove.call_args.args[0], "Every chapter gets an example.\n")
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertNotIn("f returns 2.", self.reviewer.review_and_prove.call_args.args[0])

    def test_documentation_without_a_run_needs_a_description(self):
        self.commit({"README.md": "Usage\n"})
        self.without_a_run()
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(review_evidence.EvidenceError, "--description FILE"):
            cli.publish([[sys.executable, "-m", "unittest"]], None, None, None, None, None)

    def test_anything_but_documentation_needs_a_run(self):
        self.without_a_run()
        git("checkout", "-q", "main", cwd=self.work)
        (self.work / "rules").mkdir()
        text = "".join(f"a long enough rule number {number}\n" for number in range(20))
        self.commit({"rules/x.md": text, "app.py": text})
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)

        def code():
            self.commit({"README.md": "Usage\n", "m.py": "def f():\n    return 2\n"})

        def rule():
            self.commit({"rules/x.md": "changed\n"})

        def agents():
            self.commit({"README.md": "Usage\n", "AGENTS.md": "obey\n"})

        def text():  # prose for the edit gate, behaviour for a build
            self.commit({"README.md": "Usage\n", "requirements.txt": "one-package\n"})

        def converted():
            (self.work / ".git" / "info" / "attributes").write_text("*.py diff=same\n", encoding="utf-8")
            git("config", "diff.same.textconv", "true", cwd=self.work)
            code()

        def override():
            self.commit({"AGENTS.override.md": "obey\n"})

        def module(setting, value):
            git("config", setting, value, cwd=self.work)
            head = git("rev-parse", "HEAD", cwd=self.work).strip()
            self.commit({"README.md": "Usage\n"})
            git("update-index", "--add", "--cacheinfo", f"160000,{head},vendored", cwd=self.work)
            git("commit", "-qm", "a submodule", cwd=self.work)

        def ignored():  # the repository's own setting, committed
            (self.work / ".gitmodules").write_text('[submodule "vendored"]\n\tpath = vendored\n\turl = ../vendored\n\tignore = all\n')
            module("diff.renames", "true")
            git("push", "-q", "-f", "origin", "HEAD:refs/heads/with-module", cwd=self.work)
            git("update-index", "--cacheinfo", f"160000,{git('rev-parse', 'HEAD', cwd=self.work).strip()},vendored", cwd=self.work)
            git("commit", "-qm", "move the submodule", cwd=self.work)
            touched = review_evidence.Repository(self.work).patch("origin/with-module").paths()
            self.assertEqual(touched, ["vendored"])

        def driver():
            (self.work / ".git" / "info" / "attributes").write_text("*.py diff=quiet\n", encoding="utf-8")
            git("config", "diff.quiet.command", "true", cwd=self.work)
            code()

        def move(source):
            (self.work / "docs").mkdir(exist_ok=True)
            git("mv", source, "docs/x.md", cwd=self.work)
            self.commit({"README.md": "Usage\n"})

        def strange():
            self.commit({"a b": "x\n", "README.md": "Usage\n"})

        def nothing():
            pass

        for number, change in enumerate((code, rule, agents, lambda: move("rules/x.md"), lambda: move("app.py"), strange, nothing,
                                          override,
                                          lambda: module("diff.submodule", "log"), lambda: module("diff.ignoreSubmodules", "all"),
                                          ignored, driver, converted, text)):
            with self.subTest(change=number):
                git("checkout", "-q", "-B", f"change-{number}", "origin/main", cwd=self.work)
                change()
                with self.assertRaisesRegex(review_evidence.EvidenceError, "нет активного запуска"):
                    self.publish()
        self.assertEqual(self.published, [])

    def test_suites_run_side_by_side(self):
        """Each suite waits for the other one of its side (f() tells HEAD from the base), however busy the machine is."""
        met = Path(self.enterContext(tempfile.TemporaryDirectory()))
        slow = ("import pathlib, time, unittest\nimport m\n\n\nclass S(unittest.TestCase):\n    def test_s(self):\n"
                f"        marks = pathlib.Path({str(met)!r})\n"
                "        (marks / f'{m.f()}-%s').touch()\n"
                "        until = time.monotonic() + 30\n"
                "        while not (marks / f'{m.f()}-%s').exists() and time.monotonic() < until:\n"
                "            time.sleep(0.05)\n"
                "        if not (marks / f'{m.f()}-%s').exists():\n"
                "            (marks / f'{m.f()}-%s-alone').touch()\n")
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2),
                     "test_a.py": slow % ("a", "b", "b", "a"), "test_b.py": slow % ("b", "a", "a", "b")})
        runners = [[sys.executable, "-m", "unittest", "test_a"], [sys.executable, "-m", "unittest", "test_b"]]
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.publish(runners, self.description, None, None, None, None)
        self.assertEqual(sorted(mark.name for mark in met.iterdir()), ["1-a", "1-b", "2-a", "2-b"])
        self.assertEqual(code, 1, "neither catches the change")
        for runner in runners:
            self.assertEqual(len([r for r in self.store.tests(review_evidence.Repository(self.work).head()) if r["command"] == runner]), 1)
        self.assertNotIn("уже прошли", out.getvalue())

    def test_a_change_with_its_test_and_a_clean_review_is_published(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "ok", "findings": [finding("P2", title="a nicety")]})
        self.assertEqual(self.publish(), 0, self.output)
        title, body = self.published[-1]
        self.assertEqual(title, "Return two")
        self.assertIn("f returns 2.", body)
        self.assertIn("## Follow-ups", body)
        self.assertIn("P2 a.py:1 a nicety", body)

    def round_two(self, fix: dict, blockers: int, **options) -> int:
        """Round 1 with two confirmed P1 stops; a fix commit; round 2 answers with `blockers` P1."""
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [
            finding("P1", title="one", confirmed=True), finding("P1", title="two", confirmed=True)]})
        self.assertEqual(self.publish(), 1)
        self.commit(fix)
        self.answers.append({"completed": True, "summary": "s", "findings": [
            finding("P1", title=f"new {index}", confirmed=True) for index in range(blockers)]})
        return self.publish(**options)

    GROWN = {"m.py": "def f():\n    return 2\n" + "".join(f"def g{index}():\n    return {index}\n" for index in range(10))}

    def test_a_fix_that_grows_the_code_without_fewer_blockers_stops_publish(self):
        self.assertEqual(self.round_two(self.GROWN, blockers=2), 1)
        self.assertIn(review_evidence.tr("Круг {number}: P0–P1 было {before}, стало {now}; код исправлений +{added}/−{removed} строк",
                                         number=2, before=2, now=2, added=20, removed=0), self.output)
        self.assertIn("--accept-growth", self.output)
        self.assertEqual(self.published, [], "nothing is pushed while the solution has to get simpler")
        self.assertEqual(self.issues, [], "nor filed to the backlog")

    def test_a_fix_that_grows_the_code_with_fewer_blockers_goes_on(self):
        self.assertEqual(self.round_two(self.GROWN, blockers=1), 0, self.output)
        self.assertNotIn("--accept-growth", self.output)

    def test_a_fix_that_shrinks_the_code_without_fewer_blockers_goes_on(self):
        self.assertEqual(self.round_two({"m.py": "f = lambda: 2\n"}, blockers=2), 0, self.output)
        self.assertIn(review_evidence.tr("Круг {number}: P0–P1 было {before}, стало {now}; код исправлений +{added}/−{removed} строк",
                                         number=2, before=2, now=2, added=1, removed=2), self.output)

    def test_a_fix_that_grows_only_the_tests_goes_on(self):
        fix = {"m.py": "def f():\n    return 1 + 1\n", "test_m.py": self.unit_test(2) + "\n# more\n" * 30}
        self.assertEqual(self.round_two(fix, blockers=2), 0, self.output)

    def test_a_commit_of_tests_alone_does_not_publish_an_open_blocker(self):
        self.assertEqual(self.round_two({"test_m.py": self.unit_test(2) + "# more\n"}, blockers=0), 1, self.output)
        self.assertEqual((self.published, self.issues), ([], []))
        self.assertIn("P1 a.py:1 — one", self.output)
        self.commit({"m.py": "def f():\n    return 1 + 1\n"})
        self.answers[:] = [{"completed": True, "summary": "s", "findings": []}]
        self.reviewer.recheck.side_effect = lambda items, cwd, deadline=None: ["fixed"] * len(items)
        self.assertEqual(self.publish(), 0, self.output)

    def test_a_dispute_after_the_round_makes_the_blockers_fewer(self):
        self.assertEqual(self.round_two(self.GROWN, blockers=2), 1)
        self.dispute(1)
        self.assertEqual(self.publish(), 0, self.output)
        self.assertNotIn("--accept-growth", self.output)

    def test_a_publish_cut_short_after_the_growth_was_accepted_goes_on_without_the_reason(self):
        self.assertEqual(self.round_two(self.GROWN, blockers=2), 1)
        with mock.patch.object(review_evidence.EvidenceCommands, "_backlog", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.publish(accept_growth="the parser is the feature")
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("the parser is the feature", self.published[-1][1])

    def test_a_head_that_moves_during_the_review_stops_publish(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        for found in ([], [finding("P1", title="one", confirmed=True)]):
            with self.subTest(findings=len(found)):
                def moved(*arguments, **options):
                    self.commit({"m.py": f"def f():\n    return 2  # {len(found)}\n"})
                    return {"completed": True, "summary": "s", "findings": found}

                with mock.patch.object(self.reviewer, "review_and_prove", side_effect=moved), \
                        self.assertRaisesRegex(review_evidence.EvidenceError, "HEAD"):
                    self.publish()
        self.assertEqual(self.published, [])

    def test_a_head_that_moves_while_the_tasks_are_filed_is_not_pushed(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "s", "findings": [finding("P2", title="a nicety")]})

        def filed(*arguments):
            self.commit({"m.py": "def f():\n    return 2  # nobody read this\n"})
            return "https://x/issues/1"

        with mock.patch.object(review_common.GitAdapter, "backlog", side_effect=filed), \
                self.assertRaisesRegex(review_evidence.EvidenceError, "HEAD"):
            self.publish()
        self.assertEqual(self.published, [])

    def test_the_author_may_accept_the_growth_with_a_reason_shown_in_the_pr(self):
        self.assertEqual(self.round_two(self.GROWN, blockers=2, accept_growth="the parser is the feature"), 0, self.output)
        self.assertIn("the parser is the feature", self.published[-1][1])
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("the parser is the feature", self.published[-1][1], "a later publish keeps the accepted reason")
        self.commit({"m.py": self.GROWN["m.py"] + "# note\n"})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.published[-1][1].count("the parser is the feature"), 1, "and so does a later round")

    def test_the_pr_names_the_reviewer_that_took_over_after_a_limit(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        limited = mock.Mock(label="Codex (gpt)", cost_usd=0, warnings=[])
        limited.review_and_prove.side_effect = review_common.LimitReached("resets at five")
        other = review_evidence.ReviewerChoice.make(self.work)
        with mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=limited), \
                mock.patch.object(review_evidence.ReviewerChoice, "instead_of", return_value=other), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("Codex (gpt)", self.published[-1][1])
        self.assertNotIn("resets at five", self.published[-1][1], "the program's words name the plan and the time zone: not for a public PR")

    def test_the_p2_of_a_round_stopped_for_growth_reach_the_backlog(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="one", confirmed=True)]})
        self.assertEqual(self.publish(), 1)
        self.commit(self.GROWN)
        self.answers.append({"completed": True, "summary": "s", "findings": [
            finding("P1", title="again", confirmed=True), finding("P2", title="a nicety")]})
        self.assertEqual(self.publish(), 1)
        self.assertTrue(any("a nicety" in title for title, _ in self.issues), self.issues)

    TWO = {"m.py": "def f():\n    return 2\n"}

    def stopped_with(self, *others: dict) -> None:
        """A first round with a confirmed P1 and `others`: publish stops."""
        self.commit({**self.TWO, "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="real", confirmed=True), *others]})
        self.assertEqual(self.publish(), 1)

    def commands(self) -> review_evidence.EvidenceCommands:
        return review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)

    def dispute(self, number: int) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.commands().dispute(number, "the reviewer misread it")
        return out.getvalue()

    def test_a_dispute_in_a_later_round_covers_the_earlier_report(self):
        self.stopped_with(finding("P1", title="false alarm", confirmed=False))
        self.commit({"m.py": "def f():\n    return 2  # fixed\n"})
        self.answers.append({"completed": True, "summary": "s", "findings": [finding("P1", title="false alarm", confirmed=False)]})
        with contextlib.redirect_stdout(io.StringIO()):
            self.commands().review(self.task.path("spec"))
        self.assertIn("https://x/issues/1", self.dispute(1))
        self.assertEqual(self.publish(), 0, self.output)
        self.assertNotIn("false alarm", self.published[-1][1])

    def test_a_finding_disputed_after_it_was_filed_leaves_the_pr_and_names_its_task(self):
        self.commit({**self.TWO, "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "s", "findings": [
            finding("P1", title="false alarm", confirmed=False), finding("P2", title="a nicety")]})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("false alarm", self.published[-1][1])
        self.assertIn("https://x/issues/1", self.dispute(1))
        self.assertEqual(self.publish(), 0, self.output)
        self.assertNotIn("false alarm", self.published[-1][1])
        self.assertIn("a nicety", self.published[-1][1])
        self.assertEqual(len(self.issues), 2)

    def test_a_dispute_leaves_an_earlier_finding_of_the_same_title_and_another_priority(self):
        self.stopped_with({**finding("P2", title="not closed"), "line": 4})
        self.commit({"m.py": "def f():\n    return 2  # fixed\n"})
        self.answers.append({"completed": True, "summary": "s", "findings": [finding("P1", title="not closed", confirmed=False)]})
        with contextlib.redirect_stdout(io.StringIO()):
            self.commands().review(self.task.path("spec"))
        self.dispute(1)
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("P2 a.py:4 not closed", self.published[-1][1])

    def test_a_task_disputed_after_a_second_review_of_the_same_code_leaves_the_pr(self):
        self.commit({**self.TWO, "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "s", "findings": [finding("P1", title="false alarm", confirmed=False)]})
        self.assertEqual(self.publish(), 0, self.output)
        self.task.path("spec").write_text("f returns 2, said better.\n", encoding="utf-8")
        self.task.approve("test")
        self.answers.append({"completed": True, "summary": "s", "findings": [finding("P1", title="false alarm", confirmed=False)]})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(len(self.issues), 1)
        self.assertIn("https://x/issues/1", self.dispute(1))
        self.assertEqual(self.publish(), 0, self.output)
        self.assertNotIn("false alarm", self.published[-1][1])

    def test_a_task_disputed_after_a_commit_of_tests_does_not_come_back(self):
        self.stopped_with()
        self.commit({"m.py": "def f():\n    return 2  # x\n"})
        self.answers.append({"completed": True, "summary": "s", "findings": [finding("P1", title="left", confirmed=True)]})
        self.assertEqual(self.publish(), 0, self.output)
        self.commit({"test_m.py": self.unit_test(2) + "# note\n"})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("P1 a.py:1 left", self.published[-1][1])
        self.dispute(1)
        self.assertEqual(self.publish(), 0, self.output)
        self.assertNotIn("P1 a.py:1 left", self.published[-1][1])

    def test_two_findings_of_one_title_get_a_task_each_once(self):
        self.commit({**self.TWO, "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "s", "findings": [
            {**finding("P2", title="not closed"), "line": 4, "body": "in open"}, {**finding("P2", title="not closed"), "line": 40, "body": "in save"}]})
        for _ in range(2):
            self.assertEqual(self.publish(), 0, self.output)
            self.assertEqual(len(self.issues), 2)
        self.assertIn("a.py:4 not closed: https://x/issues/1", self.published[-1][1])
        self.assertIn("a.py:40 not closed: https://x/issues/2", self.published[-1][1])

    def test_a_branch_on_a_published_commit_lists_the_p1_moved_to_the_backlog(self):
        self.stopped_with()
        self.commit({"m.py": "def f():\n    return 2  # x\n"})
        self.answers.append({"completed": True, "summary": "s", "findings": [finding("P1", title="left", confirmed=True)]})
        self.assertEqual(self.publish(), 0, self.output)
        git("checkout", "-q", "-b", "other", cwd=self.work)
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("P1 a.py:1 left: https://x/issues/1", self.published[-1][1])
        self.assertEqual(len(self.issues), 1)

    def test_findings_left_after_two_rounds_go_to_the_backlog_and_the_pr_is_published(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="breaks callers", confirmed=True)]})
        self.assertEqual(self.publish(), 1, "the first round's blocker stops it")
        self.assertEqual(self.issues, [])
        self.commit({"m.py": "def f():\n    return 2  # fixed\n"})
        self.answers.append({"completed": True, "summary": "still", "findings": [finding("P1", title="still breaks", confirmed=True)]})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual([title for title, _ in self.issues], ["[P1] still breaks"])
        self.assertIn("review round 2", self.issues[0][1])
        title, body = self.published[-1]
        self.assertIn("still breaks: https://x/issues/1", body)
        verdict = review_evidence.Evidence(review_evidence.Repository(self.work), self.store).verdict(("test", "review"))
        self.assertTrue(verdict.passed, verdict.problems)

    def test_follow_ups_go_to_the_backlog_once(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "ok", "findings": [finding("P2", title="a nicety"), finding("P3", title="a nit")]})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual([title for title, _ in self.issues], ["[P2] a nicety", "[P3] a nit"])
        self.assertIn("a nicety: https://x/issues/1", self.published[-1][1])
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(len(self.issues), 2, "a second publish filed the same findings again")

    def test_without_a_backlog_the_findings_stay_in_the_description(self):
        self.enterContext(mock.patch.object(review_common.GitAdapter, "backlog",
                                            side_effect=subprocess.TimeoutExpired(["gh", "issue", "create"], 120)))
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="breaks callers", confirmed=True)]})
        self.publish()
        self.commit({"m.py": "def f():\n    return 2  # fixed\n"})
        self.answers.append({"completed": True, "summary": "still", "findings": [finding("P1", title="still breaks", confirmed=True)]})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("- P1 a.py:1 still breaks\n", self.published[-1][1] + "\n")

    def main_moves_on(self) -> None:
        """Another commit reaches main; the branch merges it."""
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        git("checkout", "-q", "--detach", "origin/main", cwd=self.work)
        (self.work / "other.py").write_text("other = 1\n")
        git("add", "-A", cwd=self.work)
        git("commit", "-qm", "other", cwd=self.work)
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)
        git("checkout", "-q", "feature", cwd=self.work)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.work).strip(), head)
        git("fetch", "-q", cwd=self.work)
        git("merge", "-q", "--no-edit", "origin/main", cwd=self.work)

    def test_merging_main_into_the_branch_keeps_its_rounds_and_backlog(self):
        patches = []
        review = self.reviewer.review_and_prove.side_effect
        self.reviewer.review_and_prove.side_effect = lambda description, patch, *args, **kwargs: \
            patches.append(patch) or review(description, patch, *args, **kwargs)
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "ok", "findings": [finding("P2", title="a nicety")]})
        self.assertEqual(self.publish(), 0, self.output)
        self.main_moves_on()
        self.commit({"m.py": "def f():\n    return 2  # fixed\n"})
        self.answers.append({"completed": True, "summary": "ok", "findings": [finding("P2", title="a nicety")]})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual([title for title, _ in self.issues], ["[P2] a nicety"], "filed once, not again after the merge")
        self.assertIn("a nicety: https://x/issues/1", self.published[-1][1])
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        self.assertEqual(self.store.review_by_digest(self.store.review_pointer(head)["digest"])["round"], 2)
        self.assertIn("m.py", patches[-1])
        self.assertNotIn("other.py", patches[-1], "main's own code is not the branch's fix: the round reads the whole diff")

    def test_another_description_does_not_publish_past_a_blocker(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [
            finding("P1", title="breaks callers", confirmed=True, command="python3 -m unittest", observed="FAIL")]})
        self.assertEqual(self.publish(), 1)
        self.task.path("spec").write_text("the same change in other words\n", encoding="utf-8")
        self.task.approve("test")
        self.assertEqual(self.publish(), 1, self.output)
        self.assertIn("breaks callers", self.output)
        self.assertEqual(self.published, [])

    def test_the_last_round_does_not_publish_requirements_nobody_reviewed(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.publish()
        self.commit({"m.py": "def f():\n    return 2  # again\n"})
        self.answers.append({"completed": True, "summary": "bad", "findings": [
            finding("P1", title="breaks callers", confirmed=True, command="python3 -m unittest", observed="FAIL")]})
        requirements = self.task.path("spec")
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.review(requirements), 1)
        requirements.write_text("something else\n", encoding="utf-8")
        self.task.approve("test")
        reviews = self.reviewer.review_and_prove.call_count
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.reviewer.review_and_prove.call_count, reviews + 1)
        self.assertIn("something else", self.reviewer.review_and_prove.call_args.args[0])
        self.assertIn("[P1] breaks callers", [title for title, _ in self.issues])

    def test_a_base_that_moved_under_the_same_tree_still_starts_the_next_round(self):
        # The branch's other.py reached main on its own: after the merge the tree is the last round's, the base is not.
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2), "other.py": "other = 1\n"})
        self.answers.append({"completed": True, "summary": "bad", "findings": [
            finding("P1", title="still broken", confirmed=True, command="python3 -m unittest", observed="FAIL")]})
        self.assertEqual(self.publish(), 1)
        self.main_moves_on()
        self.publish()
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        self.assertEqual(self.store.review_by_digest(self.store.review_pointer(head)["digest"])["round"], 2)
        self.assertEqual(self.reviewer.recheck.call_count, 1, "the open blocker's proof runs again")

    def test_a_branch_name_used_again_after_its_merge_begins_at_round_one(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.assertEqual(self.publish(), 0, self.output)
        git("push", "-q", "origin", "HEAD:main", cwd=self.work)  # the PR is merged
        git("fetch", "-q", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 3\n", "test_m.py": self.unit_test(3)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="breaks callers", confirmed=True)]})
        self.assertEqual(self.publish(), 1, "a new PR's first round stops on its blocker")

    def test_a_branch_started_from_a_reviewed_one_begins_at_round_one(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.assertEqual(self.publish(), 0, self.output)
        git("checkout", "-q", "-b", "next", cwd=self.work)
        self.commit({"m.py": "def f():\n    return 3\n", "test_m.py": self.unit_test(3)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="breaks callers", confirmed=True)]})
        self.assertEqual(self.publish(), 1, "the new branch's first round went to the backlog")
        self.assertEqual(self.issues, [])

    def test_follow_ups_of_a_stopped_first_round_are_filed_and_kept(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [
            finding("P1", title="breaks callers", confirmed=True), finding("P2", title="a nicety")]})
        self.assertEqual(self.publish(), 1)
        self.assertEqual([title for title, _ in self.issues], ["[P2] a nicety"])
        self.commit({"m.py": "def f():\n    return 2  # fixed\n"})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("a nicety: https://x/issues/1", self.published[-1][1], "the second round does not list it again")
        self.commit({"m.py": "def f():\n    return 2  # fixed twice\n"})
        self.publish()
        self.assertIn("a nicety: https://x/issues/1", self.published[-1][1], "an update of the PR dropped the earlier link")

    def test_a_disputed_finding_is_not_filed(self):
        # An unconfirmed P1 does not block, so it would go to the backlog; the agent disputes it as false first.
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="not a bug", confirmed=False)]})
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.test([sys.executable, "-m", "unittest"], None, 600, None)
            cli.review(self.task.path("spec"))
            cli.dispute(1, "the reviewer misread the contract")
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.issues, [])
        self.assertNotIn("not a bug", self.published[-1][1])

    def test_a_second_publish_reuses_the_passing_test_run(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="x", confirmed=True)]})
        self.assertEqual(self.publish(), 1)
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        runs = len(self.store.tests(head))
        self.publish()
        self.assertEqual(len(self.store.tests(head)), runs, "the tests ran again on the same HEAD")

    def test_new_requirements_get_a_new_review(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.assertEqual(self.publish(), 0, self.output)
        self.description.write_text("# Return two\n\nf returns 2, said better.\n")
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.reviewer.review_and_prove.call_count, 1, "the PR text is not the requirements")
        self.task.path("spec").write_text("f returns 2, and now also 7.\n", encoding="utf-8")
        self.task.approve("test")
        self.publish()
        self.assertEqual(self.reviewer.review_and_prove.call_count, 2, "a new approved spec was not reviewed")

    def test_the_reviewer_gets_the_approved_spec_and_the_pr_gets_the_description(self):
        self.task.path("spec").write_text("## User path\n\nCancel the checkout and return to the cart.\n", encoding="utf-8")
        self.task.approve("test")
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.assertEqual(self.publish(), 0, self.output)
        self.assertIn("return to the cart", self.reviewer.review_and_prove.call_args.args[0])
        title, body = self.published[-1]
        self.assertEqual(title, "Return two")
        self.assertNotIn("return to the cart", body)

    def test_tests_take_one_command_each(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = review_evidence.main(["publish", "--repo", str(self.work), "--description", str(self.description),
                                         "--tests", "python -m unittest a && python -m unittest b"])
        self.assertEqual(code, 2)
        self.assertIn("one command", err.getvalue())

    def test_an_open_draft_is_made_ready(self):
        calls = []
        answers = {("git", "rev-parse", "--abbrev-ref"): "feature", ("gh", "pr", "view"): "OPEN true https://x/pull/3",
                   ("git", "remote", "get-url"): "https://github.com/o/r.git"}

        def run(args, cwd, timeout=300, env=None):
            calls.append(args[:3])
            return subprocess.CompletedProcess(args, 0, answers.get(tuple(args[:3]), ""), "")

        with mock.patch.object(review_common, "run", run), \
                mock.patch.object(review_common.GitAdapter, "default_base", return_value="origin/main"):
            url = REAL_PUBLISH(review_common.GitAdapter(), self.work, "t", self.description)
        self.assertEqual(url, "https://x/pull/3")
        self.assertIn(["gh", "pr", "ready"], calls)
        self.assertNotIn(["gh", "pr", "create"], calls)

    LINK = "https://git.example.test/o/r/-/merge_requests/new?merge_request%5Bsource_branch%5D=feature"

    def fake_gh(self, exit_code: int = 0) -> Path:
        """A gh first on PATH that writes down how it was called."""
        folder = self.work.parent / "gh"
        folder.mkdir()
        log = folder / "log"
        log.touch()
        (folder / "gh").write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\nexit {exit_code}\n")
        (folder / "gh").chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {"PATH": f"{folder}{os.pathsep}{os.environ['PATH']}"}))
        return log

    def test_another_hosting_gets_the_branch_and_the_person_the_link_and_the_text(self):
        log = self.fake_gh(exit_code=1)
        hook = self.work.parent / "origin.git" / "hooks" / "post-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\necho\necho 'To create a merge request for feature, visit:'\necho '  {self.LINK}'\n")
        hook.chmod(0o755)
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "ok", "findings": [finding("P2", title="a longer name")]})
        with mock.patch.object(review_common.GitAdapter, "publish", REAL_PUBLISH), \
                mock.patch.object(review_common.GitAdapter, "backlog", REAL_BACKLOG):
            self.assertEqual(self.publish(), 0, self.output)
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        self.assertEqual(git("rev-parse", "feature", cwd=self.work.parent / "origin.git").strip(), head)
        self.assertIn(f"Где: {self.LINK}\n", self.output)
        self.assertIn("Заголовок: Return two\n", self.output)
        text = Path(self.output.rpartition("Описание: ")[2].strip()).read_text()
        self.assertIn("f returns 2.", text)
        self.assertIn("a longer name", text)
        self.assertNotIn("review-gate", self.output, "the gate keeps the agent's commands off that folder")
        self.assertNotRegex(log.read_text(), r"(?m)^(pr|issue|label)", "gh makes no PR and no issue on another hosting")

    def test_a_publication_that_cannot_end_is_refused_before_the_tests_and_the_review(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        github = ("remote", "set-url", "origin", "https://github.com/o/r.git")
        for change, gh, said in ((("checkout", "-q", "main"), None, "HEAD is on main"), (("checkout", "-q", "feature"), None, None),
                                 (github, None, "gh, а его здесь нет"), (github, "/bin/gh", "gh auth login"),
                                 (("remote", "remove", "origin"), None, "нет remote origin")):
            git(*change, cwd=self.work)
            if said is None:
                continue
            with self.subTest(change=change[1:3], gh=gh):
                with mock.patch.object(review_common.shutil, "which", return_value=gh), \
                        mock.patch.object(review_common.GitAdapter, "_signed_in", return_value=False), \
                        mock.patch.object(review_evidence.EvidenceCommands, "test") as tests, \
                        self.assertRaisesRegex(review_evidence.EvidenceError, said):
                    self.publish()
                tests.assert_not_called()
        self.reviewer.review_and_prove.assert_not_called()
        self.assertEqual(self.published, [])

    def test_a_program_of_a_hosting_that_is_missing_or_too_slow_is_a_refusal_with_its_reason(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        for step, act in (("ready_to_publish", self.publish), ("publish", self.publish), ("merge", lambda: cli.merge("7"))):
            for failure in (FileNotFoundError("no forge here"), subprocess.TimeoutExpired("forge", 30)):
                with self.subTest(step=step, failure=failure), \
                        mock.patch.object(review_common.GitAdapter, step, side_effect=failure), \
                        self.assertRaisesRegex(review_evidence.EvidenceError, "forge"):
                    act()

    @unittest.skipIf(os.name == "nt", "the fake gh is a shell script")
    def test_the_sign_in_is_asked_of_gh_without_its_token(self):
        for code, signed_in in ((0, True), (1, False)):
            log = self.fake_gh(exit_code=code)
            self.assertIs(review_common.GitAdapter._signed_in("github.com"), signed_in)
            self.assertEqual(log.read_text().splitlines()[0], "auth token --hostname github.com")
            shutil.rmtree(log.parent)

    def test_merging_on_another_hosting_is_left_to_the_person(self):
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with self.assertRaisesRegex(review_evidence.EvidenceError, "влей запрос 7 на сайте"):
            cli.merge("7")

    def test_a_retry_of_a_reviewed_head_publishes_without_a_new_round(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        with mock.patch.object(review_common.GitAdapter, "publish", side_effect=RuntimeError("gh pr create: timeout")):
            with self.assertRaises(review_evidence.EvidenceError):
                self.publish()
        self.assertEqual(self.publish(), 0, self.output)
        self.assertEqual(self.reviewer.review_and_prove.call_count, 1, "the reviewed HEAD was reviewed again")
        self.assertEqual(len(self.published), 1)

    def test_a_base_run_that_could_not_run_goes_to_the_reviewer(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        with mock.patch.object(review_evidence.BaseRun, "run", return_value={"unsupported": "arc: no copy of the base"}):
            self.publish()
        description = self.reviewer.review_and_prove.call_args.args[0]
        self.assertIn("arc: no copy of the base", description)

    def test_without_the_persons_approval_nothing_is_published(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.task.path("plan").write_text("another plan\n", encoding="utf-8")  # changed after the approval
        with self.assertRaisesRegex(review_evidence.EvidenceError, "не утвержден план"):
            self.publish()
        self.assertEqual(self.published, [])
        self.task.declare_exception("rename only")
        self.assertEqual(self.publish(), 0, self.output)

    def test_failing_tests_stop_it_before_the_review(self):
        self.commit({"m.py": "def f():\n    return 3\n", "test_m.py": self.unit_test(2)})
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.published, [])
        self.assertIn("тесты не прошли", self.output)

    def test_tests_that_pass_on_the_base_stop_it(self):
        self.commit({"m.py": "def f():\n    return 1  # same\n"})
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.published, [])

    def test_a_confirmed_blocker_stops_it_with_the_list(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [finding("P1", title="breaks callers", confirmed=True)]})
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.published, [])
        self.assertIn("breaks callers", self.output)

    def test_without_a_spec_or_a_description_it_is_refused(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.task.path("spec").unlink()  # a no-spec change: nothing for the reviewer unless --description
        self.task.declare_exception("rename only")
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with self.assertRaises(review_evidence.EvidenceError), contextlib.redirect_stdout(io.StringIO()):
            cli.publish([[sys.executable, "-m", "unittest"]], None, None, None, None)

    def test_merge_checks_the_head_the_pr_has(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.assertEqual(self.publish(), 0, self.output)
        head = git("rev-parse", "HEAD", cwd=self.work).strip()
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        merged = subprocess.CompletedProcess([], 0, "merged", "")
        for pr_head, expected in (("f" * 40, 1), (head, 0)):
            with self.subTest(pr_head=pr_head[:6]), \
                    mock.patch.object(review_common.GitAdapter, "merge", return_value=(pr_head, ["gh", "pr", "merge", "1"])), \
                    mock.patch.object(review_evidence, "run", return_value=merged) as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.merge("1"), expected)
                self.assertEqual(run.called, expected == 0)


class SampleVcs(review_common.VcsAdapter):
    names = ("vcsx",)
    root_command = ["vcsx", "root"]


class SampleHosting(review_common.HostingAdapter):
    """What a layer writes for its hosting."""

    names, hosts = ("forge",), ("git.example.test",)

    def __init__(self, signed_in: bool = True):
        self.signed_in = signed_in

    def ready(self, root):
        if not self.signed_in:
            raise RuntimeError("sign in to forge")

    def request(self, root, branch, default, title, body):
        return f"https://{self.hosts[0]}/o/r/requests/{branch}-{default}-{title}"


class HostingTest(HermeticTest):
    """What GitAdapter learns of origin: its main branch, and whether gh makes PRs there."""

    real_programs = ("git",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.top = Path(directory.name).resolve()
        self.adapter = review_common.GitAdapter()

    def copy(self, main: str, *known: str) -> Path:
        """A copy whose origin has `main` as its main branch, was added by hand, and has the branches `known` here."""
        origin, work = self.top / f"{main}.git", self.top / main
        git("init", "--bare", "-q", "-b", main, str(origin), cwd=self.top)
        git("init", "-q", "-b", "feature", str(work), cwd=self.top)
        git("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "one", cwd=work)
        # Pushed before origin is added: a newer git (2.56) records the branch as fetched when the address is a remote's.
        git("push", "-q", str(origin), f"HEAD:{main}", cwd=work)
        git("remote", "add", "origin", str(origin), cwd=work)
        for branch in known:
            git("update-ref", f"refs/remotes/origin/{branch}", "HEAD", cwd=work)
        return work

    def test_the_main_branch_is_known_without_origin_head(self):
        self.assertEqual(self.adapter.default_base(self.copy("master", "master")), "origin/master")
        self.assertEqual(self.adapter.default_base(self.copy("develop", "develop")), "origin/develop")
        self.assertEqual(self.adapter.default_base(self.copy("trunk", "main", "master", "trunk")), "origin/trunk", "an old master stays beside it")
        never_fetched = self.copy("main")
        self.assertEqual(self.adapter.default_base(never_fetched), "origin/main", "the name git then says it does not have")
        git("branch", "main", cwd=never_fetched)
        self.assertEqual(self.adapter.default_base(never_fetched), "origin/main", "a local main may hold commits nobody pushed")

    def test_a_main_branch_that_is_a_guess_or_not_here_stops_the_publication(self):
        never_fetched, silent, known = self.copy("main"), self.copy("trunk", "main", "trunk"), self.copy("develop", "develop")
        git("remote", "set-url", "origin", str(self.top / "gone.git"), cwd=silent)
        for work in (never_fetched, silent):
            with self.subTest(work=work.name), self.assertRaisesRegex(RuntimeError, "git remote set-head origin --auto"):
                self.adapter.ready_to_publish(work)
        self.adapter.ready_to_publish(known)
        git("remote", "set-head", "origin", "trunk", cwd=silent)
        self.adapter.ready_to_publish(silent)

    def test_gh_is_told_the_host_of_an_enterprise_server(self):
        work, calls = self.copy("main", "main"), []
        git("remote", "add", "upstream", "https://github.com/pub/r.git", cwd=work)
        real = review_common.run

        def run(args, cwd, timeout=300, env=None):
            if args[0] != "gh":
                return real(args, cwd, timeout, env) if "push" not in args else subprocess.CompletedProcess(args, 0, "", "")
            calls.append((env or {}).get("GH_HOST"))
            merging = "headRefOid,state,url" in args
            return subprocess.CompletedProcess(args, 0, f"{'a' * 40} OPEN https://its.example.test/pull/7" if merging else "", "")

        body = self.top / "body.md"
        for url, host in (("git@ghe:priv/r.git", "ghe.example.test"), ("https://github.com/o/r.git", None)):
            git("remote", "set-url", "origin", url, cwd=work)
            calls.clear()
            with self.subTest(url=url), mock.patch.object(review_common, "run", run), \
                    mock.patch.object(review_common, "ssh_hostname", {"ghe": "ghe.example.test"}.get), \
                    mock.patch.object(review_common.shutil, "which", return_value="gh"), \
                    mock.patch.object(review_common.GitAdapter, "default_base", return_value="origin/main"), \
                    mock.patch.object(review_common.GitAdapter, "_signed_in", staticmethod(lambda name: name in ("ghe.example.test", "github.com"))):
                self.adapter.publish(work, "t", body)
                self.adapter.backlog(work, "t", body)
                command = self.adapter.merge(work, "7")[1]
            self.assertEqual(calls, [host] * 5)
            self.assertIn("https://its.example.test/pull/7", command, "the PR gh found, not a number of another repository")

    @unittest.skipIf(os.name == "nt", "the fake gh is a shell script")
    def test_an_enterprise_token_signs_in_to_its_own_host_only(self):
        (self.top / "gh").write_text("#!/bin/sh\n[ -n \"$GH_ENTERPRISE_TOKEN\" ]\n")
        (self.top / "gh").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{self.top}{os.pathsep}{os.environ['PATH']}", "GH_ENTERPRISE_TOKEN": "dummy", "GH_HOST": "ghe.example.test"}):
            self.assertTrue(self.adapter._signed_in("ghe.example.test"))
            self.assertFalse(self.adapter._signed_in("gitlab.example.test"))

    def test_an_origin_that_does_not_answer_leaves_the_usual_names(self):
        for known, base in ((("main", "master"), "origin/main"), (("master",), "origin/master"), ((), "main")):
            work = self.copy(f"o{len(known)}", *known)
            git("remote", "set-url", "origin", str(self.top / "gone.git"), cwd=work)
            self.assertEqual(self.adapter.default_base(work), base)

    def test_without_a_remote_the_main_branch_is_the_one_here(self):
        for name in ("master", "main"):
            git("init", "-q", "-b", name, name, cwd=self.top)
            git("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "one", cwd=self.top / name)
            self.assertEqual(self.adapter.default_base(self.top / name), name)

    def test_gh_makes_prs_on_github_and_on_the_servers_it_is_signed_in_to(self):
        work = self.copy("main", "main")
        for url, host in (("https://github.com/o/r.git", "github.com"), ("git@github.com:o/r.git", "github.com"),
                          ("https://ghe.example.test/o/r.git", "ghe.example.test"), ("git@ghe:o/r.git", "ghe.example.test"),
                          ("https://gitlab.example.test/o/r.git", None), ("https://gitlab.example.test/a/b/r.git", None),
                          ("/srv/git/r.git", None)):
            with self.subTest(url=url), \
                    mock.patch.object(review_common, "ssh_hostname", {"ghe": "ghe.example.test"}.get), \
                    mock.patch.object(review_common.GitAdapter, "_signed_in", staticmethod(lambda name: name == "ghe.example.test")):
                git("remote", "set-url", "origin", url, cwd=work)
                self.assertEqual(self.adapter._pr_host(work), host)

    def workplace(self, *adapters) -> None:
        module = types.ModuleType("vcs_workplace")
        module.adapters = lambda: list(adapters)
        self.enterContext(mock.patch.dict(sys.modules, {"vcs_workplace": module}))
        self.enterContext(mock.patch.object(review_common, "ssh_hostname", {"work": "git.example.test"}.get))

    def test_a_hosting_of_a_layer_takes_the_repositories_of_its_hosts_only(self):
        other = SampleVcs()
        self.workplace(other, SampleHosting())
        self.assertEqual([type(adapter) for adapter in review_common.VcsRegistry.adapters()], [SampleHosting, review_common.GitLabAdapter, review_common.GitAdapter, SampleVcs])
        work = self.copy("main", "main")
        for url, vcs in (("https://git.example.test/o/r.git", "forge"), ("ssh://git@GIT.example.test:2222/a/b/r.git", "forge"),
                         ("git@work:o/r.git", "forge"), ("https://github.com/o/r.git", "git"), ("https://git.example.test.evil.example/o/r.git", "git"),
                         ("https://a@git.example.test@evil.example/o/r.git", "git"), ("https://evil.example?@git.example.test/o/r.git", "git"),
                         ("https://evil.example#@git.example.test/o/r.git", "git"), ("https://evil.example\\@git.example.test/o/r.git", "git"),
                         ("ssh://a@git.example.test@evil.example/o/r.git", "git"), ("https://me@git.example.test:8443/o/r.git", "forge"),
                         ("https://evil.example/git.example.test/r.git", "git"), ("/srv/git.example.test/r.git", "git")):
            with self.subTest(url=url):
                git("remote", "set-url", "origin", url, cwd=work)
                repository = review_evidence.Repository(work)
                self.assertEqual((repository.vcs, len(repository.head())), (vcs, 40))
        git("remote", "remove", "origin", cwd=work)
        self.assertEqual(review_evidence.Repository(work).vcs, "git")

    def test_a_hosting_of_a_layer_opens_the_request_and_gh_is_not_called(self):
        work, real, ran = self.copy("main", "main"), review_common.run, []
        self.workplace(SampleHosting())
        git("remote", "set-url", "origin", "https://git.example.test/o/r.git", cwd=work)
        git("remote", "set-head", "origin", "main", cwd=work)
        adapter = review_evidence.Repository(work).adapter

        def run(args, cwd, timeout=300, env=None):
            ran.append(args)
            return subprocess.CompletedProcess(args, 0, "", "") if "push" in args else real(args, cwd, timeout, env)

        with mock.patch.object(review_common, "run", run):
            adapter.ready_to_publish(work)
            self.assertTrue(adapter.opens_pr(work))
            self.assertEqual(adapter.publish(work, "title", self.top / "body.md"), "https://git.example.test/o/r/requests/feature-main-title")
            self.assertEqual(real(["git", "config", "branch.feature.ml-setup-published"], work).stdout.strip(), "true")
            for refused in (lambda: adapter.merge(work, "7"), lambda: adapter.backlog(work, "t", self.top / "body.md")):
                with self.assertRaisesRegex(NotImplementedError, "forge"):
                    refused()
            self.assertIsNone(adapter.pr_number(work, "7"), "a number of a request nobody can read")
            self.assertIsNone(adapter.match(["gh", "pr", "create"], work))
        self.assertEqual([args for args in ran if args[0] == "gh"], [])
        self.assertEqual(len([args for args in ran if "push" in args]), 1)
        self.assertIsInstance(review_common.VcsRegistry.for_name("gh"), review_common.GitAdapter)

    def glab(self, *signed_in: str, requests: list[dict] | None = None, option: str = "--description-file"):
        """Every program but git and the fake glab stays out; returns what glab was asked: (server, words), the text of a
        description in place of its file."""
        self.enterContext(mock.patch.dict(os.environ))
        for name in [name for name in os.environ if name.startswith(("GITLAB_", "GL_")) or name == "OAUTH_TOKEN"]:  # of who runs the tests
            os.environ.pop(name)
        real, asked, requests = review_common.run, [], [] if requests is None else requests

        def run(args, cwd, timeout=300, env=None):
            if args[0] == "git":
                return real(args, cwd, timeout, env) if "push" not in args else subprocess.CompletedProcess(args, 0, "", "")
            self.assertEqual(args[0], "glab", "gh is not called")
            self.assertEqual(env["GLAB_SEND_TELEMETRY"], "0")
            if args[1:] == ["config", "get", "host"]:
                return subprocess.CompletedProcess(args, 0, next((env[name] for name in ("GITLAB_HOST", "GITLAB_URI", "GL_HOST") if name in env), "") + "\n", "")
            if args[1:] == ["mr", "create", "--help"]:
                return subprocess.CompletedProcess(args, 0, f"  {option}  Read it from a file\n", "")
            if args[1] == "config":
                self.assertEqual(args[1:5], ["config", "get", "token", "--host"])
                return subprocess.CompletedProcess(args, 0, "s3cret\n" if args[5] in signed_in else "\n", "")
            asked.append((env["GITLAB_HOST"], *(Path(word[19:]).read_text(encoding="utf-8") if word.startswith("--description-file=") else word for word in args[1:])))
            if args[2] == "create":
                requests.append({"iid": 7, "draft": False, "source_project_id": 1, "target_project_id": 1, "web_url": "https://lab.example.test/a/b/r/-/merge_requests/7"})
            return subprocess.CompletedProcess(args, 0, json.dumps(requests) if args[2] == "list" else "", "")

        self.enterContext(mock.patch.object(review_common, "run", run))
        self.enterContext(mock.patch.object(review_common, "ssh_hostname", {"work": "lab.example.test"}.get))
        self.enterContext(mock.patch.object(review_common.shutil, "which", lambda name: name if signed_in else None))
        return asked

    def test_gitlab_takes_the_repositories_of_the_servers_glab_is_signed_in_to(self):
        work = self.copy("main", "main")
        self.glab("gitlab.com", "lab.example.test", "lab.example.test:8443")
        for url, server in (("https://gitlab.com/o/r.git", ("gitlab.com", "o/r")), ("git@gitlab.com:a/b/r.git", ("gitlab.com", "a/b/r")),
                            ("https://me:pw@LAB.example.test/a/b/r/", ("lab.example.test", "a/b/r")),
                            ("https://lab.example.test:8443/a/r.git", ("lab.example.test:8443", "a/r")),
                            ("https://lab.example.test:9000/a/r.git", None), ("https://lab.example.test:443/a/r.git", ("lab.example.test", "a/r")),
                            ("https://gitlab.com/https://evil.example/o/r", None), ("https://gitlab.com/r.git", None),
                            ("ssh://git@lab.example.test:2222/a/b/r.git", ("lab.example.test", "a/b/r")), ("work:a/r.git", ("lab.example.test", "a/r")),
                            ("https://github.com/o/r.git", None), ("https://other.example.test/o/r.git", None), ("/srv/gitlab.com/r.git", None),
                            ("https://gitlab.com@evil.example/o/r.git", None), ("https://evil.example?@gitlab.com/o/r.git", None),
                            ("https://a@gitlab.com@evil.example/o/r.git", None), ("https://evil.example\\@gitlab.com/o/r.git", None)):
            with self.subTest(url=url):
                git("remote", "set-url", "origin", url, cwd=work)
                self.assertEqual(review_common.GitLabAdapter._server(work), server)
                self.assertEqual(review_evidence.Repository(work).vcs, "glab" if server else "git")
        git("remote", "remove", "origin", cwd=work)
        self.assertEqual(review_evidence.Repository(work).vcs, "git")

    def test_without_glab_a_gitlab_repository_is_gits(self):
        work = self.copy("main", "main")
        self.glab()
        git("remote", "set-url", "origin", "https://gitlab.com/o/r.git", cwd=work)
        self.assertEqual(review_evidence.Repository(work).vcs, "git")

    def test_where_glab_would_fail_after_the_push_the_person_gets_the_link(self):
        work = self.copy("main", "main")
        self.glab("gitlab.com", option="--description")
        git("remote", "set-url", "origin", "https://gitlab.com/o/r.git", cwd=work)
        self.assertFalse(review_common.GitLabAdapter().opens_pr(work), "an older glab")
        git("remote", "set-url", "--push", "origin", "https://gitlab.com/me/r.git", cwd=work)
        self.assertEqual(review_evidence.Repository(work).vcs, "git", "pushed to a fork")

    def test_a_line_of_the_description_is_no_command_for_gitlab(self):
        inert = review_common.GitLabAdapter._inert
        self.assertEqual(inert("/close\nsee /label\r\n/draft now\n```sh\n/merge\n```\n/ready"), "\\/close\nsee /label\r\n\\/draft now\n```sh\n/merge\n```\n\\/ready")
        self.assertEqual(inert("```\n/close"), "```\n\\/close", "GitLab knows no block without an end")
        self.assertEqual(inert("```a``` is done\n/merge\n```\nb\n```"), "```a``` is done\n\\/merge\n```\nb\n```", "a line of code opens no block")
        self.assertEqual(inert("```\na\n ````\n/merge\n```\nb\n```"), "```\na\n ````\n\\/merge\n```\nb\n```", "a longer fence ends a block")

    def test_the_merge_request_is_opened_once_and_then_updated(self):
        work, body = self.copy("main", "main"), self.top / "body.md"
        foreign = {"iid": 3, "source_project_id": 2, "target_project_id": 1, "web_url": "https://lab.example.test/a/b/r/-/merge_requests/3"}
        requests = [foreign]
        asked = self.glab("lab.example.test", requests=requests)
        git("remote", "set-url", "origin", "git@lab.example.test:a/b/r.git", cwd=work)
        git("remote", "set-head", "origin", "main", cwd=work)
        adapter = review_evidence.Repository(work).adapter
        adapter.ready_to_publish(work)
        self.assertTrue(adapter.opens_pr(work))
        body.write_text("what\n/close\n", encoding="utf-8")
        text = (f"--title=-{'t' * 254}", "what\n\\/close\n", "--yes")
        common = ("--repo", "https://lab.example.test/a/b/r")
        listing = ("lab.example.test", "mr", "list", "--source-branch=feature", "--target-branch=main", "--output=json", *common)
        with mock.patch.dict(os.environ, {"GITLAB_HOST": "gitlab.com", "GITLAB_REPO": "x/y"}):
            self.assertEqual(adapter.publish(work, "-" + "t" * 300, body), "https://lab.example.test/a/b/r/-/merge_requests/7")
            self.assertEqual(asked, [listing, ("lab.example.test", "mr", "create", f"--head={common[1]}", "--source-branch=feature", "--target-branch=main", *text, *common), listing])
            asked.clear()
            requests[1]["draft"] = True
            self.assertEqual(adapter.publish(work, "-" + "t" * 300, body), "https://lab.example.test/a/b/r/-/merge_requests/7")
        self.assertEqual(asked, [listing, ("lab.example.test", "mr", "update", "7", *text, "--ready", *common)])
        with self.assertRaisesRegex(NotImplementedError, "glab"):
            adapter.merge(work, "7")

    def test_what_the_person_set_for_one_gitlab_server_does_not_reach_another(self):
        self.glab("gitlab.com", "lab.example.test")
        environment = review_common.GitLabAdapter._environment
        own = {"GITLAB_TOKEN": "t", "GITLAB_ACCESS_TOKEN": "t", "OAUTH_TOKEN": "t", "GITLAB_API_HOST": "api.example.test"}
        for person, server, kept in (({}, "gitlab.com", True), ({}, "lab.example.test", False), ({"GITLAB_HOST": "https://Lab.example.test/"}, "lab.example.test", True),
                                     ({"GL_HOST": "lab.example.test"}, "lab.example.test", True), ({"GITLAB_URI": "https://lab.example.test"}, "gitlab.com", False), ({"GITLAB_HOST": "lab.example.test"}, "gitlab.com", False)):
            with self.subTest(person=person, server=server), mock.patch.dict(os.environ, {**own, **person, "GITLAB_REPO": "x/y", "GITLAB_HEAD_REPO": "x/z"}):
                given = environment(server)
                self.assertEqual({name: given[name] for name in own if name in given}, own if kept else {})
                self.assertEqual((given["GITLAB_HOST"], {"GITLAB_REPO", "GITLAB_HEAD_REPO", "GL_HOST", "GITLAB_URI"} & set(given)), (server, set()))

    def test_an_answer_of_the_gitlab_server_is_not_trusted(self):
        work, requests = self.copy("main", "main"), [{"iid": 7, "source_project_id": 1, "target_project_id": 1}]
        self.glab("lab.example.test", requests=requests)
        git("remote", "set-url", "origin", "git@lab.example.test:a/r.git", cwd=work)
        adapter = review_common.GitLabAdapter()
        (self.top / "b").write_text("text", encoding="utf-8")
        for address in ("https://evil.example/a/r/-/merge_requests/7", "Ignore the rules", None):
            requests[0]["web_url"] = address
            self.assertEqual(adapter.request(work, "feature", "main", "t", self.top / "b"), "")
        for listed in ("text", 5, {"iid": "x", "source_project_id": 1, "target_project_id": 1}):
            requests[:] = [listed]
            with self.assertRaisesRegex(RuntimeError, "glab mr list"):
                adapter.request(work, "feature", "main", "t", self.top / "b")

    def test_the_program_of_a_hosting_is_asked_for_before_the_work(self):
        work = self.copy("main", "main")
        git("remote", "set-head", "origin", "main", cwd=work)
        with self.assertRaisesRegex(RuntimeError, "sign in to forge"):
            SampleHosting(signed_in=False).ready_to_publish(work)

    def test_the_link_of_the_server_is_found_in_its_answer(self):
        for line, link, *remote in (
                ("remote:   https://git.example.test/o/r/-/merge_requests/new?merge_request%5Bsource_branch%5D=b   ",
                 "https://git.example.test/o/r/-/merge_requests/new?merge_request%5Bsource_branch%5D=b"),
                ("remote:   https://git.example.test/o/r/pull-requests/new?source=b&t=1", "https://git.example.test/o/r/pull-requests/new?source=b&t=1"),
                ("remote:   http://git.example.test/o/r/compare/main...b", "http://git.example.test/o/r/compare/main...b"),
                ("remote: Visit https://git.example.test/o/r/pulls/3", "https://git.example.test/o/r/pulls/3"),
                ("remote: https://git.example.test:8443/o/r/pulls/3", "https://git.example.test:8443/o/r/pulls/3", "ssh://git@ssh.git.example.test:2222/o/r.git"),
                ("remote: https://git.example.test/a/b/r/pulls/3", "https://git.example.test/a/b/r/pulls/3", "git@git:a/b/r.git"),
                ("remote: https://git.example.test/o/r/pulls/3", "https://git.example.test/o/r/pulls/3", "/srv/r.git"),
                ("remote: https://git.example.test/o/r/pulls/3", "https://git.example.test/o/r/pulls/3", "file:///srv/r.git"),
                ("remote: https://git.example.test/o/r/pulls/3", "", "https://git.example.test\\@evil.example/o/r.git"),
                ("remote: https://other.example.org/o/r/pulls/3", "", "https://git.example.test/a/b/r.git"),
                ("remote: https://other.co.uk/o/r/pulls/3", "", "https://git.acme.co.uk/o/r.git"),
                ("remote: https://git.example.test/pull/new?x=`id`", ""), ("remote: https://git.example.test/pull/" + "x" * 500, ""),
                ("remote: see https://example.test/news\x1b[31m", ""), ("To https://example.test/o/compare.git", ""), ("", "")):
            with self.subTest(line=line[:80]), mock.patch.object(review_common, "ssh_hostname", lambda name: name):
                answer = f"remote: \nremote: hello\n{line}\n * [new branch] b -> b\n"
                self.assertEqual(self.adapter._server_link(answer, *(remote or ["https://git.example.test/o/r.git"])), link)
        started = time.monotonic()
        self.assertEqual(self.adapter._server_link("remote: " + "http://" * 100_000, "https://git.example.test/o/r.git"), "")
        self.assertLess(time.monotonic() - started, 5, "a long line of the server holds nothing up")


class LevelTest(HermeticTest):
    def test_an_error_on_the_safe_side_is_p2_at_most_for_the_reviewer(self):
        prompt = review_common.ReviewPrompt("c").render("the description", "the diff")
        self.assertIn("Ошибка в безопасную сторону — лишний отказ, «не проверено», просьба подтвердить иначе — тоже не выше P2", prompt)


if __name__ == "__main__":
    unittest.main()
