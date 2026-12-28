"""Both suites of the repository in one command, dealt out to several processes:

    uv run --no-project --python 3.12 python -m unittest discover [-k name]

`discover` in the root of the repository finds this file only. unittest reports as for one process: every test
counts, a failed one is named with its traceback. A test that was found and has no result fails the run too, with
the reason: its process ended or hung, or its class was not set up. One suite runs in one process as always:
`python -m unittest discover -s tests`.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from fnmatch import fnmatchcase
from pathlib import Path

from ml_setup.runner import kill_tree

REPOSITORY = Path(__file__).resolve().parent
SUITES = (REPOSITORY / "tests", REPOSITORY / "layers" / "core" / "hooks")
PROCESSES = max(2, (os.cpu_count() or 2) * 3 // 4)  # the machine stays usable, and tests with time limits keep them
PARTS = PROCESSES * 4  # a process that got the slow tests leaves the other parts to its neighbours
LIMIT = 300  # seconds for one part
__unittest = True  # unittest leaves the frames of this module out of a traceback


class Recorder(unittest.TestResult):
    """In the process of a part: writes each start, result and end at once, so an end of the process loses nothing."""

    def __init__(self, report):
        super().__init__()
        self.report = report

    def record(self, event: str, test, text: str = "") -> None:
        self.report.write(json.dumps([event, test.id(), text]) + "\n")
        self.report.flush()

    def startTest(self, test):
        super().startTest(test)
        self.record("start", test)

    def stopTest(self, test):
        super().stopTest(test)
        self.record("end", test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.record("pass", test)

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.record("expected", test, self.expectedFailures[-1][1])

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.record("skip", getattr(test, "test_case", test), reason)  # a skipped subtest: its test has no other result

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.record("failure", test, self.failures[-1][1])

    def addError(self, test, err):
        super().addError(test, err)
        self.record("error", test, self.errors[-1][1])

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            kind, found = ("failure", self.failures) if issubclass(err[0], test.failureException) else ("error", self.errors)
            self.record(kind, test, f"{subtest}\n{found[-1][1]}")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.record("failure", test, "unexpected success")


class Outcome(unittest.TestCase):
    """What a part said about one test, told to the runner of this process."""

    def __init__(self, name: str, kind: str = "pass", text: str = ""):
        super().__init__()
        self.name, self.kind, self.text = name, kind, text

    def id(self) -> str:
        return self.name

    def __str__(self) -> str:
        return f"{self.name.rpartition('.')[2]} ({self.name})"

    def runTest(self) -> None:
        if self.kind == "skip":
            self.skipTest(self.text)
        if self.kind == "failure":
            self.fail(self.text)
        if self.kind == "error":
            raise RuntimeError(self.text)

    def run(self, result=None):
        if self.kind != "expected":
            return super().run(result)
        result.startTest(self)
        result.addExpectedFailure(self, (AssertionError, AssertionError(self.text), None))
        result.stopTest(self)
        return result


def outcomes(names: list[str], events: list[list[str]], ending: str, output: str) -> list[Outcome]:
    """One outcome for every test of the part, and one more for each problem outside them. `ending` says how the
    process ended when that was not by itself with every result written."""
    said: dict[str, list[tuple[str, str]]] = {}
    for event, name, text in events:
        said.setdefault(name, []).append((event, text))
    outside = {name: lines for name, lines in said.items() if name not in set(names)}  # setUpClass (module.Class)
    found = []
    for name in names:
        lines = said.get(name, [])
        kinds = [event for event, _ in lines]
        text = "\n".join(text for _, text in lines if text)
        kind = next((kind for kind in ("error", "failure", "skip", "expected", "pass") if kind in kinds), None)
        if kind and "end" in kinds:
            found.append(Outcome(name, kind, text))
        elif "end" in kinds:
            found.append(Outcome(name, "error", "the test ended without a result"))
        elif "start" in kinds:
            found.append(Outcome(name, "error", f"{text}\nduring this test {ending or 'its process stopped'}\n{output}".strip()))
        else:
            place = next((key for key in outside if name.startswith(key.partition("(")[2].rstrip(")") + ".")), None)
            if place and outside[place][0][0] == "skip":
                found.append(Outcome(name, "skip", outside[place][0][1]))
            else:
                found.append(Outcome(name, "error", f"did not run: {place or ending or 'its process gave no result'}"))
    found += [Outcome(name, event, text) for name, lines in outside.items() for event, text in lines if event != "skip"]
    if ending and not any(outcome.kind in ("error", "failure") for outcome in found):
        found.append(Outcome(f"the process of {names[0]} and {len(names) - 1} more", "error", f"{ending} after its last test\n{output}"))
    return found


class SideBySide(unittest.TestSuite):
    def __init__(self, suites=SUITES, processes: int = PROCESSES, parts: int = PARTS, limit: float = LIMIT,
                 patterns: list[str] | None = None):
        super().__init__()
        self.suites, self.processes, self.parts, self.limit = [str(suite) for suite in suites], processes, parts, limit
        self.names: list[str] = []
        self.unloaded: list[unittest.TestCase] = []  # a module that cannot be imported: unittest makes a failing test of it
        for suite in self.suites:
            self.find(unittest.TestLoader().discover(suite))
        # A class imported by another module is found there again.
        self.names = [name for name in dict.fromkeys(self.names)
                      if patterns is None or any(fnmatchcase(name, pattern) for pattern in patterns)]
        self.running: set[subprocess.Popen] = set()
        self.stopped = False
        self.lock = threading.Lock()

    def find(self, suite: unittest.TestSuite) -> None:
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                self.find(item)
            elif type(item).__module__ == "unittest.loader":
                self.unloaded.append(item)
            else:
                self.names.append(item.id())

    def countTestCases(self) -> int:
        return len(self.names) + len(self.unloaded)

    def run(self, result, debug=False):
        for test in self.unloaded:
            test(result)
        count = min(len(self.names), self.parts)
        parts = [self.names[index::count] for index in range(count)]
        # A stopped run ends its processes too: they are in groups of their own. The signal may come twice (`timeout`
        # and `uv run` both pass it on), and the second one must not cut the cleanup short.
        before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}

        def stop(number, _frame):
            for each in before:
                signal.signal(each, signal.SIG_IGN)
            raise KeyboardInterrupt if number == signal.SIGINT else SystemExit(128 + number)

        for number in before:
            signal.signal(number, stop)
        pool = ThreadPoolExecutor(self.processes)
        try:
            for done in as_completed([pool.submit(self.part, names) for names in parts]):
                for outcome in done.result():
                    outcome(result)
        finally:
            with self.lock:
                self.stopped = True
                for process in self.running:
                    kill_tree(process)
            pool.shutdown(cancel_futures=True)
            for number, handler in before.items():
                signal.signal(number, handler)
        return result

    def part(self, names: list[str]) -> list[Outcome]:
        with tempfile.TemporaryDirectory() as folder:
            report, output = Path(folder) / "report", Path(folder) / "output"
            report.touch()
            with output.open("wb") as out:
                with self.lock:
                    if self.stopped:
                        return []
                    process = subprocess.Popen([sys.executable, "-m", "test_suites", str(report), *self.suites], cwd=REPOSITORY,
                                               stdin=subprocess.PIPE, stdout=out, stderr=out, start_new_session=os.name != "nt")
                    self.running.add(process)
                try:
                    process.communicate("\n".join(names).encode(), timeout=self.limit)
                    ending = f"its process ended with {process.returncode}" if process.returncode else ""
                except subprocess.TimeoutExpired:
                    kill_tree(process)
                    process.wait(30)
                    ending = f"its process was stopped at its limit of {self.limit:g} s"
                finally:
                    with self.lock:
                        self.running.discard(process)
            events = [json.loads(line) for line in report.read_text(encoding="utf-8").split("\n")[:-1]]  # whole lines only
            return outcomes(names, events, ending, output.read_bytes()[-2000:].decode("utf-8", "replace"))


def load_tests(loader, _tests, _pattern) -> unittest.TestSuite:
    return SideBySide(patterns=loader.testNamePatterns)


def run_part(report: str, suites: list[str]) -> None:
    names = sys.stdin.read().split("\n")
    sys.path[:0] = suites
    with open(report, "a", encoding="utf-8") as file:
        unittest.TestLoader().loadTestsFromNames(names).run(Recorder(file))


if __name__ == "__main__":
    run_part(sys.argv[1], sys.argv[2:])
