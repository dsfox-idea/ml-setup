"""The pre-push checks run a suite only when no passing run of it on the pushed commit is on record."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
HOOKS = REPOSITORY / "layers" / "core" / "hooks"
sys.path.insert(0, str(HOOKS))

from test_support import HermeticTest  # noqa: E402

import review_evidence  # noqa: E402

RUNNER = ["uv", "run", "--no-project", "--python", "3.12", "python", "-m", "unittest", "discover", "-s"]
SUITES = ("tests", "layers/core/hooks")
FAKE_UV = """#!/bin/bash
# uv for the test: the receipt lookup runs with this Python, a suite run is only logged.
if [[ "$*" == *tested.py* ]]; then
  shift 5
  exec "{python}" "$@"
fi
printf '%s\\n' "$*" >> "{log}"
exit "${{FAKE_EXIT:-0}}"
"""


class PrePushFixture(HermeticTest):
    """A copy of the hooks in a temporary repository, with a fake uv that logs the suites it is asked to run."""

    real_programs = ("git", "bash")

    def setUp(self):
        super().setUp()
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        self.repo = temp / "repo"
        shutil.copytree(REPOSITORY / ".githooks", self.repo / ".githooks")
        shutil.copytree(HOOKS, self.repo / "layers" / "core" / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.head = self.git("rev-parse", "HEAD").strip()
        bin_dir = temp / "bin"
        bin_dir.mkdir()
        self.log = temp / "uv.log"
        uv = bin_dir / "uv"
        uv.write_text(FAKE_UV.format(python=sys.executable, log=self.log))
        uv.chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def git(self, *argv: str) -> str:
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *argv], cwd=self.repo, check=True,
                              capture_output=True, text=True, timeout=60).stdout

    def record(self, *suites: str, commit: str | None = None, clean: bool = True, exit_code: int = 0) -> None:
        for suite in suites:
            review_evidence.ReceiptStore().add_test(commit or self.head, {
                "kind": "test", "head": commit or self.head, "command": [*RUNNER, suite], "cwd": str(self.repo),
                "exit_code": exit_code, "clean": clean})
            time.sleep(0.01)  # receipts are named by the millisecond

    def push(self, pushed: str | None = None, fail: bool = False) -> subprocess.CompletedProcess:
        refs = f"refs/heads/feature {pushed or self.head} refs/heads/feature {'0' * 40}\n"
        environment = {**{key: value for key, value in os.environ.items() if key != "VERIFY_WINDOWS"}, "PATH": self.path,
                       **({"FAKE_EXIT": "1"} if fail else {})}
        return subprocess.run(["bash", str(self.repo / ".githooks" / "publication-checks"), "origin",
                               "https://github.com/dsfox-idea/ml-setup.git"], cwd=self.repo, input=refs, env=environment,
                              capture_output=True, text=True, timeout=120)

    def suite_runs(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@unittest.skipIf(os.name == "nt", "the hook is a bash script; a fake uv without .exe is not found on Windows")
class PublicationChecksTest(PrePushFixture):

    def test_a_suite_with_a_passing_receipt_of_the_pushed_commit_is_not_run_again(self):
        self.record(*SUITES)
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.suite_runs(), [])
        self.assertIn("reused test receipt", result.stderr)

    def test_a_suite_runs_without_a_matching_receipt(self):
        self.record("tests")
        self.record("layers/core/hooks", exit_code=1)
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.suite_runs()), 1, "only the suite without a passing receipt runs")
        self.assertIn("layers/core/hooks", self.suite_runs()[0])

    def test_a_dirty_copy_or_another_commit_runs_every_suite(self):
        self.record(*SUITES)
        (self.repo / "stray.txt").write_text("x\n")
        self.assertEqual(self.push().returncode, 0)
        self.assertEqual(len(self.suite_runs()), 2, "a dirty copy")
        (self.repo / "stray.txt").unlink()
        self.log.unlink()
        self.assertEqual(self.push(pushed="1" * 40).returncode, 0)
        self.assertEqual(len(self.suite_runs()), 2, "a pushed commit that is not HEAD")

    def test_a_receipt_of_another_command_or_a_dirty_run_does_not_count(self):
        review_evidence.ReceiptStore().add_test(self.head, {"kind": "test", "head": self.head, "cwd": str(self.repo),
                                                            "command": ["python3", "-m", "unittest", "discover", "-s", "tests"],
                                                            "exit_code": 0, "clean": True})
        time.sleep(0.01)
        self.record("layers/core/hooks", clean=False)
        self.push()
        self.assertEqual(len(self.suite_runs()), 2)

    def test_a_later_failure_of_the_same_suite_wins_over_an_earlier_pass(self):
        self.record(*SUITES)
        self.record("tests", exit_code=1)
        self.push()
        self.assertEqual(len(self.suite_runs()), 1)
        self.assertIn("discover -s tests", self.suite_runs()[0])

    def test_a_failing_suite_refuses_the_push(self):
        result = self.push(fail=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Refusing push: wizard tests fail.", result.stderr)



FAKE_GH = """#!/bin/bash
# gh for the test: the repository is o/r, every commit is on GitHub, a status is logged as "<commit> <state> <text>".
[[ -n "${FAKE_GH_FAIL:-}" ]] && exit 1
[[ -n "${FAKE_GH_POST_FAIL:-}" && "$*" == "api -X POST"* ]] && exit 1
case "$*" in
  "repo view"*) echo o/r ;;
  "api -X POST repos/o/r/statuses/"*)
    commit=${4#repos/o/r/statuses/}
    for argument in "$@"; do
      case "$argument" in state=*) state=${argument#state=} ;; description=*) text=${argument#description=} ;; esac
    done
    printf '%s %s %s\\n' "$commit" "$state" "$text" >> "{log}" ;;
esac
exit 0
"""
FAKE_WINDOWS = """#!/bin/bash
# windows.sh for the test: logs the scenario and the commit, takes FAKE_VM_SLEEP seconds, ends with FAKE_VM_EXIT.
[[ -n "${FAKE_VM_LOST:-}" ]] && { echo "no SSH to the VM"; exit 1; }
printf '%s %s\\n' "$1" "$VERIFY_COMMIT" >> "{log}"
sleep "${FAKE_VM_SLEEP:-0}"
printf 'end %s\\n' "$VERIFY_COMMIT" >> "{log}"
if [[ "${FAKE_VM_EXIT:-0}" != 0 ]]; then echo "unit wizard 0"; echo "unit hooks 1"; exit 1; fi
echo "unit wizard 0"; echo "unit hooks 0"
"""


@unittest.skipIf(os.name == "nt", "the hook is a bash script with fake programs")
class WindowsStepTest(PrePushFixture):
    """A push that changes hooks, the wizard or the setup scripts starts the suites in the Windows VM in the background
    and goes on; the commit status "windows" carries the result. Other pushes get a passing status at once."""

    def setUp(self):
        super().setUp()
        bin_dir = Path(self.path.split(os.pathsep)[0])
        self.temp = bin_dir.parent
        self.vm_log, self.gh_log, self.open_log = self.temp / "vm.log", self.temp / "gh.log", self.temp / "open.log"
        self.vm_up = self.temp / "vm-up"
        programs = {
            "gh": FAKE_GH.replace("{log}", str(self.gh_log)),
            # The VM answers when it is up: FAKE_SSH=0, or after `open` started it.
            "ssh": f"#!/bin/bash\n[[ \"${{FAKE_SSH:-0}}\" == 0 || -e {self.vm_up} ]] && exit 0\nexit 255\n",
            "open": f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {self.open_log}\n[[ -n \"${{FAKE_VM_BOOTS:-}}\" ]] && touch {self.vm_up}\nexit 0\n",
            "osascript": f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {self.temp / 'notes.log'}\nexit 0\n",
            "fake-windows.sh": FAKE_WINDOWS.replace("{log}", str(self.vm_log)),
        }
        for name, text in programs.items():
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        self.environment = {"VERIFY_WINDOWS_SCRIPT": str(bin_dir / "fake-windows.sh"),
                            "WINDOWS_CHECK_STATE": str(self.temp / "state"), "WINDOWS_CHECK_LOGS": str(self.temp / "logs"),
                            "WINDOWS_CHECK_STEP": "1", "WINDOWS_CHECK_WAIT": "2"}
        self.head = self.base = self.git("rev-parse", "HEAD").strip()
        # main as the remote has it: what a push changes is told against it
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def change(self, path: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{time.time()}\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.record("tests", "layers/core/hooks")

    def push_change(self, refs: str | None = None, **environment) -> subprocess.CompletedProcess:
        refs = refs or f"refs/heads/feature {self.head} refs/heads/feature {self.base}\n"
        return subprocess.run(["bash", str(self.repo / ".githooks" / "publication-checks"), "origin",
                               "https://github.com/dsfox-idea/ml-setup.git"], cwd=self.repo, input=refs,
                              env={**{key: value for key, value in os.environ.items() if key != "VERIFY_WINDOWS"},
                                   "PATH": self.path, **self.environment, **environment},
                              capture_output=True, text=True, timeout=120)

    def statuses(self, commit: str) -> list[str]:
        lines = self.gh_log.read_text().splitlines() if self.gh_log.exists() else []
        return [line.split(" ", 2)[1] + " " + line.split(" ", 2)[2] for line in lines if line.startswith(commit)]

    def final(self, commit: str, timeout: float = 20) -> str:
        """The status a background run ends with."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            done = [status for status in self.statuses(commit) if not status.startswith("pending")]
            if done:
                return done[-1]
            time.sleep(0.2)
        self.fail(f"no final status for {commit[:10]}: {self.statuses(commit)}")

    def vm_runs(self) -> list[str]:
        return self.vm_log.read_text().splitlines() if self.vm_log.exists() else []

    def test_a_hook_change_is_checked_in_the_background_and_the_push_does_not_wait(self):
        self.change("layers/core/hooks/new_hook.py")
        started = time.time()
        result = self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_VM_SLEEP="3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.time() - started, 3, "the push waited for the VM")
        self.assertIn("background", result.stderr)
        self.assertEqual(self.final(self.head), "success The suites pass on Windows")
        self.assertEqual(self.statuses(self.head)[:2], ["pending Waiting for the Windows VM", "pending Running the suites in the Windows VM"])
        self.assertEqual(self.vm_runs(), [f"unit {self.head}", f"end {self.head}"])

    def test_failing_windows_suites_fail_the_status_not_the_push(self):
        self.change("ml_setup/x.py")
        result = self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.final(self.head), "failure The suites fail on Windows: hooks")

    def test_a_vm_that_is_off_is_started_and_one_that_never_answers_is_an_error(self):
        self.change("setup.ps1")
        self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_SSH="255")
        self.assertIn("did not answer", self.final(self.head))
        self.assertEqual(self.open_log.read_text().split(), ["utm://start?name=win-verify"])
        self.change("setup.sh")
        self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_SSH="255", FAKE_VM_BOOTS="1")
        self.assertEqual(self.final(self.head), "success The suites pass on Windows")

    def test_runs_wait_their_turn_on_the_vm_and_each_commit_gets_its_result(self):
        self.change("setup.ps1")
        first = self.head
        self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_VM_SLEEP="2")
        self.change("setup.sh")
        self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_VM_SLEEP="2")
        self.assertEqual(self.final(first), "success The suites pass on Windows")
        self.assertEqual(self.final(self.head), "success The suites pass on Windows")
        runs = self.vm_runs()
        self.assertEqual(len(runs), 4)
        for start in (0, 2):  # one run ends before the next starts
            self.assertEqual(runs[start].split()[1], runs[start + 1].split()[1], runs)

    def test_a_docs_commit_after_a_windows_change_on_the_branch_is_checked(self):
        self.change("setup.ps1")
        self.change("docs/notes.md")
        self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1")
        self.assertEqual(self.final(self.head), "failure The suites fail on Windows: hooks")

    def test_suites_that_never_started_are_an_error_not_a_failure(self):
        self.change("setup.ps1")
        self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_VM_LOST="1")
        self.assertTrue(self.final(self.head).startswith("error The suites did not start"), self.statuses(self.head))

    def test_a_result_github_did_not_take_is_said_in_the_notification(self):
        self.change("setup.ps1")
        self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_GH_POST_FAIL="1")
        notes = self.temp / "notes.log"
        deadline = time.time() + 30
        while not (notes.exists() and notes.read_text()) and time.time() < deadline:
            time.sleep(0.2)
        self.assertIn("did not reach GitHub", notes.read_text())

    def test_without_a_vm_it_warns_and_sets_no_status(self):
        self.change("setup.ps1")
        result = self.push_change()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Warning", result.stderr)
        time.sleep(1)
        self.assertEqual(self.statuses(self.head), [])
        self.assertEqual(self.vm_runs(), [])

    def test_github_out_of_reach_does_not_stop_the_push(self):
        self.change("setup.ps1")
        result = self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_GH_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh does not see the GitHub repository", result.stderr)
        self.assertNotIn("checked in the background", result.stderr)

    def test_other_changes_pass_at_once_without_the_vm(self):
        self.change("docs/notes.md")
        result = self.push_change(VERIFY_WINDOWS="fox@vm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.final(self.head), "success Does not touch what differs on Windows")
        self.assertEqual(self.vm_runs(), [])
        self.assertNotIn("Warning", result.stderr)

    def test_every_pushed_revision_gets_its_own_status(self):
        self.change("setup.ps1")
        windows_change = self.head
        self.git("checkout", "-q", "-b", "docs", self.base)
        self.change("docs/notes.md")
        refs = (f"refs/heads/feature {windows_change} refs/heads/feature {self.base}\n"
                f"refs/heads/docs {self.head} refs/heads/docs {self.base}\n")
        result = self.push_change(refs=refs, VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.final(windows_change), "failure The suites fail on Windows: hooks")
        self.assertEqual(self.final(self.head), "success Does not touch what differs on Windows")


if __name__ == "__main__":
    unittest.main()
