"""Findings confirmed by a run: what blocks, how a proof is checked, where reproductions run."""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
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


class MinorFindingsTest(HermeticTest):
    def test_at_most_three_p3_stay_and_none_of_them_is_run(self):
        findings = [finding("P3", command=f"python3 p{index}.py", observed="x") for index in range(5)]
        findings.insert(2, finding("P2", command="python3 two.py", observed="y"))
        findings.append(finding("P1", command="python3 one.py", observed="z"))
        review_common.cap_minor(findings)
        self.assertEqual([item["priority"] for item in findings], ["P3", "P3", "P2", "P3", "P1"])
        self.assertEqual([item["proof"]["command"] for item in findings], ["", "", "python3 two.py", "", "python3 one.py"])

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
    """Two rounds: a full review, then one of the changes since it with the earlier findings to check. A third one
    only when the second left a P0-P1 open; otherwise the rest goes to follow-ups."""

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

        def review_and_prove(description, patch, cwd, scratch=None, carried=(), deadline=None):
            self.deadlines.append(deadline)
            self.calls.append((description, patch))
            self.carried.append(list(carried))
            return self.answers.pop(0) if self.answers else {"completed": True, "summary": "ok", "findings": []}
        reviewer = mock.Mock(label="R", cost_usd=0, warnings=[])
        reviewer.review_and_prove.side_effect = review_and_prove
        patcher = mock.patch.object(review_evidence.ReviewerChoice, "make", return_value=reviewer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def commit(self, name: str, content: str) -> None:
        (self.work / name).write_text(content)
        git("add", "-A", cwd=self.work)
        git("commit", "-qm", name, cwd=self.work)

    def review(self, extra_round: str | None = None, large_diff: str | None = None) -> int:
        cli = review_evidence.EvidenceCommands(review_evidence.Repository(self.work), self.store)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.review(self.requirements, extra_round=extra_round, large_diff=large_diff)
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
        self.review(extra_round="a reviewer that reports no reads")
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

    def test_a_third_round_is_refused_when_the_second_left_nothing_blocking(self):
        self.commit("b.py", "first = 1\n")
        self.review()
        self.commit("c.py", "second = 2\n")
        self.answers.append({"summary": "s", "findings": [finding("P3", title="a nit")]})
        self.review()
        self.assertIn("a nit", self.output, "the second round lists what goes to follow-ups")
        self.commit("d.py", "third = 3\n")
        with self.assertRaisesRegex(review_evidence.EvidenceError, "третий круг"):
            self.review()

    def test_a_third_round_checks_the_fix_of_a_blocker_the_second_found(self):
        self.commit("b.py", "first = 1\n")
        self.review()
        self.commit("c.py", "second = 2\n")
        self.answers.append({"summary": "s", "findings": [finding("P1", title="a blocker", confirmed=True)]})
        self.review()
        self.commit("c.py", "second = 3\n")
        self.review()
        self.assertIn("a blocker", self.calls[2][0])

    def test_an_open_blocker_of_the_first_round_is_run_again_in_the_second(self):
        self.commit("b.py", "first = 1\n")
        self.answers.append({"summary": "s", "findings": [finding("P1", title="a blocker", confirmed=True)]})
        self.review()
        self.commit("c.py", "second = 2\n")
        self.review()
        self.assertEqual([item["title"] for item in self.carried[1]], ["a blocker"])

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

    def test_tests_alone_that_take_a_pr_over_the_limit_need_the_reason_too(self):
        self.two_clean_rounds()
        lines = "".join(f"    def test_{index}(self):\n        pass\n" for index in range(review_evidence.SPLIT_LINES // 2))
        self.commit("test_big.py", "import unittest\n\n\nclass Big(unittest.TestCase):\n" + lines)
        with self.assertRaisesRegex(review_evidence.EvidenceError, "--large-diff"):
            self.review()
        self.assertEqual(self.review(large_diff="a generated test table"), 0)
        self.assertEqual(len(self.calls), 2, "the receipt of the last round is reused")
        self.assertEqual(self.receipt()["large_diff"], "a generated test table")

    def test_an_extra_round_runs_with_its_reason_on_record(self):
        self.two_clean_rounds()
        self.commit("d.py", "third = 3\n")
        self.review(extra_round="required CI failed on Windows")
        self.assertEqual(len(self.calls), 3)
        repository = review_evidence.Repository(self.work)
        verdict = review_evidence.Evidence(repository, self.store).verdict(("review",))
        self.assertTrue(any("required CI failed on Windows" in warning for warning in verdict.warnings), verdict.warnings)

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
    """An open P0-P1 of the earlier round stays blocking unless the next round's reviewer checked it as fixed."""

    def answer_with(self, answer: dict) -> dict:
        def ask(self, prompt, schema):
            if "Выполни по очереди" in prompt:
                return {"results": []}, None
            return answer, None

        carried = [{**finding("P1", command="python3 r.py", observed="boom", title="still there?", confirmed=True),
                    "_number": 3}]
        with mock.patch.object(review_common.SandboxSupport, "claude", return_value=None), \
                mock.patch.object(review_common.HeadlessClaude, "ask", ask):
            return review_common.ClaudeReviewer(Path("/tmp")).review_and_prove("req", "diff", Path("/tmp"), carried=carried)

    def test_a_blocker_not_checked_as_fixed_keeps_blocking(self):
        answer = self.answer_with({"completed": True, "summary": "s", "findings": [], "fixed": []})
        self.assertEqual(len(answer["findings"]), 1)
        self.assertIn("still there?", answer["findings"][0]["title"])
        self.assertTrue(blocks(answer["findings"][0]))

    def test_a_blocker_checked_as_fixed_goes(self):
        self.assertEqual(self.answer_with({"completed": True, "summary": "s", "findings": [], "fixed": [3]})["findings"], [])

    def test_a_blocker_reported_again_is_not_doubled(self):
        again = finding("P1", title="still there?")
        answer = self.answer_with({"completed": True, "summary": "s", "findings": [again], "fixed": []})
        self.assertEqual(len(answer["findings"]), 1)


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
        self.assertLessEqual(rerun[1], reviewer.TIMEOUT)
        self.assertLess(reviewer.TIMEOUT, 900, "the gate hook is stopped at 900 s and then lets the PR through")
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
    """A failure of the Codex gate itself: before a publication is recognised it lets the command through,
    after that it denies."""

    real_programs = ("git",)

    def hook(self, parse=None, check=None, log=None) -> dict:
        import codex_publish_gate

        stdout = io.StringIO()
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "gh pr create"}, "cwd": "/tmp"})
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(codex_publish_gate, "LOG", log or Path(directory) / "gate.log"), \
                mock.patch.object(codex_publish_gate, "STATE_DIR", log.parent if log else Path(directory)), \
                mock.patch.object(codex_publish_gate.Publication, "parse", **parse), \
                mock.patch.object(codex_publish_gate, "PublishGate", **(check or {})), \
                mock.patch.object(sys, "stdin", io.StringIO(payload)), contextlib.redirect_stdout(stdout):
            self.assertEqual(codex_publish_gate.hook(), 0)
        return json.loads(stdout.getvalue() or "{}")

    @staticmethod
    def wait_for(leave: mock.Mock) -> None:
        """The watchdog runs in its own thread: it must reach os._exit while that is still replaced."""
        deadline = time.monotonic() + 20
        while not leave.called and time.monotonic() < deadline:
            time.sleep(0.05)

    def test_a_crash_while_recognising_the_command_lets_it_through_with_a_warning(self):
        answer = self.hook(parse={"side_effect": ValueError("parser bug")})
        self.assertNotIn("hookSpecificOutput", answer)
        self.assertIn("parser bug", answer["systemMessage"])

    def test_a_failing_log_does_not_turn_a_denial_into_a_pass(self):
        import codex_publish_gate

        failing = mock.Mock(**{"return_value.check.side_effect": OSError("disk full")})
        with tempfile.TemporaryDirectory() as directory:
            blocked = Path(directory) / "file"
            blocked.write_text("")  # a file where the log folder should be: writing the log fails
            answer = self.hook(parse={"return_value": mock.Mock()}, check={"new": failing}, log=blocked / "state" / "gate.log")
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_gate_past_its_hook_limit_denies_before_the_hook_is_dropped(self):
        import codex_publish_gate

        slow = mock.Mock(**{"return_value.check.side_effect": lambda: time.sleep(2) or ("allow", "")})
        with mock.patch.object(codex_publish_gate, "HOOK_LIMIT", 0.2), \
                mock.patch.object(codex_publish_gate.os, "_exit") as leave:
            answer = self.hook(parse={"return_value": mock.Mock()}, check={"new": slow})
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")
        leave.assert_called_once_with(0)

    @unittest.skipIf(os.name == "nt", "process groups and a sleeping child are POSIX here")
    def test_a_gate_past_its_hook_limit_ends_its_reviewer_and_removes_its_copy(self):
        import codex_publish_gate

        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve()
            git("init", "-q", cwd=repo)
            (repo / "a.py").write_text("x = 1\n")
            git("add", "-A", cwd=repo)
            git("commit", "-qm", "base", cwd=repo)
            seen = {}

            def slow_check():
                with ReviewSandbox(repo, repo, GitAdapter()) as copy:
                    started = time.monotonic()
                    review_common.run_tree([sys.executable, "-c", "import time; time.sleep(5)"], "", 60, cwd=copy)
                    seen.update(seconds=time.monotonic() - started, copy=copy.exists())
                return "allow", ""

            slow = mock.Mock(**{"return_value.check.side_effect": slow_check})
            with mock.patch.object(codex_publish_gate, "HOOK_LIMIT", 0.5), \
                    mock.patch.object(codex_publish_gate.os, "_exit") as leave:
                self.hook(parse={"return_value": mock.Mock()}, check={"new": slow})
                self.wait_for(leave)
            self.assertLess(seen["seconds"], 4, "the reviewer outlived the hook")
            self.assertFalse(seen["copy"], "the review copy outlived the hook")
            self.assertEqual(git("worktree", "list", cwd=repo).count("\n"), 1)

    @unittest.skipIf(os.name == "nt", "the slow git stand-in is a POSIX shell script")
    def test_a_gate_past_its_hook_limit_while_making_the_copy_leaves_no_copy(self):
        import codex_publish_gate

        real_git = shutil.which("git")
        with tempfile.TemporaryDirectory() as directory:
            top = Path(directory).resolve()
            repo, programs = top / "repo", top / "bin"
            repo.mkdir()
            programs.mkdir()
            git("init", "-q", cwd=repo)
            (repo / "a.py").write_text("x = 1\n")
            git("add", "-A", cwd=repo)
            git("commit", "-qm", "base", cwd=repo)
            adding, fired = top / "adding", top / "fired"
            # A checkout of a big repository: `worktree add` takes its time, here until the watchdog has fired.
            slow = programs / "git"
            slow.write_text(f'#!/bin/sh\nif [ "$1 $2" = "worktree add" ]; then\n  : > "{adding}"\n'
                            f'  i=0; while [ ! -e "{fired}" ] && [ $i -lt 400 ]; do sleep 0.05; i=$((i+1)); done\n'
                            f'  sleep 1\nfi\nexec "{real_git}" "$@"\n')
            slow.chmod(0o755)

            class AtTheAdd(threading.Thread):
                """The hook's watchdog, firing while `worktree add` runs: by time it could fire before the add starts
                on a loaded machine, and with os._exit replaced the check would then go on to make the copy."""

                def __init__(self, _limit, function):
                    super().__init__(daemon=True)
                    self.function = function

                def run(self):
                    deadline = time.monotonic() + 20
                    while not adding.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    fired.touch()
                    self.function()

                def cancel(self):
                    pass

            def slow_check():
                try:
                    ReviewSandbox(repo, repo, GitAdapter()).__enter__()
                except Exception:  # noqa: BLE001 - the add was killed; what is left on disk is what counts
                    pass
                return "allow", ""

            gate = mock.Mock(**{"return_value.check.side_effect": slow_check})
            self.addCleanup(review_common.LEFTOVERS.sandboxes.clear)
            # After os._exit nothing of the gate runs: its own cleanup must not hide what the watchdog left.
            with mock.patch.dict(os.environ, {"PATH": f"{programs}{os.pathsep}{os.environ['PATH']}"}), \
                    mock.patch.object(ReviewSandbox, "__exit__", lambda *args: None), \
                    mock.patch.object(codex_publish_gate.threading, "Timer", AtTheAdd), \
                    mock.patch.object(codex_publish_gate.os, "_exit") as leave:
                self.hook(parse={"return_value": mock.Mock()}, check={"new": gate})
                self.wait_for(leave)
            self.assertTrue(adding.exists(), "the watchdog fired without a running `worktree add`")
            time.sleep(2.5)  # an add that outlived the hook would have finished by now
            self.assertEqual(git("worktree", "list", cwd=repo).count("\n"), 1, "a review copy outlived the hook")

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

    def test_a_gate_that_answers_during_the_watchdog_cleanup_waits_for_it(self):
        import codex_publish_gate

        cleaned = []
        gate = mock.Mock(**{"return_value.check.side_effect": lambda: time.sleep(0.4) or ("allow", "")})
        with mock.patch.object(codex_publish_gate, "HOOK_LIMIT", 0.2), \
                mock.patch.object(codex_publish_gate.os, "_exit") as leave, \
                mock.patch.object(review_common.LEFTOVERS, "abandon", lambda *args, **kwargs: time.sleep(1) or cleaned.append(1)):
            self.hook(parse={"return_value": mock.Mock()}, check={"new": gate})
            self.assertEqual(cleaned, [1], "the hook ended while the watchdog was still removing the copy")
            self.wait_for(leave)

    def test_a_gate_that_answers_after_the_watchdog_prints_one_answer(self):
        import codex_publish_gate

        def late():
            time.sleep(0.6)
            return "deny", "Публикация PR остановлена:\nнаходка"

        gate = mock.Mock(**{"return_value.check.side_effect": late})
        stdout = io.StringIO()
        with mock.patch.object(codex_publish_gate, "HOOK_LIMIT", 0.2), \
                mock.patch.object(codex_publish_gate.os, "_exit") as leave, \
                mock.patch.object(review_common.LEFTOVERS, "abandon", lambda *args, **kwargs: time.sleep(1)), \
                contextlib.redirect_stdout(stdout):
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "gh pr create"}, "cwd": "/tmp"})
            with mock.patch.object(codex_publish_gate.Publication, "parse", return_value=mock.Mock()), \
                    mock.patch.object(codex_publish_gate, "PublishGate", gate), \
                    mock.patch.object(sys, "stdin", io.StringIO(payload)):
                codex_publish_gate.hook()
            self.wait_for(leave)
        self.assertEqual(len([line for line in stdout.getvalue().splitlines() if line.strip()]), 1, stdout.getvalue())

    def test_a_crash_of_the_review_denies_the_publication(self):
        failing = mock.Mock(**{"return_value.check.side_effect": RuntimeError("codex: not logged in")})
        answer = self.hook(parse={"return_value": mock.Mock()}, check={"new": failing})
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("not logged in", answer["hookSpecificOutput"]["permissionDecisionReason"])


