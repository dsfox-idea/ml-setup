"""test_suites.py in the root: every test found is counted and every problem is named, whatever became of its process."""

from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPOSITORY / "layers" / "core" / "hooks"), str(REPOSITORY)]

from test_support import HermeticTest  # noqa: E402

from test_suites import SUITES, SideBySide  # noqa: E402


class SideBySideTest(HermeticTest):
    def suite(self, name: str, source: str) -> Path:
        folder = self.test_home / name
        folder.mkdir()
        (folder / f"test_{name}.py").write_text("import os, sys, time, unittest\n\n\n" + textwrap.dedent(source), encoding="utf-8")
        return folder

    def run_suites(self, *folders: Path, parts: int = 8, limit: float = 60) -> unittest.TestResult:
        out = io.StringIO()
        result = unittest.TextTestRunner(out).run(SideBySide(folders, 2, parts, limit))
        self.output = out.getvalue()
        return result

    def test_the_tests_of_both_suites_run_in_processes_of_their_own(self):
        source = """
            class T(unittest.TestCase):
                def test_a(self):
                    self.assertNotEqual(os.getpid(), {pid})

                def test_b(self):
                    self.assertNotEqual(os.getpid(), {pid})

                @unittest.skip("not here")
                def test_c(self):
                    pass
        """.format(pid=os.getpid())
        result = self.run_suites(self.suite("one", source), self.suite("two", source))
        self.assertTrue(result.wasSuccessful(), self.output)
        self.assertEqual((result.testsRun, len(result.skipped)), (6, 2))

    def test_failures_errors_and_subtests_are_named_with_their_text(self):
        result = self.run_suites(self.suite("bad", """
            class T(unittest.TestCase):
                def test_fails(self):
                    self.assertEqual(1, 2)

                def test_breaks(self):
                    raise OSError("no disk")

                def test_parts(self):
                    for part in range(3):
                        with self.subTest(part=part):
                            self.assertNotEqual(part, 1)

                @unittest.expectedFailure
                def test_passes_against_expectation(self):
                    pass

                def test_good(self):
                    pass
        """))
        self.assertEqual((result.testsRun, len(result.failures), len(result.errors)), (5, 3, 1), self.output)
        for text in ("FAIL: test_fails (test_bad.T.test_fails)", "AssertionError: 1 != 2", "ERROR: test_breaks (test_bad.T.test_breaks)",
                     "OSError: no disk", "FAIL: test_parts (test_bad.T.test_parts)", "(part=1)", "unexpected success"):
            self.assertIn(text, self.output)

    def test_every_kind_of_result_is_told_as_it_was(self):
        result = self.run_suites(self.suite("kinds", """
            class T(unittest.TestCase):
                @unittest.expectedFailure
                def test_expected(self):
                    self.fail("known")

                def test_skips_a_part(self):
                    with self.subTest(part=1):
                        self.skipTest("not this part")

                def test_silent(self):
                    pass

                def run(self, result=None):
                    if self._testMethodName != "test_silent":
                        return super().run(result)
                    result.startTest(self)
                    result.stopTest(self)
        """))
        self.assertEqual((result.testsRun, len(result.expectedFailures), [reason for _, reason in result.skipped]),
                         (3, 1, ["not this part"]), self.output)
        self.assertEqual(len(result.errors), 1, self.output)
        self.assertIn("ERROR: test_silent (test_kinds.T.test_silent)", self.output)
        self.assertIn("the test ended without a result", self.output)

    def test_a_process_that_ends_names_the_test_and_the_ones_it_did_not_run(self):
        result = self.run_suites(self.suite("dead", """
            class T(unittest.TestCase):
                def test_a(self):
                    pass

                def test_b(self):
                    print("last words", flush=True)
                    os._exit(3)

                def test_c(self):
                    pass
        """), parts=1)
        self.assertEqual((result.testsRun, len(result.errors)), (3, 2), self.output)
        self.assertRegex(self.output, r"ERROR: test_b \(test_dead\.T\.test_b\)\n(.*\n)+?.*during this test its process ended with 3\nlast words")
        self.assertRegex(self.output, r"ERROR: test_c \(test_dead\.T\.test_c\)\n(.*\n)+?.*did not run: its process ended with 3")

    def test_a_process_that_ends_badly_after_its_tests_fails_the_run(self):
        result = self.run_suites(self.suite("late", """
            import atexit


            class T(unittest.TestCase):
                def test_a(self):
                    atexit.register(os._exit, 4)
        """))
        self.assertFalse(result.wasSuccessful())
        self.assertIn("ended with 4 after its last test", self.output)

    def test_a_test_that_hangs_is_stopped_with_its_children_at_the_limit(self):
        mark = self.test_home / "mark"
        started = time.monotonic()
        result = self.run_suites(self.suite("hangs", f"""
            import subprocess


            class T(unittest.TestCase):
                def test_a(self):
                    child = "import time; time.sleep(6); open({str(mark)!r}, 'w')"
                    subprocess.run([sys.executable, "-c", child])
        """), limit=3)
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(len(result.errors), 1, self.output)
        self.assertIn("during this test its process was stopped at its limit of 3 s", self.output)
        time.sleep(max(0, started + 8 - time.monotonic()))
        self.assertFalse(mark.exists(), "a child of the test outlived it")

    def test_a_class_that_is_not_set_up_fails_with_its_tests_and_a_skipped_one_skips_them(self):
        result = self.run_suites(self.suite("classes", """
            class Broken(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise OSError("no fixture")

                def test_a(self):
                    pass


            class Elsewhere(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("another OS")

                def test_a(self):
                    pass
        """))
        self.assertEqual((len(result.errors), [reason for _, reason in result.skipped]), (2, ["another OS"]), self.output)
        self.assertIn("OSError: no fixture", self.output)
        self.assertIn("did not run: setUpClass (test_classes.Broken)", self.output)

    def test_a_module_that_cannot_be_imported_fails(self):
        result = self.run_suites(self.suite("unloaded", "import no_such_module\n"))
        self.assertEqual((result.testsRun, len(result.errors)), (1, 1), self.output)
        self.assertIn("no_such_module", self.output)

    @unittest.skipIf(os.name == "nt", "a process on Windows gets no SIGTERM")
    def test_a_run_stopped_by_a_signal_sent_twice_leaves_no_process(self):
        folder = self.suite("stopped", f"""
            class T(unittest.TestCase):
                def test_a(self):
                    open({str(self.test_home)!r} + f"/pid-{{os.getpid()}}", "w").close()
                    time.sleep(30)

                test_b = test_c = test_a
        """)
        code = f"import unittest; from test_suites import SideBySide; unittest.TextTestRunner().run(SideBySide([{str(folder)!r}], 3))"
        process = subprocess.Popen([sys.executable, "-c", code], cwd=REPOSITORY, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait, 30)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 20
        while len(pids := [int(path.name[4:]) for path in self.test_home.glob("pid-*")]) < 3:
            self.assertLess(time.monotonic(), deadline, "the tests did not start")
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(15), 128 + signal.SIGTERM)
        for pid in pids:
            with self.assertRaises(ProcessLookupError, msg="a process of the run is still there"):
                os.kill(pid, 0)

    def test_the_usual_command_runs_the_tests_k_names(self):
        """`review_evidence.py` narrows its run on the base this way: `discover` with -k for each changed test module."""
        def discover(*arguments):
            return subprocess.run([sys.executable, "-m", "unittest", "discover", *arguments], cwd=REPOSITORY, capture_output=True,
                                  text=True, encoding="utf-8", timeout=100)
        few = discover("-k", "test_safe_quoting_passes", "-k", "test_every_external_command_has_a_time_limit")
        self.assertEqual(few.returncode, 0, few.stderr)
        self.assertIn("Ran 2 tests", few.stderr)
        self.assertIn("NO TESTS RAN", discover("-k", "*test_nothing_of_the_kind.*").stderr)

    def test_it_finds_what_the_two_suites_have(self):
        found = SideBySide()
        self.assertEqual(found.unloaded, [])
        apart = [SideBySide([suite]).countTestCases() for suite in SUITES]
        self.assertGreater(min(apart), 100)
        listed = sum(unittest.TestLoader().discover(str(suite)).countTestCases() for suite in SUITES)
        self.assertEqual((found.countTestCases(), sum(apart)), (listed, listed), "a test is found twice: a class with tests is "
                         "imported by name, or inherited by another one")


if __name__ == "__main__":
    unittest.main()
