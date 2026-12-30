"""The pre-push checks run the suites only when no passing run of them on the pushed commit is on record."""

from __future__ import annotations

import os
import re
import shutil
import signal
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

RUNNER = ["uv", "run", "--no-project", "--python", "3.12", "python", "-m", "unittest", "discover"]
FAKE_UV = """#!/bin/bash
# uv for the test: the receipt lookup runs with this Python, a run of the suites is only logged.
if [[ "$*" == *tested.py* ]]; then
  shift 5
  exec "{python}" "$@"
fi
printf '%s\\n' "$*" >> "{log}"
[[ -z "${{FAKE_EXIT:-}}" ]] || printf 'ERROR: test_one (a.B.test_one)\\na traceback\\nERROR: test_one (a.B.test_one)\\n' >&2
exit "${{FAKE_EXIT:-0}}"
"""


class PrePushFixture(HermeticTest):
    """A copy of the hooks in a temporary repository, with a fake uv that logs the runs it is asked for."""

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
        gitleaks = bin_dir / "gitleaks"  # the machine's own may be too old to know `gitleaks git`
        gitleaks.write_text("#!/bin/sh\nexit 0\n")
        gitleaks.chmod(0o755)
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def git(self, *argv: str) -> str:
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *argv], cwd=self.repo, check=True,
                              capture_output=True, text=True, timeout=60).stdout

    def record(self, command: list[str] = RUNNER, clean: bool = True, exit_code: int = 0) -> None:
        review_evidence.ReceiptStore().add_test(self.head, {
            "kind": "test", "head": self.head, "command": command, "cwd": str(self.repo), "exit_code": exit_code, "clean": clean})
        time.sleep(0.01)  # receipts are named by the millisecond

    DELETION = f"(delete) {'0' * 40} refs/heads/old {'1' * 40}\n"

    def push(self, pushed: str | None = None, fail: bool = False, refs: str | None = None,
             url: str = "https://github.com/dsfox-idea/ml-setup.git") -> subprocess.CompletedProcess:
        refs = refs or f"refs/heads/feature {pushed or self.head} refs/heads/feature {'0' * 40}\n"
        environment = {**{key: value for key, value in os.environ.items() if key != "VERIFY_WINDOWS"}, "PATH": self.path,
                       **({"FAKE_EXIT": "1"} if fail else {})}
        return subprocess.run(["bash", str(self.repo / ".githooks" / "publication-checks"), "origin",
                               url], cwd=self.repo, input=refs, env=environment,
                              capture_output=True, text=True, timeout=120)

    def runs(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@unittest.skipIf(os.name == "nt", "the hook is a bash script; a fake uv without .exe is not found on Windows")
class PublicationChecksTest(PrePushFixture):

    def test_suites_with_a_passing_receipt_of_the_pushed_commit_are_not_run_again(self):
        self.record()
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs(), [])
        self.assertIn("reused the test receipt", result.stderr)

    def test_without_a_receipt_both_suites_run_in_one_command(self):
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs(), [" ".join(RUNNER[1:])])

    def test_a_dirty_copy_or_another_commit_runs_the_suites(self):
        self.record()
        (self.repo / "stray.txt").write_text("x\n")
        self.assertEqual(self.push().returncode, 0)
        self.assertEqual(len(self.runs()), 1, "a dirty copy")
        (self.repo / "stray.txt").unlink()
        self.log.unlink()
        self.assertEqual(self.push(pushed="1" * 40).returncode, 0)
        self.assertEqual(len(self.runs()), 1, "a pushed commit that is not HEAD")

    def test_a_receipt_of_another_command_or_a_dirty_run_does_not_count(self):
        for receipt in ({"command": [*RUNNER, "-s", "tests"]}, {"clean": False}):
            with self.subTest(receipt=receipt):
                self.log.unlink(missing_ok=True)
                self.record(**receipt)
                self.push()
                self.assertEqual(len(self.runs()), 1)

    def test_a_later_failure_wins_over_an_earlier_pass(self):
        self.record()
        self.record(exit_code=1)
        self.push()
        self.assertEqual(len(self.runs()), 1)

    def test_a_push_that_only_deletes_branches_runs_nothing(self):
        result = self.push(refs=self.DELETION * 2, fail=True)
        self.assertEqual((result.returncode, self.runs()), (0, []), result.stderr)
        self.assertEqual(self.push(refs=self.DELETION, url="https://github.com/someone/else.git").returncode, 1)

    def test_a_deletion_beside_a_pushed_commit_runs_the_suites(self):
        sent = f"refs/heads/feature {self.head} refs/heads/feature {'0' * 40}\n"
        for refs in (self.DELETION + sent, sent + self.DELETION):
            with self.subTest(refs=refs.split()[0]):
                self.log.unlink(missing_ok=True)
                self.assertEqual(self.push(refs=refs).returncode, 0)
                self.assertEqual(len(self.runs()), 1)

    def test_a_source_with_spaces_is_no_deletion(self):
        """git gives the source as it was typed: `HEAD^{/Fix 0 bugs}`."""
        sent = f"HEAD^{{/Fix 0 bugs}} {self.head} refs/heads/feature {'0' * 40}\n"
        self.assertEqual(self.push(refs=sent, fail=True).returncode, 1)
        self.assertEqual(len(self.runs()), 1)
        tag = f"HEAD^{{/Fix 0 bugs}} {self.head} refs/tags/v9.9.9 {'0' * 40}\n"
        self.assertIn("no passing Windows run", self.push(refs=tag).stderr)
        self.assertEqual(self.push(refs=f"(delete) {'0' * 40}\n").returncode, 1, "a line it cannot read")

    def test_failing_suites_refuse_the_push(self):
        result = self.push(fail=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Refusing push: the tests fail.", result.stderr)
        self.assertEqual(result.stderr.count("ERROR: test_one (a.B.test_one)"), 1, "the failed tests are named once")
        output = Path(result.stderr.rpartition("The whole output: ")[2].strip())
        self.addCleanup(output.unlink)
        self.assertIn("a traceback", output.read_text())



FAKE_GH = """#!/bin/bash
# gh for the test: the repository is o/r, every commit is on GitHub, a status is logged as "<commit> <state> <text>".
[[ -n "${FAKE_GH_FAIL:-}" ]] && exit 1
[[ -n "${FAKE_GH_POST_FAIL:-}" && "$*" == "api -X POST"* ]] && exit 1
[[ -n "${FAKE_GH_LOSES:-}" && "$*" == "api -X POST"*" state=$FAKE_GH_LOSES "* ]] && exit 1
case "$*" in
  "repo view"*) echo o/r ;;
  "api --paginate repos/o/r/commits/"*"/statuses"*)  # newest first, as GitHub lists them; the --jq filter applied
    commit=${3#repos/o/r/commits/}; commit=${commit%/statuses}
    grep "^$commit " "{log}" 2>/dev/null | sed '1!G;h;$!d' | cut -d' ' -f2- \
      | grep -v '^pending ' ;;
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
# While the file FAKE_VM_HOLD is there the suites go on, 30 seconds at most.
[[ -n "${FAKE_VM_LOST:-}" ]] && { echo "no SSH to the VM"; exit 1; }
printf '%s %s\\n' "$1" "$VERIFY_COMMIT" >> "{log}"
sleep "${FAKE_VM_SLEEP:-0}"
for _ in {1..300}; do [[ -e "${FAKE_VM_HOLD:-}" ]] || break; sleep 0.1; done
printf 'end %s\\n' "$VERIFY_COMMIT" >> "{log}"
echo "unit suites ${FAKE_VM_EXIT:-0}"
[[ "${FAKE_VM_EXIT:-0}" == 0 ]]
"""


@unittest.skipIf(os.name == "nt", "the hook is a bash script with fake programs")
class WindowsFixture(PrePushFixture):
    """The suites run in the Windows VM only for a release tag (.githooks/release, which runs windows-check): any other
    push neither waits for them nor sets a status. A v-tag reaches GitHub only on a commit with a passing run."""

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
        self.record()

    def push_change(self, refs: str | None = None, **environment) -> subprocess.CompletedProcess:
        refs = refs or f"refs/heads/feature {self.head} refs/heads/feature {self.base}\n"
        return subprocess.run(["bash", str(self.repo / ".githooks" / "publication-checks"), "origin",
                               "https://github.com/dsfox-idea/ml-setup.git"], cwd=self.repo, input=refs,
                              env={**{key: value for key, value in os.environ.items() if key != "VERIFY_WINDOWS"},
                                   "PATH": self.path, **self.environment, **environment},
                              capture_output=True, text=True, timeout=120)

    def check(self, *arguments: str, **environment) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.repo / ".githooks" / "windows-check"), *arguments], cwd=self.repo,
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