class GateOfProofTest(HermeticTest):
    """The publish gate with the reviewer and the sandbox stubbed: what it decides and what it remembers."""

    def gate(self, directory: Path, review, pr=None, revision="HEAD", head=None):
        import codex_publish_gate
        from review_common import Publication

        publication = Publication("gh", "create", directory, pr, "main", None, head=head)
        source = mock.Mock(**{"patch.return_value": "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n",
                              "description.return_value": "req"})
        reviewer = mock.Mock(label="Codex", warnings=[])
        reviewer.review_and_prove.side_effect = lambda *args, **options: review(reviewer)
        self.reviewer = reviewer
        with mock.patch.object(codex_publish_gate, "STATE_DIR", directory), \
                mock.patch.object(codex_publish_gate, "MARKS", directory / "marks"), \
                mock.patch.object(codex_publish_gate, "PullRequestSource", return_value=source), \
                mock.patch.object(codex_publish_gate, "CodexReviewer", return_value=reviewer), \
                mock.patch.object(codex_publish_gate, "VcsRegistry"), \
                mock.patch.object(codex_publish_gate.PublishGate, "revision", return_value=revision), \
                mock.patch.object(codex_publish_gate, "ReviewSandbox") as sandbox:
            sandbox.return_value.__enter__.return_value = directory
            sandbox.return_value.scratch = None
            self.sandbox = sandbox
            return codex_publish_gate.PublishGate(publication).check()

    PUBLISHED = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"

    def recorded(self, receipt, pointer=True):
        """review_evidence's receipt store holding `receipt` for the published commit (`pointer` False: for another
        commit only)."""
        import codex_publish_gate
        from review_common import PatchSet

        digest = PatchSet(self.PUBLISHED).digest()
        self.store = mock.Mock(**{"review_by_digest.return_value": receipt,
                                  "review_pointer.side_effect": lambda head: {"digest": digest, "base": "b"}
                                  if pointer and head == "abc123" else None})
        # An adapter's default resolve returns "HEAD" as it is; review_evidence keys receipts by Repository.head().
        repository = mock.Mock(root=Path("/tmp"), **{"adapter.resolve.side_effect": lambda root, revision: revision,
                                                     "head.return_value": "abc123"})
        return mock.patch.multiple(codex_publish_gate, ReceiptStore=mock.Mock(return_value=self.store),
                                   Repository=mock.Mock(return_value=repository))

    def test_a_mark_from_before_completed_was_recorded_is_reviewed_again(self):
        from review_common import PatchSet

        with tempfile.TemporaryDirectory() as directory:
            marks = Path(directory) / "marks"
            marks.mkdir()
            # A clean verdict of an older gate: it may be a review that stopped short.
            (marks / f"{PatchSet(self.PUBLISHED).digest()}.json").write_text(
                json.dumps({"blocking": False, "report": "r", "retry": False}), encoding="utf-8")
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []})
            self.reviewer.review_and_prove.assert_called_once()
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []})
            self.reviewer.review_and_prove.assert_not_called()

    def test_a_diff_codex_already_reviewed_is_not_reviewed_again(self):
        from review_common import PatchSet

        for receipt in ({"head": "abc123", "reviewer": "Codex (gpt, medium)", "summary": "clean",
                         "findings": [finding(priority="P3")]},
                        {"head": "abc123", "reviewer": "Codex (gpt, medium)", "reviewers": ["Codex (gpt, medium)"] * 2,
                         "round": 2, "summary": "clean", "findings": []}):
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as directory, self.recorded(receipt):
                decision, message = self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []})
                self.assertEqual(decision, "allow")
                self.assertIn("clean", message)
                self.reviewer.review_and_prove.assert_not_called()
                self.store.review_by_digest.assert_called_once_with(PatchSet(self.PUBLISHED).digest())

    def test_the_gate_reviews_itself_when_the_recorded_review_is_not_a_clean_codex_one(self):
        blocking = finding(command="python3 r.py", observed="boom", confirmed=True)
        codex = "Codex (gpt, medium)"
        for receipt in ({"head": "abc123", "reviewer": "Claude (claude-opus-5-5, high)", "summary": "s", "findings": []},
                        {"head": "abc123", "reviewer": codex, "summary": "s", "findings": [blocking]},
                        {"head": "abc123", "reviewer": codex, "summary": "s", "findings": [], "proof_problem": True},
                        # A later round saw only the changes since the earlier one, which Claude reviewed.
                        {"head": "abc123", "reviewer": codex, "reviewers": ["Claude (claude-opus-5-5, high)", codex], "round": 2,
                         "summary": "s", "findings": []},
                        {"head": "abc123", "reviewer": codex, "round": 2, "summary": "s", "findings": []},
                        {"head": "abc123", "reviewer": codex, "summary": "s", "findings": None},
                        {"head": "abc123", "reviewers": [codex], "summary": "s", "findings": []},
                        None):
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as directory, self.recorded(receipt):
                self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []})
                self.reviewer.review_and_prove.assert_called_once()
        # The same diff reviewed on another commit: its context may differ.
        clean = {"reviewer": codex, "summary": "s", "findings": []}
        with tempfile.TemporaryDirectory() as directory, self.recorded(clean, pointer=False):
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []})
            self.reviewer.review_and_prove.assert_called_once()
        # The file of this diff holds another commit's review (reviews of one diff on two commits share it).
        with tempfile.TemporaryDirectory() as directory, self.recorded({**clean, "head": "other"}):
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []})
            self.reviewer.review_and_prove.assert_called_once()
        # An existing PR of a workplace adapter: its commit is unknown here.
        with tempfile.TemporaryDirectory() as directory, self.recorded({**clean, "head": "abc123"}):
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []}, pr="7")
            self.reviewer.review_and_prove.assert_called_once()
        # The same PR with HEAD named on the command line (--head HEAD): that commit is known.
        with tempfile.TemporaryDirectory() as directory, self.recorded({**clean, "head": "abc123"}):
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []}, pr="7", head="HEAD")
            self.reviewer.review_and_prove.assert_not_called()
        disputed = {"head": "abc123", "reviewer": codex, "summary": "s", "findings": [blocking], "disputes": {"1": "why"}}
        with tempfile.TemporaryDirectory() as directory, self.recorded(disputed):
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []})
            self.reviewer.review_and_prove.assert_not_called()

    def test_the_gate_reads_its_own_verdict_before_resolving_the_pr_commit(self):
        import codex_publish_gate
        from review_common import PatchSet

        with tempfile.TemporaryDirectory() as directory:
            marks = Path(directory) / "marks"
            marks.mkdir()
            (marks / f"{PatchSet(self.PUBLISHED).digest()}.json").write_text(
                json.dumps({"blocking": False, "report": "r", "retry": False, "completed": True}), encoding="utf-8")
            with mock.patch.object(codex_publish_gate.PublishGate, "revision",
                                   side_effect=subprocess.TimeoutExpired("git", 30)) as revision:
                publication = review_common.Publication("gh", "ready", Path(directory), "5", "main", None)
                source = mock.Mock(**{"patch.return_value": self.PUBLISHED})
                with mock.patch.object(codex_publish_gate, "MARKS", marks), \
                        mock.patch.object(codex_publish_gate, "PullRequestSource", return_value=source):
                    self.assertEqual(codex_publish_gate.PublishGate(publication).check(), ("allow", ""))
                revision.assert_not_called()

    def test_a_verdict_cut_off_mid_write_is_no_verdict(self):
        import codex_publish_gate
        from review_common import PatchSet

        with tempfile.TemporaryDirectory() as directory:
            marks = Path(directory) / "marks"
            marks.mkdir()
            for text in ("", "{}", '{"report": "r"}', '{"blocking": 0}', '{"blocking": "false"}'):
                with self.subTest(text=text):
                    (marks / f"{PatchSet(self.PUBLISHED).digest()}.json").write_text(text, encoding="utf-8")
                    with mock.patch.object(codex_publish_gate, "MARKS", marks):
                        decision, _message = self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []})
                    self.assertEqual(decision, "allow")
                    self.reviewer.review_and_prove.assert_called_once()

    def test_a_failed_rerun_of_a_proved_p1_denies_the_publication(self):
        def review(reviewer):
            reviewer.warnings.append("перепроверка не прошла (TimeoutExpired)")
            return {"summary": "s", "findings": [finding(command="python3 r.py", observed="boom", confirmed=False,
                                                         proof_unchecked=True)]}

        with tempfile.TemporaryDirectory() as directory:
            decision, message = self.gate(Path(directory), review)
        self.assertEqual(decision, "deny")
        self.assertIn("перепроверка не прошла", message)

    def test_the_review_copy_is_at_the_commit_of_the_pr(self):
        with tempfile.TemporaryDirectory() as directory:
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []}, pr="5", revision="abc123")
            self.assertEqual(self.sandbox.call_args.args[3], "abc123")
        with tempfile.TemporaryDirectory() as directory:
            self.gate(Path(directory), lambda reviewer: {"summary": "s", "findings": []}, pr="5", revision=None)
            self.sandbox.assert_not_called()
            self.assertIn("коммита PR нет", self.reviewer.review_and_prove.call_args.kwargs["no_runs"])

    def test_a_review_without_the_pr_commit_is_done_again_after_a_fetch(self):
        def review(reviewer):
            reviewer.warnings.append("находки не подтверждались запуском: коммита PR нет в этом клоне (git fetch)")
            return {"summary": "s", "findings": [finding(command="python3 r.py", observed="boom", confirmed=False)]}

        _decisions, runs = self.twice(review, pr="5", revision=None)
        self.assertEqual(runs, 2)

    def test_the_commit_of_a_pr_is_used_only_when_this_clone_has_it(self):
        import codex_publish_gate
        from review_common import Publication

        def answers(head_ok, present):
            def fake(args, cwd, timeout=300):
                if args[:3] == ["gh", "pr", "view"]:
                    return subprocess.CompletedProcess(args, 0 if head_ok else 1, "abc123\n" if head_ok else "", "")
                return subprocess.CompletedProcess(args, 0 if present else 128, "", "")
            return fake

        publication = Publication("gh", "ready", Path("/tmp"), "5", None, None)
        for head_ok, present, expected in ((True, True, "abc123"), (True, False, None), (False, True, None)):
            with self.subTest(head_ok=head_ok, present=present), mock.patch.object(codex_publish_gate, "run", answers(head_ok, present)):
                self.assertEqual(codex_publish_gate.PublishGate(publication).revision(), expected)
        local = Publication("gh", "create", Path("/tmp"), None, "main", None)
        self.assertEqual(codex_publish_gate.PublishGate(local).revision(), "HEAD")
        # `gh pr ready` without a number publishes the current branch's PR as GitHub has it.
        asked = []
        current = Publication("gh", "publish", Path("/tmp"), None, None, None)
        with mock.patch.object(codex_publish_gate, "run", lambda args, cwd, timeout=300: asked.append(args) or
                               subprocess.CompletedProcess(args, 0, "abc123\n", "")):
            self.assertEqual(codex_publish_gate.PublishGate(current).revision(), "abc123")
        self.assertEqual(asked[0][:4], ["gh", "pr", "view", "--json"])

    def test_a_review_voided_by_a_changed_working_copy_denies_the_publication(self):
        def review(reviewer):
            raise review_common.WorkingCopyChanged("ревьюер изменил рабочую копию, ревью не засчитано")

        with tempfile.TemporaryDirectory() as directory:
            decision, message = self.gate(Path(directory), review)
        self.assertEqual(decision, "deny")
        self.assertIn("изменил рабочую копию", message)

    def twice(self, review, **options) -> tuple[list, int]:
        """Two publications of the same diff: the decisions and how many times the reviewer ran."""
        runs = []

        def counted(reviewer):
            runs.append(1)
            return review(reviewer)

        with tempfile.TemporaryDirectory() as directory:
            decisions = [self.gate(Path(directory), counted, **options)[0] for _ in range(2)]
        return decisions, len(runs)

    def test_a_failed_rerun_is_reviewed_again_next_time(self):
        def review(reviewer):
            reviewer.warnings.append("перепроверка не прошла (TimeoutExpired), находки с доказательством P0–P1 блокируют")
            return {"summary": "s", "findings": [finding(confirmed=False)]}

        decisions, runs = self.twice(review)
        self.assertNotIn("deny", decisions)
        self.assertEqual(runs, 2)

    def test_a_blocking_verdict_with_a_failed_rerun_does_not_lock_the_pr(self):
        def review(reviewer):
            reviewer.warnings.append("перепроверка не прошла (TimeoutExpired), находки с доказательством P0–P1 блокируют")
            return {"summary": "s", "findings": [finding(command="pytest", observed="FAILED", confirmed=False,
                                                         proof_unchecked=True)]}

        decisions, runs = self.twice(review)
        self.assertEqual(decisions, ["deny", "warn"])
        self.assertEqual(runs, 1)

    def test_without_a_sandbox_the_verdict_is_remembered(self):
        def review(reviewer):
            reviewer.warnings.append("находки не подтверждались запуском: песочницы Codex на Windows нет")
            return {"summary": "s", "findings": [finding(confirmed=False)]}

        decisions, runs = self.twice(review)
        self.assertEqual(runs, 1)

    def test_a_clean_rerun_is_remembered(self):
        def review(reviewer):
            return {"summary": "s", "findings": []}

        with tempfile.TemporaryDirectory() as directory:
            self.gate(Path(directory), review)
            self.assertTrue(any((Path(directory) / "marks").iterdir()))


if __name__ == "__main__":
    unittest.main()
