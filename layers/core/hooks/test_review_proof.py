"""Findings confirmed by a run: what blocks, how a proof is checked, where reproductions run."""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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
        (self.repo / "pkg" / "a.py").write_text("committed\n")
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
                          review_by_digest=lambda digest: {"reviewer": "R", "findings": findings, "disputes": {}, "files": []})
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

    def test_a_change_with_a_test_that_fails_on_the_base_passes(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        verdict = self.run_tests()
        self.assertEqual(verdict.problems, [])

    def test_a_change_whose_tests_also_pass_on_the_base_is_stopped(self):
        self.commit({"m.py": "def f():\n    return 2 - 1\n"})
        verdict = self.run_tests()
        self.assertTrue(any("проходят и на базе" in problem for problem in verdict.problems), verdict.problems)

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
        self.commit({"m.py": "def f():\n    return 2 - 1\n"})
        verdict = self.run_tests()
        self.assertEqual(verdict.problems, [])
        self.assertTrue(any("невозможна" in warning for warning in verdict.warnings), verdict.warnings)
        receipt = self.store.tests(review_evidence.Repository(self.work).head())[-1]
        self.assertNotEqual(receipt["base_run"]["control_exit"], 0)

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
        self.writes = []  # files the reviewer of each round writes in its copy, as a reproduction script would be
        self.seen_in_copy = []

        def review_and_prove(description, patch, cwd, scratch=None, carried=(), deadline=None):
            self.deadlines.append(deadline)
            self.calls.append((description, patch))
            self.carried.append(list(carried))
            self.seen_in_copy.append(sorted(path.name for path in Path(cwd).iterdir()))
            for name, content in (self.writes.pop(0) if self.writes else {}).items():
                (Path(cwd) / name).write_text(content)
            answer = self.answers.pop(0) if self.answers else {"completed": True, "summary": "ok", "findings": []}
            review_common.carry(answer["findings"], carried)  # as the reviewers do after their own findings
            return answer

        def recheck(items, cwd, deadline=None):
            self.rechecked.append([(item["title"], item["proof"]["command"], sorted(path.name for path in Path(cwd).iterdir()))
                                   for item in items])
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
        self.assertEqual([title for title, _, _ in self.rechecked[0]], ["a blocker"])

    def blocker_of_round_one(self, status: str, **proof) -> None:
        self.commit("b.py", "first = 1\n")
        self.writes.append({"repro.py": "print('boom')\n"})
        self.answers.append({"summary": "s", "findings": [
            finding("P1", title="a blocker", confirmed=True, command=proof.get("command", "python3 repro.py"), observed="boom"),
            finding("P2", title="a nicety")]})
        self.review()
        self.commit("c.py", "second = 2\n")
        self.rechecks.append([status])
        self.review()

    def test_a_fixed_blocker_is_not_shown_to_the_next_reviewer(self):
        self.blocker_of_round_one("fixed")
        description = self.calls[1][0]
        self.assertNotIn("a blocker", description)
        self.assertIn("- P2 a.py a nicety", description, "what is open is named, once, by its title")
        self.assertEqual(self.receipt()["findings"], [])
        self.assertEqual([(entry["title"], entry["how"], entry["since"]) for entry in self.receipt()["resolved"]],
                         [("a blocker", "rerun", 1)])
        self.assertIn("a blocker", self.output)
        self.assertIn(review_evidence.tr("доказательство больше не срабатывает"), self.output)

    def test_the_proof_script_of_a_round_comes_back_for_the_rerun_and_leaves_before_the_review(self):
        self.blocker_of_round_one("open")
        [(title, command, in_copy)] = self.rechecked[0]
        self.assertEqual(title, "a blocker")
        self.assertRegex(command, r"^cd .+ && python3 repro\.py$", "it runs from the folder it ran in")
        self.assertIn("repro.py", in_copy, "the script was kept after round 1 and put back for the rerun")
        self.assertNotIn("repro.py", self.seen_in_copy[1], "the reviewer of round 2 does not get it")

    def test_a_blocker_still_shown_by_its_proof_stays_confirmed_with_its_round(self):
        self.blocker_of_round_one("open")
        [carried] = self.receipt()["findings"]
        self.assertEqual((carried["title"], carried["since"], carried["confirmed"]), ("a blocker", 1, True))
        self.assertTrue(blocks(carried))
        self.assertIn(review_evidence.tr("воспроизводится с круга {round}", round=1), self.output)
        self.assertIn("- P1 a.py a blocker", self.calls[1][0], "known and open: named by its title")
        self.assertNotIn("print('boom')", self.calls[1][0])

    def test_what_is_known_open_is_not_forgotten_by_a_third_round(self):
        self.blocker_of_round_one("fixed")
        self.commit("d.py", "third = 3\n")
        self.review()
        self.assertIn("- P2 a.py a nicety", self.calls[2][0], "the first round's P2 is still known in the third")
        self.assertNotIn("a blocker", self.calls[2][0])

    def test_a_blocker_whose_proof_does_not_run_stays_blocking_and_asks_for_a_test(self):
        self.blocker_of_round_one("unknown")
        [carried] = self.receipt()["findings"]
        self.assertTrue(carried["proof_unchecked"])
        self.assertTrue(blocks(carried))
        self.assertEqual(carried["title"], "a blocker", "the title stays: the backlog names it the same")
        self.assertIn("review_evidence.py fixed", self.output)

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
        self.assertTrue(all(call[2] == review_common.CLAUDE_SANDBOX for call in calls))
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
        self.assertTrue(item["proof_unchecked"])
        self.assertTrue(blocks(item))
        self.assertIn("fixed", review_common.proof_label(item))

    def test_a_blocker_reported_again_is_not_doubled(self):
        again = finding("P1", title="still there?")
        answer = self.answer_with({"completed": True, "summary": "s", "findings": [again]})
        self.assertEqual(len(answer["findings"]), 1)

    def test_an_answer_without_fixed_is_accepted_by_the_schema(self):
        schema = json.loads(review_common.SCHEMA.read_text(encoding="utf-8"))
        self.assertNotIn("fixed", schema["properties"])
        self.assertNotIn("fixed", schema["required"])


class ProofRecheckTest(HermeticTest):
    """The proof of an earlier finding, run again on the new code: still shows the defect, fixed, or could not run."""

    def statuses(self, results, items=None, error=None):
        def rerun(prompt, schema):
            if error:
                raise error
            return {"results": results}
        items = items or [finding("P1", command=f"python3 r{index}.py", observed="boom") for index in range(len(results) or 1)]
        check = review_common.ProofCheck(rerun)
        return check.recheck(items), check

    def test_the_three_outcomes(self):
        statuses, _ = self.statuses([
            {"index": 1, "exit_code": 1, "output": "Traceback ... boom"},
            {"index": 2, "exit_code": 0, "output": "all good"},
            {"index": 3, "exit_code": 1, "output": "AssertionError: 2 != 3"},
            {"index": 4, "exit_code": 127, "output": "sh: r3.py: command not found"},
            {"index": 5, "exit_code": 2, "output": "python3: can't open file 'r4.py': [Errno 2] No such file or directory"},
        ])
        self.assertEqual(statuses, ["open", "fixed", "fixed", "unknown", "unknown"])

    def test_a_timeout_or_a_cut_output_does_not_show_a_fix(self):
        statuses, _ = self.statuses([
            {"index": 1, "exit_code": 124, "output": "timed out"},
            {"index": 2, "exit_code": 0, "output": "x" * review_common.ProofCheck.CUT},
            {"index": 3, "exit_code": 1, "output": "boom" + "x" * review_common.ProofCheck.CUT},
        ])
        self.assertEqual(statuses, ["unknown", "unknown", "open"])

    def test_a_failed_rerun_proves_nothing(self):
        statuses, check = self.statuses([], items=[finding("P1", command="python3 r.py", observed="boom")], error=RuntimeError("down"))
        self.assertEqual(statuses, ["unknown"])
        self.assertTrue(check.problem)

    def test_a_proof_that_prints_its_quote_or_has_none_is_not_run(self):
        items = [finding("P1", command="echo boom", observed="boom"), finding("P1")]
        statuses, _ = self.statuses([{"index": 1, "exit_code": 0, "output": "nothing"}], items=items)
        self.assertEqual(statuses, ["unknown", "unknown"])


class ProofScriptsTest(HermeticTest):
    """What a reviewer made for its proofs outlives the review copy: kept with the receipts, put back for the next round
    with its modes and paths, then removed."""

    real_programs = ("git",)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top = Path(folder.name).resolve()
        self.store = self.top / "receipts"

    def copy(self, name: str) -> Path:
        path = self.top / name
        path.mkdir()
        git("init", "-q", str(path), cwd=self.top)
        (path / "pkg").mkdir()
        (path / "pkg" / "code.py").write_text("x = 1\n")
        (path / ".gitignore").write_text(".venv/\n")
        git("add", "-A", cwd=path)
        return path

    def test_what_the_reviewer_made_comes_back_with_its_mode_and_folder(self):
        first = self.copy("first")
        (first / "pkg" / "checks").mkdir()
        (first / "pkg" / "checks" / "repro.sh").write_text("#!/bin/sh\necho boom\n")
        (first / "pkg" / "checks" / "repro.sh").chmod(0o755)
        (first / ".venv").mkdir()
        (first / ".venv" / "big.bin").write_text("ignored")
        item = finding("P1", command="cd checks && ./repro.sh", observed="boom")
        review_common.ProofScripts(self.store).keep([item, finding("P2", command="./x")], first / "pkg", first, None, "scripts/d1")
        kept = item["proof"]["kept"]
        self.assertEqual([entry["name"] for entry in kept["files"]], ["pkg/checks/repro.sh"], "tracked and ignored files are not the reviewer's")
        self.assertEqual(kept["cwd"], "pkg")
        second = self.copy("second")
        scripts = review_common.ProofScripts(self.store)
        restored = scripts.restore(item, second, None)
        self.assertEqual(restored["proof"]["command"], f"cd {shlex.quote(str(second / 'pkg'))} && cd checks && ./repro.sh")
        script = second / "pkg" / "checks" / "repro.sh"
        self.assertTrue(script.is_file(), "the script is where the command runs it")
        if os.name != "nt":
            self.assertTrue(os.access(script, os.X_OK), "the mode comes back")
        scripts.remove()
        self.assertFalse((second / "pkg" / "checks").exists(), "the folder it made goes too")

    def test_paths_into_the_old_copy_point_into_the_new_one_in_the_command_and_the_quote(self):
        first = self.copy("first")
        item = finding("P1", command=f"python3 {first}/pkg/code.py", observed=f"File \"{first}/pkg/code.py\", line 1")
        review_common.ProofScripts(self.store).keep([item], first, first, None, "scripts/d2")
        second = self.copy("second")
        restored = review_common.ProofScripts(self.store).restore(item, second, None)
        self.assertIn(f"python3 {second}/pkg/code.py", restored["proof"]["command"])
        self.assertEqual(restored["proof"]["observed"], f"File \"{second}/pkg/code.py\", line 1")

    def test_a_script_of_the_scratch_folder_comes_back_under_the_new_one(self):
        old, new = self.top / "scratch-old", self.top / "scratch-new"
        old.mkdir()
        new.mkdir()
        (old / "r.sh").write_text("echo boom\n")
        item = finding("P1", command=f"sh {old}/r.sh", observed="boom")
        review_common.ProofScripts(self.store).keep([item], self.top, None, old, "scripts/d3")
        scripts = review_common.ProofScripts(self.store)
        restored = scripts.restore(item, None, new)
        self.assertEqual(restored["proof"]["command"], f"sh {new}/r.sh")
        self.assertEqual((new / "r.sh").read_text(), "echo boom\n")
        scripts.remove()
        self.assertFalse((new / "r.sh").exists())

    def set_with(self, name: str, folder: str, command: str) -> dict:
        copy = self.copy(name)
        (copy / "repro.sh").write_text(f"echo {name}\n")
        item = finding("P1", command=command, observed=name)
        review_common.ProofScripts(self.store).keep([item], copy, copy, None, folder)
        return item

    def test_two_rounds_scripts_of_one_name_leave_the_later_proof_unrun(self):
        first, second = self.set_with("one", "scripts/r1", "sh repro.sh"), self.set_with("two", "scripts/r2", "sh repro.sh")
        target = self.copy("target")
        scripts = review_common.ProofScripts(self.store)
        self.assertIsNotNone(scripts.restore(first, target, None))
        self.assertIsNone(scripts.restore(second, target, None), "it would run the other round's script")
        self.assertEqual((target / "repro.sh").read_text(), "echo one\n")

    def test_a_set_that_could_not_be_put_back_runs_none_of_its_proofs(self):
        first = self.copy("broken")
        (first / "checks").mkdir()
        (first / "checks" / "r.py").write_text("print('boom')\n")
        items = [finding("P1", command="python3 checks/r.py", observed="boom"), finding("P1", command="echo x", observed="boom")]
        review_common.ProofScripts(self.store).keep(items, first, first, None, "scripts/d6")
        blocked = self.copy("blocked-set")
        (blocked / "checks").write_text("a file where the folder was")
        scripts = review_common.ProofScripts(self.store)
        self.assertIsNone(scripts.restore(items[0], blocked, None))
        self.assertIsNone(scripts.restore(items[1], blocked, None), "the rest of a broken set is not run either")

    @unittest.skipIf(os.name == "nt", "ProofScripts._outside reads POSIX paths; Windows proofs name C:\\ paths")
    def test_a_proof_reading_a_temp_file_outside_the_copy_is_not_run(self):
        copy = self.copy("outside")
        outside = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "input.txt").write_text("boom\n")
        item = finding("P1", command=f"test -f {outside}/input.txt && cat {outside}/input.txt", observed="boom")
        review_common.ProofScripts(self.store).keep([item], copy, copy, None, "scripts/d7")
        self.assertIsNone(review_common.ProofScripts(self.store).restore(item, self.copy("outside-next"), None),
                          "its absence next time would look like a fix")

    def test_files_over_the_limit_or_out_of_place_leave_the_proof_unrun(self):
        first = self.copy("big")
        (first / "repro.py").write_text("x" * (review_common.ProofScripts.LIMIT + 1))
        item = finding("P1", command="python3 repro.py", observed="boom")
        review_common.ProofScripts(self.store).keep([item], first, first, None, "scripts/d4")
        self.assertIsNone(review_common.ProofScripts(self.store).restore(item, first, None))
        small = self.copy("small")
        (small / "checks").mkdir()
        (small / "checks" / "r.py").write_text("print('boom')\n")
        item = finding("P1", command="python3 checks/r.py", observed="boom")
        review_common.ProofScripts(self.store).keep([item], small, small, None, "scripts/d5")
        blocked = self.copy("blocked")
        (blocked / "checks").write_text("a file where the folder was")
        scripts = review_common.ProofScripts(self.store)
        self.assertIsNone(scripts.restore(item, blocked, None))
        self.assertTrue(scripts.failed)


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
        for again, kept in (([], True), ([finding(priority="P2", title="t")], True), ([finding(priority="P1", title="t")], True)):
            with self.subTest(again=again):
                findings = list(again)
                review_common.carry(findings, [blocker])
                self.assertEqual(any(item.get("proof_unchecked") for item in findings), kept)
        # Two blockers of one name: which one was reported again is a guess, so both stay.
        findings = [{**finding(priority="P1", title="t"), "line": 80}]
        review_common.carry(findings, [blocker, {**blocker, "line": 80, "_number": 4}])
        self.assertEqual(sorted(item["line"] for item in findings if item.get("proof_unchecked")), [1, 80])

    def test_a_blocker_its_proof_still_shows_outranks_the_reviewers_unproven_report(self):
        shown = {**finding(priority="P1", title="t"), "_number": 3, "_status": "open", "since": 1}
        findings = [finding(priority="P1", title="t", confirmed=False)]
        review_common.carry(findings, [shown])
        self.assertEqual(len(findings), 1)
        self.assertTrue(findings[0]["confirmed"])
        self.assertEqual(findings[0]["since"], 1)

    def test_an_unchecked_blocker_outranks_the_reviewers_unproven_report_too(self):
        unchecked = {**finding(priority="P1", title="t"), "_number": 3, "_status": "unknown", "since": 1}
        findings = [finding(priority="P1", title="t", confirmed=False)]
        review_common.carry(findings, [unchecked])
        self.assertEqual(len(findings), 1)
        self.assertTrue(findings[0]["proof_unchecked"])
        self.assertTrue(blocks(findings[0]))
        self.assertIn("fixed", review_common.proof_label(findings[0]))

    def test_two_blockers_of_one_name_both_stay(self):
        blocker = {**finding(priority="P1", title="t"), "_number": 3, "_status": "unknown", "since": 1}
        findings = [{**finding(priority="P1", title="t"), "line": 80}]
        review_common.carry(findings, [blocker, {**blocker, "line": 80, "_number": 4}])
        self.assertEqual(sorted(item["line"] for item in findings if item.get("proof_unchecked")), [1, 80])


