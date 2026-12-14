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



@unittest.skipIf(os.name == "nt", "the hook is a bash script with fake programs")
class WindowsStepTest(PrePushFixture):
    """A push that changes hooks, the wizard or the setup scripts also runs the suites in the Windows VM; without one
    it warns and goes on."""

    def setUp(self):
        super().setUp()
        self.record("tests", "layers/core/hooks")
        bin_dir = Path(self.path.split(os.pathsep)[0])
        self.vm_log = bin_dir.parent / "vm.log"
        ssh = bin_dir / "ssh"
        ssh.write_text("#!/bin/bash\nexit ${FAKE_SSH:-0}\n")
        ssh.chmod(0o755)
        windows = self.repo / ".claude" / "skills" / "verify-ml-setup" / "scripts" / "windows.sh"
        windows.parent.mkdir(parents=True)
        windows.write_text(f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {self.vm_log}\nexit ${{FAKE_VM_EXIT:-0}}\n")
        windows.chmod(0o755)
        self.git("add", "-A")
        self.git("commit", "-qm", "the VM script")
        self.head = self.base = self.git("rev-parse", "HEAD").strip()
        self.record("tests", "layers/core/hooks")

    def change(self, path: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.record("tests", "layers/core/hooks")

    def push_change(self, **environment) -> subprocess.CompletedProcess:
        refs = f"refs/heads/feature {self.head} refs/heads/feature {self.base}\n"
        return subprocess.run(["bash", str(self.repo / ".githooks" / "publication-checks"), "origin",
                               "https://github.com/dsfox-idea/ml-setup.git"], cwd=self.repo, input=refs,
                              env={**{key: value for key, value in os.environ.items() if key != "VERIFY_WINDOWS"},
                                   "PATH": self.path, **environment}, capture_output=True, text=True, timeout=120)

    def vm_runs(self) -> list[str]:
        return self.vm_log.read_text().splitlines() if self.vm_log.exists() else []

    def test_a_hook_change_runs_the_windows_suites(self):
        self.change("layers/core/hooks/new_hook.py")
        result = self.push_change(VERIFY_WINDOWS="fox@vm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.vm_runs(), ["unit"])

    def test_failing_windows_suites_refuse_the_push(self):
        self.change("ml_setup/x.py")
        result = self.push_change(VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Windows VM", result.stderr)

    def test_without_a_vm_it_warns_and_pushes(self):
        self.change("setup.ps1")
        for environment in ({}, {"VERIFY_WINDOWS": "fox@vm", "FAKE_SSH": "255"}):
            with self.subTest(environment=environment):
                result = self.push_change(**environment)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Warning", result.stderr)
        self.assertEqual(self.vm_runs(), [])

    def test_every_pushed_revision_that_touches_windows_is_checked(self):
        self.change("setup.ps1")
        windows_change = self.head
        self.git("checkout", "-q", "-b", "docs", self.base)
        self.change("docs/notes.md")
        refs = (f"refs/heads/feature {windows_change} refs/heads/feature {self.base}\n"
                f"refs/heads/docs {self.head} refs/heads/docs {self.base}\n")
        result = subprocess.run(["bash", str(self.repo / ".githooks" / "publication-checks"), "origin",
                                 "https://github.com/dsfox-idea/ml-setup.git"], cwd=self.repo, input=refs,
                                env={**os.environ, "PATH": self.path, "VERIFY_WINDOWS": "fox@vm", "FAKE_VM_EXIT": "1"},
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 1, "the setup.ps1 branch was not checked")
        self.assertIn(windows_change[:10], result.stderr)

    def test_other_changes_need_no_vm(self):
        self.change("docs/notes.md")
        result = self.push_change(VERIFY_WINDOWS="fox@vm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.vm_runs(), [])
        self.assertNotIn("Warning", result.stderr)

if __name__ == "__main__":
    unittest.main()