@unittest.skipIf(os.name == "nt", "the hook is a bash script with fake programs")
class WindowsStepTest(WindowsFixture):
    def test_a_push_runs_nothing_on_windows_and_claims_nothing(self):
        """A commit no Windows run saw has no status "windows"."""
        gh = Path(self.path.split(os.pathsep)[0]) / "gh"
        calls = self.temp / "gh-calls.log"
        gh.write_text(gh.read_text().replace("#!/bin/bash\n", f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {calls}\n", 1))
        self.change("layers/core/hooks/new_hook.py")
        result = self.push_change(VERIFY_WINDOWS="fox@vm")
        self.assertEqual(result.returncode, 0, result.stderr)
        time.sleep(1.5)  # the mark was set by a background process
        self.assertEqual((self.vm_runs(), self.statuses(self.head), calls.exists()), ([], [], False))

    def test_a_release_tag_goes_only_onto_a_commit_with_a_passing_windows_run(self):
        self.change("setup.ps1")
        self.git("tag", "-a", "v0.2.0", "-m", "v0.2.0")
        tag = self.git("rev-parse", "v0.2.0").strip()
        refs = f"refs/tags/v0.2.0 {tag} refs/tags/v0.2.0 {'0' * 40}\n"
        refused = self.push_change(refs=refs)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(".githooks/release", refused.stderr)
        self.check("--status", self.head, "success", "Set by hand")
        self.assertEqual(self.push_change(refs=refs).returncode, 1, "a status of something else is no Windows run")
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm")
        allowed = self.push_change(refs=refs)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(self.statuses(self.head)[-1], "success The suites pass on Windows", "the tag push sets no status")
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1")
        self.assertEqual(self.push_change(refs=refs).returncode, 1, "a later failing run wins over an earlier pass")

    # windows-check itself: the release runs it on the commit it tags.
    def test_a_check_runs_in_the_background_and_sets_the_result(self):
        self.change("layers/core/hooks/new_hook.py")
        hold = self.temp / "hold"
        hold.touch()
        result = self.check(self.head, VERIFY_WINDOWS="fox@vm", FAKE_VM_HOLD=str(hold))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("background", result.stderr)
        self.assertNotIn(f"end {self.head}", self.vm_runs(), "it returned before the suites were done")
        hold.unlink()
        self.assertEqual(self.final(self.head), "success The suites pass on Windows")
        self.assertEqual(self.statuses(self.head)[:2], ["pending Waiting for the Windows VM", "pending Running the suites in the Windows VM"])
        self.assertEqual(self.vm_runs(), [f"unit {self.head}", f"end {self.head}"])
        self.assertEqual(self.check("--passed", self.head).returncode, 0)

    def test_failing_windows_suites_fail_the_status(self):
        self.change("ml_setup/x.py")
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1")
        self.assertEqual(self.final(self.head), "failure The suites fail on Windows")
        self.assertEqual(self.check("--passed", self.head).returncode, 1)

    def test_a_vm_that_is_off_is_started_and_one_that_never_answers_is_an_error(self):
        self.change("setup.ps1")
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", FAKE_SSH="255")
        self.assertIn("did not answer", self.final(self.head))
        self.assertEqual(self.open_log.read_text().split(), ["utm://start?name=win-verify"])
        self.change("setup.sh")
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", FAKE_SSH="255", FAKE_VM_BOOTS="1")
        self.assertEqual(self.final(self.head), "success The suites pass on Windows")

    def test_runs_wait_their_turn_on_the_vm_and_each_commit_gets_its_result(self):
        self.change("setup.ps1")
        first = self.head
        self.check(first, VERIFY_WINDOWS="fox@vm", FAKE_VM_SLEEP="2")
        self.change("setup.sh")
        self.check(self.head, VERIFY_WINDOWS="fox@vm", FAKE_VM_SLEEP="2")
        self.assertEqual(self.final(first), "success The suites pass on Windows")
        self.assertEqual(self.final(self.head), "success The suites pass on Windows")
        runs = self.vm_runs()
        self.assertEqual(len(runs), 4)
        for start in (0, 2):  # one run ends before the next starts
            self.assertEqual(runs[start].split()[1], runs[start + 1].split()[1], runs)

    def test_a_run_ends_with_its_own_result(self):
        self.change("setup.ps1")
        cases = [({}, 0), ({"FAKE_VM_EXIT": "1"}, 1), ({"FAKE_VM_LOST": "1"}, 1), ({"FAKE_SSH": "255"}, 1),
                 ({"FAKE_GH_FAIL": "1", "WINDOWS_CHECK_ARRIVAL": "0"}, 1)]
        for environment, code in cases:
            with self.subTest(environment=environment):
                self.assertEqual(self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", **environment).returncode, code)

    def test_every_run_says_how_it_ended(self):
        self.change("setup.ps1")
        cases = [({}, "success: The suites pass on Windows (set on GitHub)"),
                 ({"FAKE_VM_EXIT": "1"}, "failure: The suites fail on Windows (set on GitHub)"),
                 ({"FAKE_SSH": "255", "FAKE_GH_LOSES": "error"}, "(not on GitHub)")]
        for environment, ending in cases:
            with self.subTest(environment=environment):
                last = self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", **environment).stdout.splitlines()[-1]
                self.assertTrue(last.endswith(ending), last)
                self.assertIn(self.head[:10], last)

    def test_the_log_names_the_end_of_a_run_whose_vm_never_answered(self):
        self.change("setup.ps1")
        self.check(self.head, VERIFY_WINDOWS="fox@vm", FAKE_SSH="255")
        self.assertIn("did not answer", self.final(self.head))
        log, deadline = self.temp / "logs" / f"background-{self.head[:10]}.log", time.time() + 20
        while "(set on GitHub)" not in log.read_text() and time.time() < deadline:  # written just after the status
            time.sleep(0.1)
        self.assertRegex(log.read_text(), r"error: The Windows VM did not answer in .* \(set on GitHub\)")

    def test_suites_that_never_started_are_an_error_not_a_failure(self):
        self.change("setup.ps1")
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", FAKE_VM_LOST="1")
        self.assertTrue(self.final(self.head).startswith("error The suites did not start"), self.statuses(self.head))

    def test_a_lost_connection_is_no_failure_of_the_suites(self):
        for code, expected in (("255", "error The connection to the VM was lost"), ("1", "failure The suites fail on Windows")):
            with self.subTest(code=code):
                self.change("setup.ps1")
                self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT=code)
                self.assertTrue(self.final(self.head).startswith(expected), self.statuses(self.head))

    def test_a_stopped_run_ends_at_once_with_its_suites_and_frees_the_vm(self):
        self.change("setup.ps1")
        run = subprocess.Popen(["bash", str(self.repo / ".githooks" / "windows-check"), "--run", self.head], cwd=self.repo,
                               env={**os.environ, "PATH": self.path, **self.environment, "VERIFY_WINDOWS": "fox@vm", "FAKE_VM_SLEEP": "6"},
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(run.kill)
        deadline = time.time() + 20
        while not self.vm_runs() and time.time() < deadline:
            time.sleep(0.1)
        started = time.time()
        run.terminate()
        self.assertEqual(run.wait(timeout=20), 1)
        self.assertLess(time.time() - started, 4)
        self.assertTrue(self.final(self.head).startswith("error The Windows run was stopped"), self.statuses(self.head))
        self.assertFalse((self.temp / "state" / "vm.lock").exists())
        time.sleep(max(0.0, 6.5 - (time.time() - started)))
        self.assertEqual(self.vm_runs(), [f"unit {self.head}"], "the suites went on after the stop")

    def windows_script(self) -> Path:
        scripts = self.repo / ".claude" / "skills" / "verify-ml-setup" / "scripts"
        scripts.mkdir(parents=True)
        return Path(shutil.copy(REPOSITORY / ".claude" / "skills" / "verify-ml-setup" / "scripts" / "windows.sh", scripts))

    def test_the_vm_runs_the_suites_with_the_command_of_the_pre_push_hook(self):
        script, log = self.windows_script(), self.temp / "ssh.log"
        ssh = Path(self.path.split(os.pathsep)[0]) / "ssh"
        ssh.write_text(f"#!/bin/bash\nline=${{@: -1}}\nprintf '%s\\n' \"$line\" >> {log}\n"
                       "[[ \"$line\" == *tar* ]] && cat >/dev/null\n"
                       "[[ \"$line\" == *unittest* ]] || exit 0\necho 'FAIL: test_x (tests.X)'\nexit \"${FAKE_CODE:-0}\"\n")
        ssh.chmod(0o755)
        command = re.search(r"uv run .* -m unittest discover\b[^>;]*", (REPOSITORY / ".githooks" / "publication-checks").read_text())[0].strip()
        for code in ("0", "1"):
            log.unlink(missing_ok=True)
            done = subprocess.run(["bash", str(script), "unit"], cwd=self.repo, capture_output=True, text=True, timeout=60,
                                  env={**os.environ, "PATH": self.path, **self.environment, "VERIFY_WINDOWS": "fox@vm", "FAKE_CODE": code})
            self.assertEqual(str(done.returncode), code, done.stderr)
            self.assertIn(f"unit suites {code}", done.stdout.splitlines())
            self.assertIn("FAIL: test_x (tests.X)", done.stdout.splitlines())
            runs = [line for line in log.read_text().splitlines() if "unittest" in line]
            self.assertEqual([line.rpartition("&& ")[2] for line in runs], [command])

    def test_a_run_stopped_while_it_copies_leaves_no_copy(self):
        """windows.sh itself, with an ssh that takes the upload and does not end."""
        script, log, temp = self.windows_script(), self.temp / "ssh.log", self.temp / "tmp"
        temp.mkdir()
        bin_dir = Path(self.path.split(os.pathsep)[0])
        ssh, mktemp = bin_dir / "ssh", bin_dir / "mktemp"
        mktemp.write_text(f"#!/bin/bash\nmkdir {temp}/snapshot && echo {temp}/snapshot\n")  # macOS's own ignores TMPDIR
        mktemp.chmod(0o755)
        ssh.write_text(f"#!/bin/bash\nprintf '%s\\n' \"${{@: -1}}\" >> {log}\n[[ \"${{@: -1}}\" == mkdir* ]] && sleep 20\nexit 0\n")
        ssh.chmod(0o755)
        run = subprocess.Popen(["bash", str(script), "unit"], cwd=self.repo, start_new_session=True,
                               env={**os.environ, "PATH": self.path, **self.environment, "VERIFY_WINDOWS": "fox@vm"},
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(run.kill)
        deadline = time.time() + 20
        while not (log.exists() and "mkdir" in log.read_text()) and time.time() < deadline:
            time.sleep(0.1)
        os.killpg(run.pid, signal.SIGTERM)
        run.wait(timeout=20)
        self.assertEqual(list(temp.iterdir()), [], "the local copy is left")
        self.assertIn("rmdir /s /q", log.read_text().splitlines()[-1])

    def test_a_result_github_did_not_take_is_said_in_the_notification(self):
        self.change("setup.ps1")
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm", FAKE_GH_POST_FAIL="1")
        self.assertIn("did not reach GitHub", (self.temp / "notes.log").read_text())


@unittest.skipIf(os.name == "nt", "the release is a bash script with fake programs")
class ReleaseTest(WindowsFixture):
    """.githooks/release vX.Y.Z tags origin/main's commit and pushes the tag only after the suites pass in the VM."""

    def setUp(self):
        super().setUp()
        self.origin = self.temp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True, timeout=60)
        self.git("config", "user.name", "T")  # the release tags with the clone's identity
        self.git("config", "user.email", "t@example.org")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.git("fetch", "-q", "origin")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def release(self, version: str = "v0.2.0", **environment) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.repo / ".githooks" / "release"), version], cwd=self.repo,
                              env={**{key: value for key, value in os.environ.items() if key != "VERIFY_WINDOWS"},
                                   "PATH": self.path, **self.environment, **environment},
                              capture_output=True, text=True, timeout=120)

    def remote_tags(self) -> list[str]:
        return subprocess.run(["git", f"--git-dir={self.origin}", "tag"], capture_output=True, text=True, check=True,
                              timeout=60).stdout.split()

    def test_passing_suites_tag_the_commit_and_push_the_tag(self):
        result = self.release(VERIFY_WINDOWS="fox@vm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_tags(), ["v0.2.0"])
        self.assertEqual(self.git("rev-parse", "v0.2.0^{commit}").strip(), self.head)
        self.assertEqual(self.git("cat-file", "-t", "v0.2.0").strip(), "tag", "an annotated tag")
        self.assertEqual(self.vm_runs(), [f"unit {self.head}", f"end {self.head}"])

    def test_failing_suites_leave_no_tag(self):
        result = self.release(VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no tag", result.stderr)
        self.assertEqual((self.git("tag").split(), self.remote_tags()), ([], []))

    def test_an_earlier_pass_does_not_count_when_the_release_run_fails(self):
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm")
        result = self.release(VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.remote_tags(), [])

    def test_a_failure_github_did_not_take_leaves_no_tag_after_an_earlier_pass(self):
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm")
        result = self.release(VERIFY_WINDOWS="fox@vm", FAKE_VM_EXIT="1", FAKE_GH_LOSES="failure")
        self.assertEqual(self.check("--passed", self.head).returncode, 0, "GitHub still shows the earlier pass")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("no tag", result.stderr)
        self.assertEqual((self.git("tag").split(), self.remote_tags()), ([], []))

    def test_a_pass_github_did_not_take_leaves_no_tag(self):
        result = self.release(VERIFY_WINDOWS="fox@vm", FAKE_GH_LOSES="success")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual((self.git("tag").split(), self.remote_tags()), ([], []))

    def test_refusals_before_the_vm(self):
        cases = {"0.2": "usage", "v0.2.0-rc1": "usage"}
        for version, said in cases.items():
            with self.subTest(version=version):
                result = self.release(version, VERIFY_WINDOWS="fox@vm")
                self.assertEqual(result.returncode, 2)
                self.assertIn(said, result.stderr)
        self.assertIn("no Windows VM", self.release().stderr)
        self.git("tag", "-a", "v0.3.0", "-m", "v0.3.0")
        self.git("push", "-q", "origin", "v0.3.0")
        self.assertIn("not newer than v0.3.0", self.release("v0.2.0", VERIFY_WINDOWS="fox@vm").stderr)
        self.assertIn("exists", self.release("v0.3.0", VERIFY_WINDOWS="fox@vm").stderr)
        (self.repo / "dirty.txt").write_text("x\n")
        self.assertIn("changes", self.release("v0.4.0", VERIFY_WINDOWS="fox@vm").stderr)
        (self.repo / "dirty.txt").unlink()
        self.change("docs/local.md")  # a commit origin/main does not have
        self.assertIn("origin/main", self.release("v0.4.0", VERIFY_WINDOWS="fox@vm").stderr)
        self.assertEqual(self.vm_runs(), [])
        self.assertEqual(self.remote_tags(), ["v0.3.0"])

    def refuse_tags(self) -> Path:
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        return hook

    def test_a_tag_origin_did_not_take_goes_out_on_the_next_run_without_the_suites(self):
        hook = self.refuse_tags()
        result = self.release(VERIFY_WINDOWS="fox@vm")
        self.assertEqual((result.returncode, self.remote_tags(), self.git("tag").split()), (1, [], ["v0.2.0"]))
        self.assertIn("run .githooks/release v0.2.0 again", result.stderr)
        made, runs = self.git("rev-parse", "v0.2.0"), self.vm_runs()
        hook.unlink()
        result = self.release()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.remote_tags(), self.git("rev-parse", "v0.2.0"), self.vm_runs()), (["v0.2.0"], made, runs))
        result = self.release()
        self.assertEqual(result.returncode, 1)
        self.assertIn("exists on origin", result.stderr)

    def test_a_tag_origin_did_not_take_stays_here_once_a_newer_one_is_out(self):
        hook = self.refuse_tags()
        self.release(VERIFY_WINDOWS="fox@vm")
        hook.unlink()
        self.git("tag", "-a", "v0.3.0", "-m", "v0.3.0")
        self.git("push", "-q", "origin", "v0.3.0")
        result = self.release()
        self.assertEqual((result.returncode, self.remote_tags()), (1, ["v0.3.0"]), result.stderr)
        self.assertIn("not newer than v0.3.0", result.stderr)

    def test_a_tag_origin_did_not_take_goes_out_from_a_clean_copy_of_main_only(self):
        hook = self.refuse_tags()
        self.release(VERIFY_WINDOWS="fox@vm")
        hook.unlink()
        (self.repo / "dirty.txt").write_text("x\n")
        self.assertIn("the working copy has changes", self.release().stderr)
        self.assertEqual(self.remote_tags(), [])

    def test_a_local_tag_this_release_did_not_make_stays_here(self):
        self.check("--run", self.head, VERIFY_WINDOWS="fox@vm")
        runs, passed = self.vm_runs(), self.head
        self.git("commit", "-q", "--allow-empty", "-m", "next")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        for what, tag in (("an older commit", ("-a", "-m", "v0.2.0", "v0.2.0", passed)), ("no Windows run", ("-a", "-m", "v0.2.0", "v0.2.0")),
                          ("not annotated", ("v0.2.0",))):
            with self.subTest(what):
                self.git("tag", *tag)
                if what == "not annotated":
                    self.check("--run", self.git("rev-parse", "HEAD").strip(), VERIFY_WINDOWS="fox@vm")
                    runs = self.vm_runs()
                result = self.release(VERIFY_WINDOWS="fox@vm")
                self.assertEqual(result.returncode, 1)
                self.assertIn("git tag -d v0.2.0", result.stderr)
                self.assertEqual((self.remote_tags(), self.vm_runs()), ([], runs))
                self.git("tag", "-d", "v0.2.0")

    def test_versions_compare_by_number(self):
        self.git("tag", "-a", "v0.9.0", "-m", "v0.9.0")
        self.git("push", "-q", "origin", "v0.9.0")
        result = self.release("v0.10.0", VERIFY_WINDOWS="fox@vm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(self.remote_tags()), ["v0.10.0", "v0.9.0"])


if __name__ == "__main__":
    unittest.main()