REAL_PUBLISH = review_common.GitAdapter.publish  # PublishTest replaces it for the publish runs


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
        reviewer.recheck.side_effect = lambda items, cwd, deadline=None: ["unknown"] * len(items)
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
                               options.get("title"), None, None)
        self.output = out.getvalue()
        return code

    def test_a_change_with_its_test_and_a_clean_review_is_published(self):
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "ok", "findings": [finding("P2", title="a nicety")]})
        self.assertEqual(self.publish(), 0, self.output)
        title, body = self.published[-1]
        self.assertEqual(title, "Return two")
        self.assertIn("f returns 2.", body)
        self.assertIn("## Follow-ups", body)
        self.assertIn("P2 a.py:1 a nicety", body)

    def head(self) -> str:
        return git("rev-parse", "HEAD", cwd=self.work).strip()

    def fixed(self, number: int, *runner: str) -> int:
        """Through the command line, as an agent calls it."""
        with mock.patch.object(review_evidence, "ReceiptStore", return_value=self.store), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = review_evidence.main(["fixed", "--repo", str(self.work), str(number), "--", *(runner or (sys.executable, "-m", "unittest"))])
        self.output = out.getvalue() + err.getvalue()
        return code

    def first_round_with_a_blocker(self) -> None:
        self.commit({"m.py": "def f():\n    return 2\n", "test_m.py": self.unit_test(2)})
        self.answers.append({"completed": True, "summary": "bad", "findings": [
            finding("P1", title="f returns one", confirmed=True), finding("P2", title="a nicety")]})
        self.assertEqual(self.publish(), 1)

    def test_a_fix_shown_by_a_test_leaves_the_next_round(self):
        self.first_round_with_a_blocker()
        self.commit({"m.py": "def f():\n    return 3\n", "test_m.py": self.unit_test(3)})
        self.assertEqual(self.fixed(1), 0, self.output)
        self.assertEqual(self.publish(), 0, self.output)
        description = self.reviewer.review_and_prove.call_args_list[-1].args[0]
        self.assertNotIn("f returns one", description)
        self.assertEqual(self.reviewer.review_and_prove.call_args_list[-1].kwargs["carried"], [])
        self.assertIn(review_evidence.tr("тест `{test}` падает на коде круга и проходит на HEAD", test=f"{sys.executable} -m unittest"),
                      self.output)

    def test_a_new_regression_test_run_by_its_name_shows_the_fix(self):
        self.first_round_with_a_blocker()
        self.commit({"m.py": "def f():\n    return 3\n",
                     "test_regression.py": "import unittest\nfrom m import f\n\n\nclass R(unittest.TestCase):\n    def test_three(self):\n        self.assertEqual(f(), 3)\n"})
        self.assertEqual(self.fixed(1, sys.executable, "-m", "unittest", "test_regression.R.test_three"), 0, self.output)

    def test_a_commit_after_the_mark_voids_it(self):
        self.first_round_with_a_blocker()
        self.commit({"m.py": "def f():\n    return 3\n", "test_m.py": self.unit_test(3)})
        self.assertEqual(self.fixed(1), 0, self.output)
        self.commit({"other.py": "y = 1\n"})
        self.publish()
        carried = self.reviewer.review_and_prove.call_args_list[-1].kwargs["carried"]
        self.assertEqual([item["title"] for item in carried], ["f returns one"], "the mark held for the HEAD it was shown on")

    def test_a_test_that_passes_on_the_rounds_code_does_not_show_a_fix(self):
        self.first_round_with_a_blocker()
        self.commit({"other.py": "y = 1\n"})
        self.assertEqual(self.fixed(1), 2)
        self.assertIn(review_evidence.tr("тест проходит и на коде круга {round} ({head}): он не ловит дефект", round=1, head="")[:30], self.output)

    def test_a_test_that_fails_on_head_does_not_show_the_fix(self):
        self.first_round_with_a_blocker()
        self.commit({"m.py": "def f():\n    return 4\n", "test_m.py": self.unit_test(3)})
        self.assertEqual(self.fixed(1), 2)
        self.assertIn("HEAD", self.output)

    def test_only_a_p0_p1_of_the_last_round_can_be_marked(self):
        self.first_round_with_a_blocker()
        self.commit({"m.py": "def f():\n    return 3\n", "test_m.py": self.unit_test(3)})
        for number in (2, 5):
            with self.subTest(number=number):
                self.assertEqual(self.fixed(number), 2)
                self.assertIn(review_evidence.tr("в круге {round} нет P0–P1 #{number}", round=1, number=number), self.output)

    def test_a_test_that_fails_while_setting_up_does_not_show_a_fix(self):
        self.first_round_with_a_blocker()
        self.commit({"m.py": "def f():\n    return 3\n", "helper.py": "VALUE = 3\n",
                     "test_m.py": "import unittest\nfrom m import f\nfrom helper import VALUE\n\n\nclass T(unittest.TestCase):\n    def test_f(self):\n        self.assertEqual(f(), VALUE)\n"})
        self.assertEqual(self.fixed(1), 2, "on the round's code the test fails on its import, not on its check")
        self.assertIn(review_evidence.tr("тест упал на коде круга не на проверке, а на подготовке (ошибка, а не провал утверждения): "
                                         "это не доказывает дефект\n{tail}", tail="")[:40], self.output)

    def test_a_carried_finding_is_tested_on_the_code_of_the_round_that_found_it(self):
        self.first_round_with_a_blocker()
        self.commit({"m.py": "def f():\n    return 3\n", "test_m.py": self.unit_test(3)})
        self.publish()  # round 2: the proof does not run (the test double says so), the finding is carried
        self.assertEqual(self.fixed(1), 0, self.output)

    def test_fixed_needs_git(self):
        repository = mock.Mock(adapter=object())
        with self.assertRaisesRegex(review_evidence.EvidenceError, "git"):
            review_evidence.EvidenceCommands(repository, self.store).fixed(1, [sys.executable, "-m", "unittest"])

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
        answers = {("git", "rev-parse", "--abbrev-ref"): "feature", ("gh", "pr", "view"): "OPEN true https://x/pull/3"}

        def run(args, cwd, timeout=300, env=None):
            calls.append(args[:3])
            return subprocess.CompletedProcess(args, 0, answers.get(tuple(args[:3]), ""), "")

        with mock.patch.object(review_common, "run", run), \
                mock.patch.object(review_common.GitAdapter, "default_base", return_value="origin/main"):
            url = REAL_PUBLISH(review_common.GitAdapter(), self.work, "t", self.description)
        self.assertEqual(url, "https://x/pull/3")
        self.assertIn(["gh", "pr", "ready"], calls)
        self.assertNotIn(["gh", "pr", "create"], calls)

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


if __name__ == "__main__":
    unittest.main()
