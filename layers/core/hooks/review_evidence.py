"""Machine-recorded evidence for publishing code: test runs and an independent review.

The agent does not write the evidence. This tool runs the tests and the reviewer itself and records
what happened (StateM's `command` and `llm_review` checks). StateM's verify and review nodes check it, and a
workplace layer may gate its own push command on it.

    review_evidence.py test   [--repo DIR] [--cwd SUBDIR] [--timeout S] -- CMD...
    review_evidence.py review [--repo DIR] --requirements FILE
    review_evidence.py dispute N --reason TEXT [--repo DIR]
    review_evidence.py check  test|review|all [--repo DIR]
    review_evidence.py status [--repo DIR]
    review_evidence.py approved spec|plan [--repo DIR]   (did the person approve it in the active StateM run)
    review_evidence.py no-spec REASON [--repo DIR]       (edits without a spec: the change keeps behaviour)
    review_evidence.py publish --tests RUNNER [--tests RUNNER] [--description FILE] [--title T]
    review_evidence.py merge N [--repo DIR]

Receipts live in ~/.claude/review-gate/receipts: tests by HEAD commit, reviews by diff digest (a rebase or
cherry-pick with the same diff reuses the review on the next `review`), plus a HEAD -> review pointer.
The review always covers the diff from the publication base (origin HEAD, or the base the adapter names).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import hashlib
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import shutil  # noqa: E402

from review_common import (  # noqa: E402
    BLOCKING, DESCRIPTION_CHARS, DOC_SUFFIXES, MAX_PATCH_CHARS, ClaudeReviewer, CodexReviewer, GitAdapter, LimitReached, PatchSet, Publication, PullRequestSource, ShellCommand, forget_git_context,
    ReviewPrompt, ReviewSandbox, SandboxSupport, VcsRegistry, WorkingCopyChanged, blocks, proof_label, run, settled,
)
from hook_config import claude_dir, other_vendor_asked, other_vendor_review, setup_agents  # noqa: E402
from hook_text import tr  # noqa: E402
from task_run import ProjectState, TaskRun, only_documentation  # noqa: E402

def gate_dir() -> Path:
    """Read at each use: a test (or a run) with another home keeps its receipts and log there."""
    return claude_dir() / "review-gate"
OUTPUT_TAIL = 4000
CLEAN_CHECK_TIMEOUT = 600


def log(message: str) -> None:
    log_path = gate_dir() / "evidence.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")


class EvidenceError(Exception):
    """A refused request: the message says what to do instead."""


# What an adapter's own program may end with, one of a layer too: it is missing, too slow, or it says no.
ADAPTER_FAILED = (RuntimeError, NotImplementedError, OSError, subprocess.SubprocessError)


class Repository:
    """A working copy of a known version control system: root, HEAD and whether tracked files are committed."""

    def __init__(self, path: Path):
        self.path = path.expanduser().resolve()
        self.adapter, self.root = self._detect()
        self.vcs = self.adapter.names[0]

    def _detect(self):
        for adapter in VcsRegistry.adapters():
            try:
                result = run(adapter.root_command, self.path, 30)
                line = result.stdout.strip()
                if result.returncode == 0 and line and Path(line).is_dir() and adapter.takes(Path(line)):
                    return adapter, Path(line)
            except (OSError, subprocess.SubprocessError):
                continue
        raise EvidenceError(f"{self.path} is not a working copy of a known version control system")

    def head(self) -> str:
        # From the root: a review in place checks out a PR that may not have the folder it was started in.
        result = run(self.adapter.head_command(), self.root, 30)
        commit = result.stdout.strip()
        if result.returncode != 0 or len(commit) != 40:
            raise EvidenceError(f"HEAD not resolved in {self.path}: {result.stderr.strip()[:200]}")
        return commit

    def is_clean(self, untracked: bool) -> bool | None:
        """False for uncommitted files, and with `untracked` for untracked (not ignored) ones: they take part in a
        test run but are not published. None only when the status did not finish in time; a failed status is an error."""
        command = self.adapter.status_command(untracked)
        try:
            result = run(command, self.root, CLEAN_CHECK_TIMEOUT)
        except subprocess.TimeoutExpired:
            return None
        if result.returncode != 0:
            raise EvidenceError(f"{' '.join(command)} failed: {result.stderr.strip()[:300]}")
        return not [line for line in result.stdout.splitlines() if line.strip()]

    def patch(self, base: str) -> PatchSet:
        publication = Publication(self.vcs, "create", self.root, None, base, None)
        return self._patch(publication)

    @staticmethod
    def _patch(publication: Publication) -> PatchSet:
        try:
            return PatchSet(PullRequestSource(publication).patch())
        except RuntimeError as error:  # the diff could not be read whole
            raise EvidenceError(str(error)) from error

    def default_base(self) -> str:
        return self.adapter.default_base(self.root)

    def covers(self, base: str) -> bool:
        return self.adapter.covers(self.root, base, self.default_base())

    def patch_between(self, old: str, new: str = "HEAD") -> PatchSet:
        publication = Publication(self.vcs, "layer", self.root, None, old, None, head=new)
        return self._patch(publication)

    def is_ancestor(self, old: str) -> bool:
        return self.adapter.is_ancestor(self.root, old)

    def rounds_key(self, base: str) -> str | None:
        """Which review rounds a review belongs to: those of this repository's branch from the same merge base, as
        its system names them. The branch counts: a branch started from a reviewed one is a PR of its own, its first
        round is 1."""
        identity = self.adapter.rounds_identity(self.root, base)
        return hashlib.sha256(f"{self.root}\n{identity}".encode()).hexdigest() if identity else None

    def branch_key(self) -> str | None:
        """This copy's branch, whatever its merge base: where the rounds key it last used is kept."""
        branch = self.adapter.branch(self.root)
        return hashlib.sha256(f"{self.root}\nbranch {branch}".encode()).hexdigest() if branch else None

    def merged(self, old: str, base: str) -> bool:
        return self.adapter.merged(self.root, old, base)


MAX_ROUNDS = 2  # from this round on, P0-P1 do not stop publish: it files them in the backlog (see publish)
SPLIT_LINES = 800  # a diff above this many changed lines of code is not reviewed without --large-diff REASON
REVIEW_SECONDS = 1800  # a review run from the command line: no hook limit, and Codex reviews with high effort
TEST_FILE = re.compile(r"(^|/)(tests?/|__tests__/|spec/|test_[^/]*$|[^/]*_(test|spec)\.[A-Za-z]+$|[^/]*\.(test|spec)\.[A-Za-z]+$)")
# Folders git ignores that tests need to run: the copy of the base gets them as links to HEAD's.
DEPENDENCY_FOLDERS = ("node_modules", ".venv", "venv")


class UnittestDiscovery:
    """A `python -m unittest discover` runner, narrowed on the base to HEAD's changed test modules: the base's other
    tests are its own and pass there. None for another runner or one with its own -k."""

    NO_TESTS = 5  # unittest's exit code when no test ran (Python 3.12 on), also after a failed setUpClass

    @classmethod
    def found_none(cls, exit_code: int, output: str) -> bool:
        """No test of the narrowed run exists, which is not the same as a setUpClass that failed or skipped its tests
        ("OK (skipped=1)"). Before Python 3.12 such a run ends well."""
        return (exit_code == cls.NO_TESTS and "NO TESTS RAN" in output
                or exit_code == 0 and re.search(r"^Ran 0 tests in [^\n]*\n+OK\s*\Z", output, re.MULTILINE) is not None)

    FLAGS = {"-v", "--verbose", "-q", "--quiet", "-f", "--failfast", "-c", "--catch", "-b", "--buffer", "--locals"}
    VALUED = {"-s": "start", "--start-directory": "start", "-p": "pattern", "--pattern": "pattern",
              "-t": "top", "--top-level-directory": "top"}

    def __init__(self, start: str, pattern: str):
        self.start, self.pattern = start, pattern

    @classmethod
    def parse(cls, argv: list[str]) -> "UnittestDiscovery | None":
        at = next((index for index in range(len(argv) - 2)
                   if argv[index:index + 3] == ["-m", "unittest", "discover"]), None)
        if at is None:
            return None
        found = {"start": ".", "pattern": "test*.py"}
        positional = ["start", "pattern", "top"]
        words = iter(argv[at + 3:])
        for word in words:
            name, _, value = word.partition("=")
            if word in cls.FLAGS:
                continue
            if name in cls.VALUED:
                found[cls.VALUED[name]] = value if value else next(words, "")
            elif word.startswith("-") or not positional:
                return None  # -k, an option not known here, a fourth positional: the base runs the whole suite
            else:
                found[positional.pop(0)] = word
        return cls(found["start"], found["pattern"])

    def filters(self, tests: list[str], root: Path, directory: Path) -> list[str]:
        """-k patterns for HEAD's changed test files of this suite."""
        start = (directory / self.start).resolve()
        modules = []
        for name in tests:
            path = (root / name).resolve()
            if path.is_file() and path.is_relative_to(start) and fnmatch.fnmatch(path.name, self.pattern):
                modules += ["-k", f"*{path.stem}.*"]
        return modules


class BaseRun:
    """Whether the tests catch the change: HEAD's tests run on the code of the base must fail. Tests that pass there
    as well do not check the change; a change that keeps the behaviour (a refactoring) says so with a reason.

    Only HEAD's changed test files can fail there: a unittest discovery runs just their modules, and a suite with none
    is not run on the base at all. Copies of the base are made one at a time: suites run side by side (publish)."""

    WORKTREES = threading.Lock()

    def __init__(self, repository: "Repository"):
        self.repository = repository

    def run(self, argv: list[str], directory: Path, timeout: int, base: str | None = None) -> dict:
        repository = self.repository
        if not isinstance(repository.adapter, GitAdapter):
            return {"unsupported": tr("{vcs}: копии на базе нет, тесты на старом коде не прогонялись", vcs=repository.vcs)}
        default = repository.default_base()
        base = base or run(["git", "merge-base", default, "HEAD"], repository.root, 60).stdout.strip()
        if not base:
            return {"unsupported": tr("нет общей базы с {default}", default=default)}
        if base == repository.head():
            return {"base": base, "skipped": tr("нечего публиковать: HEAD уже в {default} (после push — test --base REV)", default=default)}
        files = [name for name in run(["git", "diff", "-z", "--name-only", base, "HEAD"], repository.root, 60).stdout.split("\0")
                 if name]
        tests = [name for name in files if TEST_FILE.search(name)]
        if not [name for name in files if not TEST_FILE.search(name) and Path(name).suffix.lower() not in DOC_SUFFIXES]:
            return {"base": base, "skipped": tr("изменены только тесты и документы")}
        if "/" in argv[0] and not Path(argv[0]).is_absolute():
            # .venv/bin/python: the copy of the base has no ignored folders, the runner of HEAD's folder serves both.
            argv = [str((directory / argv[0]).absolute()), *argv[1:]]
        discovery = UnittestDiscovery.parse(argv)
        narrowed = argv
        if discovery is not None:
            filters = discovery.filters(tests, repository.root, directory)
            if not filters:
                return {"base": base, "exit_code": 0, "tests": [], "not_run": tr("в наборе нет изменённых тестов: на базе он не запускался")}
            narrowed = [*argv, *filters]
        sandbox = ReviewSandbox(repository.root, directory, repository.adapter, revision=base)
        with self.WORKTREES:
            sandbox.__enter__()
        try:
            inside = directory.resolve().relative_to(repository.root.resolve())
            folder = sandbox.worktree / inside
            existed = folder.is_dir()  # a folder new in HEAD has no tests of the base to fail on their own
            for name in tests:
                source, copy = repository.root / name, sandbox.worktree / name
                if source.is_file():
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    copy.write_bytes(source.read_bytes())
                elif copy.is_file():
                    copy.unlink()
            folder.mkdir(parents=True, exist_ok=True)
            for place in dict.fromkeys([Path("."), inside]):
                for name in DEPENDENCY_FOLDERS:
                    source, copy = repository.root / place / name, sandbox.worktree / place / name
                    if source.is_dir() and not copy.exists():
                        copy.symlink_to(source.resolve(), target_is_directory=True)
            exit_code, output = self._run(narrowed, folder, timeout, sandbox.worktree)
            if narrowed is not argv and UnittestDiscovery.found_none(exit_code, output):
                # Only a helper changed (no test of its own): the whole suite, as without narrowing.
                narrowed = argv
                exit_code, output = self._run(argv, folder, timeout, sandbox.worktree)
            outcome = {"base": base, "exit_code": exit_code, "tests": tests, "output_tail": output[-OUTPUT_TAIL:]}
            if exit_code == 127:
                outcome["unsupported"] = tr("на базе {base} раннер не запустился: проверка на старом коде невозможна", base=base[:10])
                return outcome
            if exit_code and existed:
                # The base's own tests must pass in the copy: otherwise the copy cannot run them at all (a file
                # git ignores, dependencies outside the repository) and the failure says nothing about the change.
                try:
                    sandbox.reset(base, keep=DEPENDENCY_FOLDERS)
                except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                    raise EvidenceError(tr("копия базы {base} не вернулась к своему коммиту ({error}): прогон не засчитан, повтори test",
                                           base=base[:10], error=str(error)[:300])) from error
                outcome["control_exit"], control_output = self._run(narrowed, folder, timeout, sandbox.worktree)
                if narrowed is not argv and UnittestDiscovery.found_none(outcome["control_exit"], control_output):
                    outcome["control_exit"] = 0  # the changed modules are all new: the base has none of their tests
                if outcome["control_exit"]:
                    outcome["unsupported"] = (tr("на базе {base} тесты падают и без новых тестов (копии не хватает файлов вне git?): проверка на "
                           "старом коде невозможна", base=base[:10]))
        finally:
            with self.WORKTREES:
                sandbox.__exit__(None, None, None)
        return outcome

    @staticmethod
    def _run(argv: list[str], folder: Path, timeout: int, top: Path | None = None) -> tuple[int, str]:
        environment = None
        if top is not None:
            # A venv shared with HEAD may point at HEAD's code (an editable install of src/): the copy's code first.
            first = [str(path) for path in (top, top / "src") if path.is_dir()]
            environment = {**os.environ, "PYTHONPATH": os.pathsep.join([*first, os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep)}
        try:
            result = subprocess.run(argv, cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=timeout, env=environment)
            return result.returncode, result.stdout + result.stderr
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {timeout}s"
        except OSError as error:
            return 127, f"the runner did not start in the copy of the base: {error}"

    @staticmethod
    def problem(receipt: dict) -> str | None:
        """Why the run does not show that the tests check the change; None when it does or need not."""
        base_run = receipt.get("base_run")
        if base_run is None:
            return tr("тесты не прогонялись на коде базы (квитанция старше этой проверки): запусти test снова")
        if base_run.get("reason") or base_run.get("skipped") or base_run.get("unsupported") or base_run.get("exit_code"):
            return None
        return (tr("тесты `{command}` проходят и на базе {base}: они не проверяют изменение. Добавь тест, который падает на "
                   "старом коде, или, если поведение не меняется, запусти test --no-behavior-change '<почему>' -- <раннер>",
                   command=" ".join(receipt["command"]), base=base_run["base"][:10]))


def unread_tests(receipt: dict) -> bool:
    """A receipt that a commit of tests alone took over (`read`: what its round read) while P0-P1 held it. Once they are
    disputed, nothing else would show those tests to a reviewer. After the last round they need none."""
    return bool(receipt.get("read")) and receipt.get("round", 1) < MAX_ROUNDS and not EvidenceCommands._open(receipt)


def show_findings(warnings: list[str], findings: list[dict]) -> None:
    """The reviewer's warnings and findings as `review` prints them; review_pr.py prints the same lines."""
    for warning in warnings:
        print(f"! {warning}")
    for index, item in enumerate(findings, 1):
        proof = item.get("proof") or {}
        mark = tr("✔ подтверждена: {command}", command=proof.get("command", "")) if item.get("confirmed") and not item.get("since") else proof_label(item)
        print(f"#{index} {item['priority']} {item['file']}:{item['line']} — {item['title']}{f' [{mark}]' if mark else ''}\n   {item['body']}")


def show_fixed(entries: list[dict]) -> None:
    """Earlier findings whose proofs no longer show the defect: the reviewer did not see them, so the person reads which
    command says so."""
    for entry in entries:
        print(tr("исправлена #{number} прошлого ревью (найдена в круге {since}), ревьюер ее не видел: {priority} {file} — {title}\n"
                 "   больше не показывает дефект: {command}", **entry))


def stated_reason(store: "ReceiptStore", head: str) -> str:
    """The last --no-behavior-change reason of a passing test run of HEAD: the reviewer must have seen it."""
    reasons = [receipt["base_run"]["reason"] for receipt in store.tests(head)
               if receipt.get("exit_code") == 0 and (receipt.get("base_run") or {}).get("reason")]
    return reasons[-1] if reasons else ""


class ReviewerChoice:
    """The reviewer comes from the other harness than the one that wrote the code, when that one is there: a command
    run by Codex (CODEX_THREAD_ID without CLAUDECODE) is reviewed by a fresh headless Claude; one run by Claude Code,
    or by an unknown author (a person's terminal, one harness inside the other), by Codex when it is installed and
    signed in. Either way the other one reviews when the first is missing, with the same checklist.

    A reviewer that fails during the review is an error to retry, never a silent switch to the other one. Only a used-up
    limit hands the review over, and the person is told (`run`).

    Where the person let no other vendor see the code (hook_config.other_vendor_review), only the author's own reviews it;
    for a person's terminal that is the agent set up, with both of them Claude, or Codex without it."""

    @staticmethod
    def codex_wrote() -> bool:
        return bool(os.environ.get("CODEX_THREAD_ID")) and not os.environ.get("CLAUDECODE")

    @classmethod
    def make(cls, workdir: Path):
        claude = shutil.which("claude")
        if not other_vendor_review():
            return cls._own(workdir)
        if claude and cls.codex_wrote():
            return ClaudeReviewer(workdir)
        if CodexReviewer.available():
            return CodexReviewer(workdir, ReviewPrompt.from_checklist())
        if claude:
            return ClaudeReviewer(workdir)
        raise EvidenceError("no reviewer: Codex is not installed or not signed in (codex login), and claude is not on PATH")

    @staticmethod
    def authors() -> list[str]:
        """Whose code this is taken for: the agent the command runs in; in a person's terminal the agents set up."""
        if os.environ.get("CLAUDECODE"):
            return ["claude"]
        return ["codex"] if ReviewerChoice.codex_wrote() else setup_agents()

    @classmethod
    def own(cls) -> str | None:
        """The reviewer of the author's own vendor on this machine."""
        there = {"claude": lambda: shutil.which("claude"), "codex": CodexReviewer.available}
        return next((author for author in cls.authors() if there[author]()), None)

    @classmethod
    def codex_alone(cls) -> bool:
        """No other vendor may see the code, and Codex is the one that may."""
        return not other_vendor_review() and "codex" in cls.authors() and cls.own() != "claude"

    @classmethod
    def _own(cls, workdir: Path):
        own = cls.own()
        if own:
            return ClaudeReviewer(workdir) if own == "claude" else CodexReviewer(workdir, ReviewPrompt.from_checklist())
        raise EvidenceError(tr("ревью не выполнено: отдавать код другому вендору не разрешено (ответ меняется в setup, раздел «Ревью кода»), а {reviewer} "
                               "не найден или в него не выполнен вход", reviewer=" / ".join(name.capitalize() for name in cls.authors())))

    @staticmethod
    def instead_of(limited, workdir: Path):
        """The other vendor's reviewer, or None when this machine has none or the person allows none."""
        if not other_vendor_review():
            return None
        if isinstance(limited, ClaudeReviewer):
            return CodexReviewer(workdir, ReviewPrompt.from_checklist()) if CodexReviewer.available() else None
        return ClaudeReviewer(workdir) if shutil.which("claude") else None

    @classmethod
    def run(cls, reviewer, workdir: Path, attempt):
        """(reviewer, attempt(reviewer), switched): the whole attempt is made again by the other reviewer when the first
        one ran out of its limit. The note for the person is printed at once and stays among the reviewer's warnings;
        `switched` is for a PR, which can be public: without the program's words, they name the plan and the time zone."""
        try:
            return reviewer, attempt(reviewer), []
        except LimitReached as error:
            first, reason = reviewer.label, str(error)
        log(f"review limit: {first}: {reason}")
        other = cls.instead_of(reviewer, workdir)
        if other is None and not other_vendor_review():
            raise EvidenceError(tr("ревью не выполнено: у {reviewer} исчерпан лимит ({reason}), а отдавать код другому вендору не "
                                   "разрешено (ответ меняется в setup, раздел «Ревью кода»). Скажи человеку и повтори после сброса", reviewer=first, reason=reason))
        if other is None:
            raise EvidenceError(tr("ревью не выполнено: у {reviewer} исчерпан лимит ({reason}), другого ревьюера нет. Скажи "
                                   "человеку и повтори после сброса", reviewer=first, reason=reason))
        note = tr("у {reviewer} исчерпан лимит ({reason}); ревью делает {other}", reviewer=first, reason=reason, other=other.label)
        print(f"! {note}", file=sys.stderr, flush=True)
        try:
            answer = attempt(other)
        except LimitReached as error:
            log(f"review limit: {other.label}: {error}")
            raise EvidenceError(tr("ревью не выполнено: лимит исчерпан у обоих ревьюеров, {reviewer} ({reason}) и {other} "
                                   "({other_reason}). Скажи человеку и повтори после сброса", reviewer=first, reason=reason,
                                   other=other.label, other_reason=str(error))) from error
        other.warnings.insert(0, note)
        return other, answer, [tr("у {reviewer} исчерпан лимит; ревью сделал {other}", reviewer=first, other=other.label)]


class RunnerPolicy:
    """Test commands accepted as evidence; anything else (true, echo, scripts) is refused.
    A version control adapter may accept its own build system's runners (VcsAdapter.accepts_test_runner)."""

    # `uv run` options a test run needs: none of them names another program to run (--with, --script and the rest are
    # refused), so the runner after them is what runs. --no-project is required: the run on the base links HEAD's
    # .venv into the base's copy, and a project run would sync it to the base's dependencies.
    UV_FLAGS = {"--no-project", "--frozen", "--locked", "--offline", "--isolated", "--no-sync", "-q", "--quiet"}
    UV_VALUE_OPTIONS = ("--python", "-p")

    def _uv_runner(self, rest: list[str]) -> list[str] | None:
        """The command `uv run [options]` starts, or None when an option is not one a test run needs."""
        index = 1
        while index < len(rest) and rest[index].startswith("-"):
            word = rest[index]
            if word in self.UV_FLAGS or any(word.startswith(f"{option}=") for option in self.UV_VALUE_OPTIONS):
                index += 1
            elif word in self.UV_VALUE_OPTIONS and index + 1 < len(rest):
                index += 2
            else:
                return None
        return rest[index:]

    def refusal(self, argv: list[str]) -> str | None:
        if not argv:
            return "no test command given after --"
        tool = Path(argv[0]).name
        rest = argv[1:]
        if tool == "uv" and rest[:1] == ["run"]:
            runner = self._uv_runner(rest)
            if runner and "--no-project" in rest[:len(rest) - len(runner)] and Path(runner[0]).name != "uv" \
                    and self.refusal(runner) is None:
                return None
        if any(adapter.accepts_test_runner(argv) for adapter in VcsRegistry.adapters()):
            return None
        if tool == "go" and rest[:1] == ["test"]:
            return None
        if tool == "cargo" and rest[:1] == ["test"]:
            return None
        if tool == "npm" and (rest[:1] == ["test"] or rest[:2] == ["run", "test"]):
            return None
        if tool == "pytest":
            return None
        if tool.startswith("python") and rest[:2] in (["-m", "pytest"], ["-m", "unittest"]):
            return None
        return (f"'{' '.join(argv[:3])}' is not an accepted test runner; use go test, pytest, "
                "python -m pytest|unittest (also after uv run --no-project [--python X]), cargo test or npm test")


class ReceiptStore:
    """JSON receipts under ~/.claude/review-gate/receipts."""

    def __init__(self, root: Path | None = None):
        self.root = root or gate_dir() / "receipts"

    def _write(self, path: Path, data: dict) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
        return path

    def _read(self, path: Path) -> dict | None:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    WRITES = itertools.count()

    def add_test(self, head: str, receipt: dict) -> Path:
        # By the millisecond, in order; the process and a count keep apart suites that finish together (publish).
        name = f"{int(time.time() * 1000)}-{os.getpid()}-{next(self.WRITES):06d}.json"
        return self._write(self.root / "test" / head / name, receipt)

    def tests(self, head: str) -> list[dict]:
        directory = self.root / "test" / head
        return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(directory.glob("*.json"))] if directory.is_dir() else []

    def put_review(self, receipt: dict) -> Path:
        path = self._write(self.root / "review" / f"{receipt['digest']}.json", receipt)
        for name in filter(None, (receipt["head"], receipt.get("exact"), *receipt.get("branches", []))):
            self._write(self.root / "heads" / f"{name}.json", {"digest": receipt["digest"], "base": receipt["base"], "exact": receipt.get("exact")})
        return path

    def review_by_digest(self, digest: str) -> dict | None:
        """A receipt written before reviews reported `completed` may hold a review that stopped short: it is not
        used, so the next `review` of that diff runs in full."""
        receipt = self._read(self.root / "review" / f"{digest}.json")
        return receipt if receipt and receipt.get("completed") is True else None

    def review_pointer(self, head: str) -> dict | None:
        return self._read(self.root / "heads" / f"{head}.json")

    def review_at(self, name: str) -> dict | None:
        """The review a commit, a branch or a whole diff leads to. A review of other documents under the same digest has
        replaced the one this name was written for: it says nothing about the documents here."""
        pointer = self.review_pointer(name) or {}
        receipt = self.review_by_digest(pointer.get("digest", ""))
        return receipt if receipt and receipt.get("exact") == pointer.get("exact") else None

    def rounds(self, key: str) -> list[dict]:
        return (self._read(self.root / "rounds" / f"{key}.json") or {}).get("rounds", [])

    def add_round(self, key: str, entry: dict) -> None:
        self._write(self.root / "rounds" / f"{key}.json", {"rounds": [*self.rounds(key), entry]})

    def branch_rounds(self, branch: str) -> str | None:
        return (self._read(self.root / "branches" / f"{branch}.json") or {}).get("rounds")

    def set_branch_rounds(self, branch: str, key: str) -> None:
        self._write(self.root / "branches" / f"{branch}.json", {"rounds": key})

    def backlog(self, key: str) -> list[dict]:
        """The findings a PR's rounds filed in the backlog: priority, file, line, title and the task's address."""
        return (self._read(self.root / "backlog" / f"{key}.json") or {}).get("backlog", [])

    def set_backlog(self, key: str, entries: list[dict]) -> None:
        self._write(self.root / "backlog" / f"{key}.json", {"backlog": entries})


@dataclass
class Verdict:
    problems: list[str]
    warnings: list[str]
    summary: list[str]

    @property
    def passed(self) -> bool:
        return not self.problems


class Evidence:
    """Decides whether the current HEAD has the evidence needed to publish it."""

    def __init__(self, repository: Repository, store: ReceiptStore | None = None):
        self.repository = repository
        self.store = store or ReceiptStore()

    def review_for(self, head: str) -> dict | None:
        """The review recorded for this HEAD. No diff is computed here: the gate must stay fast, because a
        hook that runs past its timeout lets the command through. `review` reuses a receipt of the same diff."""
        pointer = self.store.review_pointer(head)
        if not pointer:
            return None
        if pointer.get("base") != self.repository.default_base() and not self.repository.covers(pointer.get("base", "")):
            return None
        return self.store.review_at(head)

    def verdict(self, kinds: tuple[str, ...] = ("test", "review"), head: str | None = None) -> Verdict:
        head = head or self.repository.head()
        verdict = Verdict([], [], [])
        if "test" in kinds:
            self._judge_tests(head, verdict)
        if "review" in kinds:
            self._judge_review(head, verdict)
        return verdict

    def _judge_tests(self, head: str, verdict: Verdict) -> None:
        passing = [receipt for receipt in self.store.tests(head) if receipt["exit_code"] == 0 and receipt.get("clean") is not False]
        if not passing:
            verdict.problems.append(
                tr("нет успешного прогона тестов на HEAD {head}: python3 ~/.claude/hooks/review_evidence.py test --repo {root} "
                   "-- <go test ... | pytest ... | npm test>", head=head[:10], root=shlex.quote(str(self.repository.root)))
            )
            return
        problems = [BaseRun.problem(receipt) for receipt in passing]
        if all(problems):
            verdict.problems.append(problems[-1])
            return
        passing = [receipt for receipt, problem in zip(passing, problems) if problem is None]
        for receipt in passing:
            verdict.summary.append(tr("тесты: `{command}` -> 0 за {seconds} с", command=" ".join(receipt["command"]),
                                  seconds=f"{receipt['seconds']:.0f}"))
            base_run = receipt["base_run"]
            if base_run.get("reason"):
                verdict.warnings.append(tr("поведение, по словам автора, не меняется: {reason}", reason=base_run['reason']))
            if base_run.get("unsupported"):
                verdict.warnings.append(base_run["unsupported"])
            if receipt.get("clean") is None:
                verdict.warnings.append(tr("чистота рабочей копии при прогоне `{command}` не проверена (status не успел)",
                                           command=" ".join(receipt["command"])))

    def _judge_review(self, head: str, verdict: Verdict) -> None:
        receipt = self.review_for(head)
        if receipt is None:
            verdict.problems.append(
                tr("нет независимого ревью диффа HEAD {head}: python3 ~/.claude/hooks/review_evidence.py review --repo {root} "
                   "--requirements <тикет/описание PR>", head=head[:10], root=shlex.quote(str(self.repository.root)))
            )
            return
        if receipt.get("large_diff"):
            verdict.warnings.append(tr("дифф больше {split_lines} строк кода не разделен: {reason}", split_lines=SPLIT_LINES,
                                       reason=receipt["large_diff"]))
        stated = stated_reason(self.store, head)
        if stated and receipt.get("behavior_reason") != stated:
            verdict.problems.append(tr("ревьюер не проверял довод «{stated}» (--no-behavior-change): запусти review еще раз", stated=stated))
            return
        if receipt.get("truncated"):
            verdict.warnings.append(tr("дифф длиннее {limit} символов: ревьюер видел только его начало ({files} файлов в диффе)",
                                       limit=MAX_PATCH_CHARS, files=len(receipt["files"])))
        if unread_tests(receipt):
            verdict.problems.append(tr("после круга {round} менялись тесты, их никто не читал: запусти review еще раз",
                                       round=receipt.get("round", 1)))
        findings = receipt["findings"]
        disputes = receipt.get("disputes", {})
        open_blocking = [index for index, item in enumerate(findings, 1) if blocks(item) and str(index) not in disputes]
        unconfirmed = [index for index, item in enumerate(findings, 1) if item["priority"] in BLOCKING and not blocks(item)]
        verdict.summary.append(
            tr("ревью {reviewer}: {findings} находок, P0–P1 блокируют: {blocking}, не подтверждено: {unconfirmed}, "
               "оспорено: {disputes}", reviewer=receipt["reviewer"], findings=len(findings),
               blocking=sum(blocks(item) for item in findings), unconfirmed=len(unconfirmed), disputes=len(disputes))
        )
        if "skills_read" in receipt:
            read = receipt["skills_read"]
            verdict.summary.append(tr("прочитаны скиллы: {skills}", skills=", ".join(read)) if read
                                   else tr("ревьюер не открыл ни одного скилла"))
        for index in unconfirmed:
            item = findings[index - 1]
            verdict.warnings.append(tr("не подтверждена запуском, публикацию не останавливает: #{index} {priority} {file}:{line} — {title}", index=index, priority=item['priority'], file=item['file'], line=item['line'], title=item['title']))
        for warning in receipt.get("warnings", []):
            verdict.warnings.append(warning)
        for index in open_blocking:
            item = findings[index - 1]
            verdict.problems.append(
                tr("находка #{index} {priority} {file}:{line} — {title}. Исправь (новый коммит, новое ревью) или оспорь: review_evidence.py dispute {index} --reason '...'", index=index, priority=item['priority'], file=item['file'], line=item['line'], title=item['title'])
            )
        for index, reason in disputes.items():
            item = findings[int(index) - 1]
            verdict.warnings.append(tr("оспорена #{index} {priority} {title}: {reason}", index=index, priority=item['priority'], title=item['title'], reason=reason))


class EvidenceCommands:
    """The CLI actions."""

    def __init__(self, repository: Repository, store: ReceiptStore | None = None):
        self.repository = repository
        self.store = store or ReceiptStore()

    def test(self, argv: list[str], cwd: str | None, timeout: int, no_behavior_change: str | None = None,
             base: str | None = None, emit=print) -> int:
        refusal = RunnerPolicy().refusal(argv)
        if refusal:
            raise EvidenceError(refusal)
        head = self.repository.head()
        directory = (self.repository.root / cwd).resolve() if cwd else self.repository.path
        if not directory.is_relative_to(self.repository.root.resolve()):
            raise EvidenceError(f"--cwd {cwd} leaves the repository {self.repository.root}")
        clean = self.repository.is_clean(untracked=True)
        if clean is False:
            raise EvidenceError("uncommitted or untracked files: commit or remove them, tests must run on the published HEAD")
        started = time.time()
        try:
            result = subprocess.run(argv, cwd=directory, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=timeout)
            exit_code, output = result.returncode, (result.stdout + result.stderr)
        except subprocess.TimeoutExpired as error:
            exit_code, output = 124, f"timed out after {timeout}s\n{error.stdout or ''}"
        except FileNotFoundError as error:
            raise EvidenceError(f"runner not found: {error}") from error
        if self.repository.head() != head:
            raise EvidenceError("HEAD changed while the tests ran: the result belongs to no single commit, run again")
        base_run = None
        if exit_code == 0:
            base_run = {"reason": no_behavior_change.strip()} if no_behavior_change and no_behavior_change.strip() \
                else BaseRun(self.repository).run(argv, directory, timeout, self._base(base))
        receipt = {
            "kind": "test", "head": head, "command": argv, "cwd": str(directory), "exit_code": exit_code,
            "base_run": base_run,
            "seconds": round(time.time() - started, 1), "clean": clean, "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "output_tail": output[-OUTPUT_TAIL:],
        }
        path = self.store.add_test(head, receipt)
        log(f"test {head[:10]} exit={exit_code} clean={clean} {' '.join(argv)}")
        emit(output[-OUTPUT_TAIL:])
        if base_run and "exit_code" in base_run:
            emit(f"on the base {base_run['base'][:10]} with these tests: exit {base_run['exit_code']}"
                 + ("" if base_run["exit_code"] else " — they do not catch the change"))
        emit(f"\nexit {exit_code}; receipt {path}")
        return 0 if exit_code == 0 else 1

    def _base(self, base: str | None) -> str | None:
        """An earlier base given on the command line, checked like review's: it must hold every unpublished commit."""
        if base is None:
            return None
        if not self.repository.covers(base):
            raise EvidenceError(tr("--base {base} не покрывает коммиты HEAD, которых нет в {default}", base=base,
                                    default=self.repository.default_base()))
        return self.repository.adapter.resolve(self.repository.root, base)

    def _still(self, head: str) -> None:
        """HEAD is where the command started: a review of other code must not be recorded for it."""
        if self.repository.head() != head:
            raise EvidenceError(tr("HEAD сдвинулся с {head}, пока шла команда: она читала другой код, запусти снова", head=head[:10]))

    def review(self, requirements: Path, base: str | None = None, large_diff: str | None = None) -> int:
        """Reviews the whole diff from the publication base. An earlier base (after a push the diff from the
        publication base is empty) must hold every commit not yet in the publication base: a base chosen by the agent
        could hide commits."""
        if not requirements.is_file() or requirements.stat().st_size == 0:
            raise EvidenceError(f"requirements file {requirements} is missing or empty: give the ticket or PR description")
        head = self.repository.head()
        if self.repository.is_clean(untracked=False) is False:
            raise EvidenceError("uncommitted changes: the reviewer reads the working copy, commit first")
        if base is None:
            base = self.repository.default_base()
        elif not self.repository.covers(base):
            raise EvidenceError(tr("--base {base} не покрывает коммиты HEAD, которых нет в {default}: дифф от нее скрыл бы их",
                                    base=base, default=self.repository.default_base()))
        else:
            base = self.repository.adapter.resolve(self.repository.root, base)
        patches = self.repository.patch(base)
        self._still(head)
        if not patches.parts:
            raise EvidenceError(f"no code changes between {base} and HEAD")
        # Before any reuse of an earlier receipt: a commit of tests alone can take a PR over the limit too.
        size = patches.changed_lines()
        large = (large_diff or "").strip() if size > SPLIT_LINES else ""
        if size > SPLIT_LINES and not large:
            raise EvidenceError(tr("дифф {size} строк кода (больше {split_lines}): раздели PR по темам, ревью меньшего диффа "
                                   "сходится за 1-2 круга; если разделить нельзя, запусти publish --large-diff '<почему>'",
                                   size=size, split_lines=SPLIT_LINES))
        key, identity = self._rounds_key(base), self.repository.rounds_key(base)
        names, known, foreign = self._recorded(patches, head)
        previous, earlier = self._previous_round(key, head)
        rebased = bool(previous) and previous.get("identity", identity) != identity
        moved = rebased or bool(previous) and previous["lost"]  # the next round reads the whole diff
        # The same digest can hide a merge of the base, which leaves the diff as it was, and a change of documents, which
        # the digest leaves out: the next round below runs the proofs again and reads what changed. Of the documents only
        # those a P0-P1 is about count: any other edit would spend the round that holds an open one.
        reread = bool(previous) and earlier["digest"] == names["digest"] \
            and (rebased or self._blocked_documents_changed(earlier, previous["head"], head)) \
            and not any(entry["head"] == head and entry.get("identity") == identity for entry in self.store.rounds(key))
        if known and not reread:
            self._rerun_unchecked(known, patches, head, base)
        requirements_sha = hashlib.sha256(requirements.read_bytes()).hexdigest()
        open_before = self._open(known) if known else []
        # Open P0-P1 hold also while a rerun fails: a new review for the same requirements would only miss or repeat them.
        if known and (open_before or not known.get("proof_problem")) and not (reread and (open_before or not rebased)) \
                and not unread_tests(known) \
                and known.get("behavior_reason", "") == stated_reason(self.store, head) and known.get("requirements_sha") == requirements_sha:
            known.update(head=head, base=base, large_diff=large)
            if "branches" in known:
                known["branches"] = names["branches"]
            self.store.put_review(known)
            if key and [entry["head"] for entry in self.store.rounds(key)][-1:] != [head]:
                # The next round starts from this receipt, not from a later one of code that is gone again.
                self.store.add_round(key, {"head": head, "digest": known["digest"], "round": known.get("round", 1), "identity": identity})
            log(f"review {head[:10]} reuses digest={known['digest'][:12]}")
            print(f"the same diff was reviewed for {known['finished']}; the receipt now covers HEAD {head[:10]}")
            return self._held(known)
        # What stands from the review of the same diff, with the reason of a dispute: a reviewer that does not name a
        # defect does not fix it. When the diff is read again the open ones go through the next round's rerun (earlier_open).
        # So does what another branch's review found in the same code; its documents, and what it moved to its backlog, are
        # its own.
        source = known or foreign or {"findings": []}
        reasons = {number: reason for number, reason in source.get("disputes", {}).items()
                   if known or number not in source.get("filed", {})}
        standing = [(item, reasons.get(str(index), "")) for index, item in enumerate(source["findings"], 1)
                    if (known or Path(item["file"]).suffix.lower() not in DOC_SUFFIXES)
                    and (str(index) in reasons or (blocks(item) and not (known and reread)))]
        delta = self.repository.patch_between(previous["head"], head) if previous and earlier is not None else None
        # Tests alone changed since the last round: they fix no defect of the code, so the round's open P0-P1 stand and the
        # next round, the last one before the backlog, is not spent. One about a test or a document changed here may be fixed.
        tests_alone, held = delta is not None and self._tests_alone(delta), self._open(known or earlier or source)
        untouched = tests_alone and not rebased and bool(held) and \
            {item["file"] for item in held}.isdisjoint([*delta.files, *delta.doc_files])
        # The round that reviewed the code stands for this HEAD too. What is on record for this very diff (with its disputes,
        # or with a P0-P1 another branch found) goes before it.
        note = tr("после круга {round} менялись только тесты и документы", round=previous['round']) if tests_alone else ""
        if tests_alone and known and previous["round"] >= MAX_ROUNDS and not unread_tests(known):
            return self._reuse(known, known.get("read"), head, base, note, large, {**names, "exact": known.get("exact")})
        if tests_alone and not known and not standing and (untouched or previous["round"] >= MAX_ROUNDS):
            return self._reuse(earlier, earlier["read"] if previous["lost"] else previous["head"], head, base, note, large,
                               {**names, "exact": None})  # nobody read this whole diff
        if untouched and not known:
            # Read again whole for what another branch found: this branch's own open P0-P1 stand beside it.
            standing += [(item, "") for item in held if not any(self._same_finding(item, other) for other, _ in standing)]
        reviewed, requirements_text = patches, self._requirements(requirements, head)
        if large:
            # First: the reviewer sees only the start of a long description.
            requirements_text = tr("Дифф {size} строк кода больше {split_lines}; автор объяснил, почему его нельзя "
                                   "разделить на PR: {reason}\n\n", size=size, split_lines=SPLIT_LINES,
                                   reason=large) + requirements_text
        # Cut here, before the earlier round's findings follow: they must reach the reviewer whole.
        requirements_text = requirements_text[:DESCRIPTION_CHARS]
        number, convergence, earlier_open = 1, None, []
        if delta is not None:
            if delta.parts and not untouched or rebased:
                number = previous["round"] + 1
                # Only what changed since the last round, and whether its findings are fixed. After a merge of the
                # base into the branch that delta holds the base's own code (or nothing, when the branch's change
                # reached the base on its own): the round reads the whole diff, and the growth of the fixes cannot be
                # told.
                if not moved:
                    reviewed = delta
                    # Whether the rounds converge: the fixes' code (tests and documents left out) against the blockers.
                    added, removed = delta.growth(lambda name: bool(TEST_FILE.search(name)))
                    convergence = {"before": len(self._open(earlier)), "added": added, "removed": removed}
                    if reread and earlier.get("convergence"):
                        # A fix of documents adds no code: whether the code grew is still what the earlier round found.
                        convergence = {name: earlier["convergence"][name] for name in convergence}
                # Its open P0-P1 have their proofs run again on the new code first (_recheck): what is fixed
                # never reaches the reviewer.
                earlier_open = [{**item, "_number": index, "since": item.get("since") or previous["round"]}
                                for index, item in enumerate(earlier["findings"], 1)
                                if blocks(item) and str(index) not in earlier.get("disputes", {})
                                and not any(self._same_finding(item, other) for other, _ in standing)]
        workdir = reviewed.workdir(self.repository.root)
        if reread and not moved and earlier_open and "cwd" in earlier_open[0]:
            # The documents' folder is not where the proofs ran, and a proof runs again only there.
            workdir = self.repository.root / earlier_open[0]["cwd"]
        reviewer = ReviewerChoice.make(workdir)
        convergence = convergence if number > 1 else None
        started = time.time()
        fixed: list[dict] = []  # earlier findings a reviewer proved fixed: they stay so when another one takes over

        def attempt(reviewer):
            """One reviewer's whole round in its own copy and with its own time: (answer, folder, left, known)."""
            deadline = time.monotonic() + REVIEW_SECONDS
            try:
                # A copy to run reproductions in: a git worktree at `head` (HEAD may move before the second attempt), or the working copy checked for changes after.
                sandbox = ReviewSandbox(self.repository.root, workdir, self.repository.adapter, revision=head,
                                        status=ReviewSandbox.STATUS)
                with sandbox as cwd:
                    # The folder the proofs ran in, from the copy's top (the throwaway one, or the working copy itself when
                    # the system has none): a proof of another folder cannot run as written.
                    folder = Path(os.path.relpath(cwd, sandbox.worktree or self.repository.root)).as_posix()
                    # A proof that used files the reviewer made in the earlier copy (gone now) cannot run as written.
                    carried, resolved = self._recheck(reviewer, [item if item.get("cwd", folder) == folder and not item.get("proof_files")
                                                                 else {**item, "_skip": True} for item in earlier_open
                                                                 if item["_number"] not in {entry["number"] for entry in fixed}],
                                                      cwd, deadline)
                    fixed.extend(resolved)
                    kept = set()  # dependencies the proofs installed, where git does not ignore them: not the reviewer's files
                    if earlier_open and sandbox.worktree:  # the reviewer reads the commit, not what the proofs changed
                        sandbox.reset(head, keep=DEPENDENCY_FOLDERS)
                        kept = set(ReviewSandbox.changed(sandbox.worktree))
                    text, known = "", []
                    if number > 1:
                        text, known = self._known(earlier, previous, {entry["number"] for entry in fixed}, key, whole=moved)
                    if standing:
                        text += self._listed([item for item, _ in standing])
                    answer = reviewer.review_and_prove(requirements_text + text, reviewed.text(), cwd, sandbox.scratch,
                                                       carried=carried, deadline=deadline)
                    left = self._reviewer_files(sandbox.worktree, kept) if sandbox.worktree else []
                if sandbox.worktree is None:
                    self._still(head)  # in place the status does not show a switch to another commit
                return answer, folder, left, known
            except LimitReached:
                raise
            except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                if isinstance(error, WorkingCopyChanged):
                    raise EvidenceError(str(error)) from error
                log(f"review {head[:10]} failed: {reviewer.label}: {type(error).__name__}: {error}")
                raise EvidenceError(tr("ревью {reviewer} не выполнено ({kind}: {error}); повтори review",
                                       reviewer=reviewer.label, kind=type(error).__name__, error=str(error)[:300])) from error

        reviewer, (answer, folder, left, known), switched = ReviewerChoice.run(reviewer, workdir, attempt)
        # Codex is kept out by the answer, or is here and nobody was asked; without it Claude alone is all there ever was.
        kept_out = not other_vendor_review() and (other_vendor_asked() or CodexReviewer.available())
        if (switched or ReviewerChoice.codex_wrote() or kept_out) and isinstance(reviewer, ClaudeReviewer) and SandboxSupport.claude():
            # Codex would have run their proofs, had it reviewed: unproven here, they block until fixed or disputed.
            unproven = [item for item in answer["findings"] if item["priority"] in BLOCKING and not item.get("confirmed")]
            for item in unproven:
                item["proof_unchecked"] = True
            if unproven:
                reviewer.warnings.append(tr("Claude здесь не запускает доказательства, P0–P1 блокируют и без них: исправь или оспорь с причиной, "
                                            "review_evidence.py dispute <номер> --reason"))
        for item in answer["findings"]:
            item.setdefault("cwd", folder)  # where its proof ran: a later round reruns it only from there
            if left:
                item["proof_files"] = left[:20]
        # Added as they are, never matched with the reviewer's own by name: a report of the same is a finding of its own.
        disputes = {str(index): reason for index, (_, reason) in enumerate(standing, len(answer["findings"]) + 1) if reason}
        answer["findings"] += [item for item, _ in standing]
        blocking = self._open({"findings": answer["findings"], "disputes": disputes})
        # Only Codex reports the files it opened; for another reviewer nothing is known, which is not "none".
        read = getattr(reviewer, "skills_read", None)
        observed = {"skills_read": [item for item in read if isinstance(item, str)]} if isinstance(read, list) else {}
        receipt = {
            "kind": "review", "head": head, "base": base, "files": patches.files, **names,
            "truncated": patches.truncated,
            "reviewer": reviewer.label,
            # Who reviewed each round: a later round sees only the changes since the earlier one.
            "reviewers": [*(self._reviewers(earlier) if number > 1 and earlier else []), reviewer.label],
            "cost_usd": reviewer.cost_usd, "seconds": round(time.time() - started, 1),
            "requirements": str(requirements), "requirements_sha": hashlib.sha256(requirements.read_bytes()).hexdigest(),
            "summary": answer.get("summary", ""), "findings": answer["findings"],
            "completed": True,  # the reviewer said so (performed): receipts without it are not reused
            "warnings": list(reviewer.warnings),
            # Rounds another reviewer took over because of a used-up limit: the PR's text names them.
            "switched": [*(earlier.get("switched", []) if number > 1 and earlier else []), *switched],
            # Skill files the reviewer opened (Codex only): which instructions it actually followed.
            **observed,
            "large_diff": large,
            "round": number,
            # From round 2 on: blockers before and now, and the lines of code the fixes added and removed.
            **({"convergence": {**convergence, "now": len(blocking)}} if convergence else {}),
            # A rerun that failed proved nothing: the next `review` of the same diff runs again.
            "proof_problem": not settled(reviewer.warnings),
            "behavior_reason": stated_reason(self.store, head),
            "disputes": disputes, "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            # Findings of earlier rounds fixed since (their proofs no longer show the defect): the reviewer did not see
            # them. And what the reviewer was told is known: the next round starts from it.
            "resolved": fixed, "known": known,
        }
        path = self.store.put_review(receipt)
        if key:
            self.store.add_round(key, {"head": head, "digest": receipt["digest"], "round": number, "identity": identity})
        log(f"review {head[:10]} round={number} digest={receipt['digest'][:12]} findings={len(receipt['findings'])} cost={reviewer.cost_usd}")
        print(f"{reviewer.label}: {receipt['summary']}")
        if receipt.get("convergence"):
            print(tr("Круг {number}: P0–P1 было {before}, стало {now}; код исправлений +{added}/−{removed} строк",
                     number=number, **receipt["convergence"]))
        if large:
            print("! " + tr("дифф больше {split_lines} строк кода не разделен: {reason}", split_lines=SPLIT_LINES, reason=large))
        show_findings(receipt["warnings"], receipt["findings"])
        show_fixed(receipt["resolved"])
        follow_ups = [item for item in receipt["findings"] if not blocks(item)]
        if number >= MAX_ROUNDS and blocking:
            print(tr("Это круг {round}: оставшиеся P0–P1 publish заведет задачами в бэклог и опубликует PR, без вопроса человеку.", round=number))
        if follow_ups:
            print(tr("Доработки (publish заведет их задачами в бэклог; в этом PR их не исправляй, новый круг ради них не нужен):"))
            for item in follow_ups:
                print(f"- {item['priority']} {item['file']}:{item['line']} {item['title']}")
        print(f"round {number}; receipt {path}")
        return 1 if blocking else 0

    def _recorded(self, patches: PatchSet, head: str) -> tuple[dict, dict | None, dict | None]:
        """(names, known, foreign): the digest a review of this diff is kept under and the pointers that lead to it, the
        review on record, and another branch's review of the same code. The digest is of the code alone: the documents of a
        reviewed branch may change after its review. A branch with the same code and other documents was never reviewed, so
        it gets a record of its own: neither branch's findings and disputes decide about the other. A record is found by
        the branch, by the commit, or by the whole diff with its documents. One that names no branch (a detached HEAD, a
        system that tells none, a receipt from before this field) stands for all: nobody can tell whose it is."""
        code, branch = patches.digest(), self.repository.branch_key()
        own = hashlib.sha256(f"{code}\n{branch}".encode()).hexdigest() if branch else ""
        exact = hashlib.sha256(f"{code}\n{patches.documents_digest()}".encode()).hexdigest()

        def names(digest: str, known: dict | None) -> dict:
            return {"digest": digest, "code": code, "exact": exact,
                    "branches": [*dict.fromkeys([*(known or {}).get("branches", []), *filter(None, [own])])]}

        for name in filter(None, (own, head, exact)):
            record = self.store.review_at(name)
            if record and record.get("code") == code:
                return names(record["digest"], record), record, None
        known = self.store.review_by_digest(code)
        if known and own and known.get("branches"):
            return names(own, None), None, known
        return names(code, known), known, None

    def _held(self, receipt: dict) -> int:
        """The exit code of a review that ran nothing new, with the open P0-P1 that hold the publication."""
        if not self._open(receipt):
            return 0
        print(tr("P0–P1 этого диффа открыты, повторное ревью их не снимет: исправь код (новый коммит) или оспорь, "
                 "review_evidence.py dispute <номер> --reason '...'. Исправление в другом файле, только в документе или "
                 "только в тестах, тоже закрывается спором: назови его в причине"))
        show_findings(receipt["warnings"], receipt["findings"])
        return 1

    @staticmethod
    def _tests_alone(delta: PatchSet) -> bool:
        """A rename names only its new path: a module moved to a test file is not a change of tests alone."""
        return bool(delta.parts) and all(TEST_FILE.search(name) for name in delta.files) and \
            not any(re.search(r"^(rename|copy) from ", part, re.MULTILINE) for part in delta.parts)

    UNKNOWN_FILES = "(git status failed)"

    @classmethod
    def _reviewer_files(cls, worktree: Path, kept: set[str]) -> list[str]:
        """The files the reviewer left in its copy. When git cannot tell, the review stands, but its proofs may need
        files that are gone: the mark keeps a later round from taking their failure for a fix."""
        try:
            return [name for name in ReviewSandbox.changed(worktree) if name not in kept]
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            log(f"the reviewer's files are unknown: {error}")
            return [cls.UNKNOWN_FILES]

    def _blocked_documents_changed(self, earlier: dict, since: str, head: str) -> bool:
        """Whether a document that an open P0-P1 names changed since the round, or one whose P0-P1 the round found fixed
        (the fix may be gone again)."""
        named = {item["file"] for item in [*self._open(earlier), *earlier.get("resolved", [])]}
        delta = self.repository.patch_between(since, head)
        return bool(named) and not named.isdisjoint([*delta.files, *delta.doc_files])  # tests may have changed beside them

    @staticmethod
    def _open(receipt: dict) -> list[dict]:
        """The P0-P1 that stop a publication."""
        return [item for index, item in enumerate(receipt["findings"], 1)
                if blocks(item) and str(index) not in receipt.get("disputes", {})]

    @staticmethod
    def _same_finding(one: dict, other: dict) -> bool:
        return all(one.get(key) == other.get(key) for key in ("file", "line", "title", "body", "proof"))

    def _rerun_unchecked(self, known: dict, patches: PatchSet, head: str, base: str) -> None:
        """Runs again the proofs of an earlier review of the same diff that a failed rerun left unchecked, and writes
        the outcome into its receipt: one that shows no defect leaves its finding unconfirmed."""
        unchecked = [item for item in self._open(known) if not item.get("confirmed", True)]
        if not unchecked:
            return
        # Where the review ran: a later round's may be a folder of what the whole diff covers.
        workdir = self.repository.root / unchecked[0]["cwd"] if "cwd" in unchecked[0] else patches.workdir(self.repository.root)
        reviewer = ReviewerChoice.make(workdir)
        sandbox = ReviewSandbox(self.repository.root, workdir, self.repository.adapter, revision=head, status=ReviewSandbox.STATUS)
        try:
            with sandbox as cwd:
                folder = Path(os.path.relpath(cwd, sandbox.worktree or self.repository.root)).as_posix()
                items = [{**item, "_number": number, "since": item.get("since") or known.get("round", 1),
                          "_skip": item.get("cwd", folder) != folder or bool(item.get("proof_files"))}
                         for number, item in enumerate(unchecked)]
                carried, clean = self._recheck(reviewer, items, cwd, time.monotonic() + REVIEW_SECONDS)
            if sandbox.worktree is None:
                self._still(head)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            raise EvidenceError(tr("ревью {reviewer} не выполнено ({kind}: {error}); повтори review", reviewer=reviewer.label,
                                   kind=type(error).__name__, error=str(error)[:300])) from error
        for number, shows in [*((item["_number"], True) for item in carried if item["_status"] == "open"),
                              *((entry["number"], False) for entry in clean)]:
            unchecked[number]["confirmed"] = shows
            unchecked[number].pop("proof_unchecked", None)
        # An earlier round's blocker that runs clean is fixed; the numbers of the disputes and tasks follow their findings.
        fixed = [entry for entry in clean if unchecked[entry["number"]].get("since")]
        gone = {id(unchecked[entry["number"]]) for entry in fixed}
        shown = {id(item): index for index, item in enumerate(known["findings"], 1)}  # the numbers the person saw
        fixed = [{**entry, "number": shown[id(unchecked[entry["number"]])]} for entry in fixed]
        left = [(str(index), item) for index, item in enumerate(known["findings"], 1) if id(item) not in gone]
        known["findings"] = [item for _, item in left]
        for name in ("disputes", "filed"):
            known[name] = {str(index): known[name][old] for index, (old, _) in enumerate(left, 1) if old in known.get(name, {})}
        known["resolved"] = [*known.get("resolved", []), *fixed]
        show_fixed(fixed)
        kept = [warning for warning in known.get("warnings", []) if settled([warning])]
        known["warnings"] = kept + [warning for warning in reviewer.warnings if warning not in kept]
        known["proof_problem"] = not settled(reviewer.warnings)
        if known.get("convergence"):
            known["convergence"]["now"] = len(self._open(known))
        self.store.put_review(known)

    def _reuse(self, earlier: dict, read: str | None, head: str, base: str, note: str, large: str, names: dict) -> int:
        """The receipt of the round that reviewed the code, recorded for HEAD under HEAD's whole diff: the publish
        hook finds a review by the diff it publishes. `read` is the commit that round read: the next one starts there and
        reads the tests too. `names`: what leads to the review of HEAD's diff (_recorded)."""
        warnings = [warning for warning in earlier.get("warnings", []) if warning != note]
        receipt = {**earlier, "head": head, "base": base, "warnings": [*warnings, note], "large_diff": large, "read": read, **names}
        self.store.put_review(receipt)
        key = self._rounds_key(base)
        if key:
            self.store.add_round(key, {"head": head, "digest": receipt["digest"], "round": receipt.get("round", 1),
                                       "identity": self.repository.rounds_key(base)})
        print(f"{note}; the receipt of that round now covers HEAD {head[:10]}")
        return self._held(receipt)

    def _rounds_key(self, base: str) -> str | None:
        """The key of this branch's rounds and backlog. A merge of the base into the branch moves its merge base and so
        its key: the key the branch used before stays while that branch's last round is in HEAD's history and not yet in
        the base (its PR still open)."""
        key, branch = self.repository.rounds_key(base), self.repository.branch_key()
        if key is None or branch is None:
            return key
        before = self.store.branch_rounds(branch)
        if before and before != key:
            rounds = self.store.rounds(before)
            if rounds and self.repository.is_ancestor(rounds[-1]["head"]) and not self.repository.merged(rounds[-1]["head"], base):
                return before
        if before != key:
            self.store.set_branch_rounds(branch, key)
        return key

    def _previous_round(self, key: str | None, head: str) -> tuple[dict | None, dict | None]:
        """The last round of this branch before HEAD and its receipt, or (None, None)."""
        previous = next((entry for entry in reversed(self.store.rounds(key)) if entry["head"] != head
                         and self.repository.is_ancestor(entry["head"])), None) if key else None
        earlier = self.store.review_by_digest(previous["digest"]) if previous else None
        if previous is None or earlier is None:
            return None, None
        # The receipt is shared by every working copy and the local history is not: a full review elsewhere (for
        # example the first one after receipts began to record `completed`) restarts the count.
        # A receipt reused after a change of tests names the commit its round read (`read`). `lost`: the history was
        # rewritten since, and what that round did not read can no longer be told.
        read = earlier.get("read")
        lost = bool(read) and not self.repository.is_ancestor(read)
        return {**previous, "head": previous["head"] if lost or not read else read, "lost": lost,
                "round": earlier.get("round", previous["round"])}, earlier

    @staticmethod
    def _recheck(reviewer, items: list[dict], cwd: Path, deadline: float) -> tuple[list[dict], list[dict]]:
        """Runs the proofs of the earlier round's open P0-P1 again, as written, on the new code. Returns those still
        open, to carry (`_status` "open" or "unknown"), and the fixed ones."""
        if not items:
            return [], []
        runnable = [item for item in items if not item.get("_skip")]
        statuses = iter(reviewer.recheck(runnable, cwd, deadline) if runnable else [])
        carried, fixed = [], []
        for item in items:
            status = "unknown" if item.get("_skip") else next(statuses, "unknown")
            if status == "fixed":
                fixed.append({"number": item["_number"], "priority": item["priority"], "file": item["file"],
                              "title": item["title"], "since": item["since"], "command": item["proof"]["command"]})
            else:
                carried.append({**item, "_status": status})
        log(f"recheck: {len(fixed)} fixed, {sum(item['_status'] == 'open' for item in carried)} open, "
            f"{sum(item['_status'] == 'unknown' for item in carried)} unknown")
        return carried, fixed

    def _known(self, earlier: dict, previous: dict, fixed: set[int], key: str | None,
               whole: bool) -> tuple[str, list[dict]]:
        """What a later round's reviewer is told about earlier rounds: what they knew (`known` of the earlier receipt),
        the earlier round's findings and this PR's backlog, one line each, so it does not report them again; a disputed
        one too. A fixed one is not named at all. `whole`: the round reads the PR's whole diff, not the changes since the
        last one. Returns the text and the list, kept for the next round."""
        left = [item for index, item in enumerate(earlier["findings"], 1) if index not in fixed]
        # Two findings may share a file and a title: the fix of one does not hide the other.
        gone = {(item["file"], item["title"]) for index, item in enumerate(earlier["findings"], 1) if index in fixed} \
            - {(item["file"], item["title"]) for item in left}
        entries, seen = [], set()
        for entry in [*earlier.get("known", []), *left,
                      *(self.store.backlog(key) if key else [])]:
            name = (entry["file"], entry["title"])
            if name in seen or name in gone:
                continue
            seen.add(name)
            entries.append({"priority": entry["priority"], "file": entry["file"], "title": entry["title"]})
        if whole:
            text = tr("\n\nЭто круг {number} ревью. После круга {round} база ветки сменилась, поэтому дифф ниже — весь дифф PR: "
                      "ищи дефекты во всем диффе.", number=previous["round"] + 1, round=previous["round"])
        else:
            text = tr("\n\nЭто круг {number} ревью. Дифф ниже — только изменения после круга {round} (HEAD {head}): ищи дефекты в них.",
                      number=previous["round"] + 1, round=previous["round"], head=previous["head"][:10])
        return text + (self._listed(entries) if entries else ""), entries

    @staticmethod
    def _listed(entries: list[dict]) -> str:
        return tr("\nУже известно — не сообщай это снова:\n{listed}",
                  listed="\n".join(f"- {entry['priority']} {entry['file']} {entry['title']}" for entry in entries))

    @staticmethod
    def _reviewers(receipt: dict) -> list[str]:
        """Who reviewed the rounds of a receipt. One written before receipts named them says it only for a first round;
        for a later one the earlier reviewers are unknown."""
        if receipt.get("reviewers"):
            return list(receipt["reviewers"])
        return [receipt.get("reviewer", "")] if receipt.get("round", 1) == 1 else ["unknown"]

    def _requirements(self, requirements: Path, head: str) -> str:
        """The description, and the author's word that the behaviour stays, for the reviewer to check."""
        text = requirements.read_text(encoding="utf-8", errors="replace")
        reason = stated_reason(self.store, head)
        if reason:
            text += (tr("\n\nАвтор заявил, что изменение не меняет поведение, поэтому ни один тест не падает на старом коде: {reason}. Проверь это утверждение: изменение поведения без теста — находка.", reason=reason))
        unchecked = [receipt["base_run"]["unsupported"] for receipt in self.store.tests(head)
                     if receipt.get("exit_code") == 0 and (receipt.get("base_run") or {}).get("unsupported")]
        if unchecked and not reason:
            text += tr("\n\nТесты на старом коде не прогонялись ({why}). Проверь сама, что новые или измененные тесты падают без этого изменения: изменение поведения без такого теста — находка.", why=unchecked[-1])
        run = TaskRun.active(self.repository.root)
        exception = run.exception() if run else None
        if exception:
            text += tr("\n\nАгент начал правки без утвержденных ТЗ и плана, заявив, что изменение не меняет поведение: {reason}. Проверь это утверждение: изменение поведения без ТЗ — находка.", reason=exception)
        return text

    @staticmethod
    def _follow_ups(receipt: dict) -> list[int]:
        """The findings that do not block and that nobody disputed as false: they go to the backlog."""
        return [index for index, item in enumerate(receipt.get("findings", []), 1)
                if not blocks(item) and str(index) not in receipt.get("disputes", {})]

    def _receipts(self, receipt: dict) -> list[dict]:
        """The receipts of this PR's rounds, oldest first, this one last. A round whose commit is not in HEAD's history
        belongs to another branch of the same name or to commits since rewritten: its review was made anew."""
        key = self._rounds_key(receipt["base"]) if receipt.get("base") else None
        digests = dict.fromkeys(entry["digest"] for entry in self.store.rounds(key)
                                if entry["digest"] != receipt["digest"] and self.repository.is_ancestor(entry["head"])) if key else {}
        return [*filter(None, map(self.store.review_by_digest, digests)), receipt]

    def _filed(self, receipt: dict) -> list[dict]:
        """What this PR has in the backlog so far: kept per PR (its rounds), so a later round does not drop it."""
        key = self._rounds_key(receipt["base"]) if receipt.get("base") else None
        return self.store.backlog(key) if key else list(receipt.get("filed", {}).values())

    def _unclaimed(self, receipt: dict, item: dict) -> list[dict]:
        """The tasks of this PR filed under the finding's priority, file and title that no finding of the receipt has."""
        return [entry for entry in self._filed(receipt) if entry not in receipt.get("filed", {}).values()
                and all(entry[name] == item[name] for name in ("priority", "file", "title"))]

    def _backlog(self, receipt: dict, indexes: list[int]) -> None:
        """Files these findings of the review as backlog tasks, once each per PR: each is written down as soon as it is
        filed. A P0-P1 among them is marked as moved there, so it no longer holds the merge. Without a backlog (no
        issues for this system, gh failing or out of reach) the finding stays a line of the PR description."""
        if not indexes:
            return
        key = self._rounds_key(receipt["base"]) if receipt.get("base") else None
        # The task of each finding of this receipt: two findings of one round never share a task, whatever their titles.
        filed, links = receipt.setdefault("filed", {}), []
        for index in indexes:
            item, entry = receipt["findings"][index - 1], filed.get(str(index))
            if entry is None:
                entry = next(iter(self._unclaimed(receipt, item)), None)
            if entry is None:
                text = (f"{item['body']}\n\n- Priority: {item['priority']}\n- Where: `{item['file']}:{item['line']}`\n"
                        f"- From: review round {receipt.get('round', 1)} of {receipt['head'][:10]}, filed by publish.\n")
                url = ""
                with tempfile.TemporaryDirectory() as folder:
                    body = Path(folder) / "issue.md"
                    body.write_text(text, encoding="utf-8")
                    try:
                        url = self.repository.adapter.backlog(self.repository.root, f"[{item['priority']}] {item['title']}", body)
                    except Exception as error:  # noqa: BLE001 - a backlog out of reach leaves the line in the PR description
                        log(f"backlog #{index}: {type(error).__name__}: {error}")
                entry = {"priority": item["priority"], "file": item["file"], "line": item["line"], "title": item["title"], "url": url}
            filed[str(index)] = entry
            if key and entry not in self.store.backlog(key):
                self.store.set_backlog(key, [*self.store.backlog(key), entry])
            if blocks(item):
                receipt.setdefault("disputes", {})[str(index)] = tr("в бэклог: {where}", where=entry["url"] or tr("описание PR"))
            self.store.put_review(receipt)
            links.append(entry["url"])
        print(tr("в бэклог: {links}", links=", ".join(url for url in links if url) or tr("описание PR")))

    def dispute(self, number: int, reason: str) -> int:
        if not reason.strip():
            raise EvidenceError("a dispute needs a reason the user can read")
        receipt = Evidence(self.repository, self.store).review_for(self.repository.head())
        if receipt is None:
            raise EvidenceError("no review for the current HEAD")
        if not 1 <= number <= len(receipt["findings"]) or receipt["findings"][number - 1]["priority"] not in BLOCKING:
            raise EvidenceError(f"finding #{number} is not a P0–P1 of this review")
        # The finding's task, or the one an earlier round filed for the same; of two alike neither is taken for it.
        alike = self._unclaimed(receipt, receipt["findings"][number - 1])
        task = receipt.get("filed", {}).get(str(number)) or (alike[0] if len(alike) == 1 else None)
        key = self._rounds_key(receipt["base"]) if receipt.get("base") else None
        if task and key:
            self.store.set_backlog(key, [entry for entry in self.store.backlog(key) if entry != task])
        receipt["disputes"][str(number)] = reason.strip()
        receipt.get("filed", {}).pop(str(number), None)
        self.store.put_review(receipt)
        if task:
            print(tr("задача этой находки больше не войдет в описание PR, закрой ее: {url}", url=task["url"] or "-"))
        log(f"dispute {receipt['head'][:10]} #{number}: {reason.strip()}")
        print(f"finding #{number} disputed; the gate will show the reason to the user")
        return 0

    PUBLISH_RULES = (
        "publish: тесты на HEAD и на базе → ревью диффа (требования — ТЗ запуска или --description) → при "
        "подтвержденных P0–P1 в первом круге остановка со списком: исправь и запусти publish снова (второй круг "
        "смотрит только изменения; доказательства прошлых P0–P1 перед ним повторяются на новом коде, исправленное "
        "ревьюер не видит, а неисправленное видит только заголовками) → P0–P1, оставшиеся после второго круга, и все "
        "P2–P3 заводятся задачами в бэклог "
        "(GitHub issue на находку) → push ветки и готовый PR (открытый PR обновляется). Мерж: в личных проектах — "
        "сразу после зеленых проверок, в рабочих — только по просьбе человека: review_evidence.py merge <номер>."
    )

    def publish(self, runners: list[list[str]], description: Path | None, title: str | None,
                large_diff: str | None, no_behavior_change: str | None, accept_growth: str | None = None) -> int:
        """Tests, review and the PR in one command; stops at the first step that is not through."""
        print(tr(self.PUBLISH_RULES) + "\n")
        if not runners:
            raise EvidenceError("publish needs --tests '<runner>' (repeat it for every suite)")
        try:
            self.repository.adapter.ready_to_publish(self.repository.root)
        except ADAPTER_FAILED as error:
            raise EvidenceError(str(error)) from error
        head = self.repository.head()
        # Code written past the edit gate (through the shell) reaches no PR without the person's approval either.
        task_run = TaskRun.active(self.repository.root)
        approved = task_run is not None and task_run.ready_to_edit()
        if not approved and not self._documentation_only(self._changed()):
            if task_run is None:
                raise EvidenceError(tr(NO_RUN, root=shlex.quote(str(self.repository.root))))
            raise EvidenceError(tr("publish остановлен: в запуске {run} не утвержден план вместе с ТЗ (и нет no-spec)", run=str(task_run.directory)))
        requirements = self._requirements_file(task_run if approved else None, description)
        if requirements is None:
            raise EvidenceError(tr("нет ТЗ для ревьюера: ни spec.md активного запуска, ни --description FILE"))
        self._still(head)
        pending = []
        for argv in runners:
            recorded = [receipt for receipt in self.store.tests(head)
                        if receipt.get("command") == argv and receipt.get("cwd") == str(self.repository.path)]
            # Whether some test fails on the base is judged once for all runs below (verdict).
            if recorded and recorded[-1]["exit_code"] == 0 and recorded[-1].get("clean") is True:
                print(tr("тесты `{command}` уже прошли на этом HEAD: квитанция переиспользована", command=" ".join(argv)))
            else:
                pending.append(argv)
        # The suites run side by side; each one's output is printed whole, in the order given.
        outputs = [[] for _ in pending]
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(pending), 1)) as pool:
            runs = [pool.submit(self.test, argv, None, 3600, no_behavior_change, None, lines.append)
                    for argv, lines in zip(pending, outputs)]
            codes = [future.result() for future in runs]
        for lines in outputs:
            print("\n".join(lines))
        if any(codes):
            print(tr("publish остановлен: тесты не прошли"))
            return 1
        tests = Evidence(self.repository, self.store).verdict(("test",))
        if not tests.passed:
            print(tr("publish остановлен:") + "\n- " + "\n- ".join(tests.problems))
            return 1
        # A HEAD already reviewed for these requirements (a publish that pushed and then failed, a retry) is not
        # reviewed again: its diff from the pushed head may be empty by now.
        earlier = Evidence(self.repository, self.store).verdict(("test", "review"))
        reviewed = self.store.review_at(self.repository.head())
        if earlier.passed and reviewed and reviewed.get("requirements_sha") == hashlib.sha256(requirements.read_bytes()).hexdigest():
            print(tr("ревью этого HEAD по этим требованиям уже есть: публикую без нового круга"))
        elif self.review(requirements, None, large_diff) != 0:
            self._still(head)
            receipt = self.store.review_at(head) or {}
            if self._grows(receipt, accept_growth):
                self._backlog(receipt, self._follow_ups(receipt))  # the P2-P3 do not wait for the simpler solution
                return 1
            if (receipt.get("convergence") or {}).get("accepted"):
                self.store.put_review(receipt)
            if receipt.get("round", 1) < MAX_ROUNDS:
                # The round's P2-P3 are filed now: the next round reads only the fix and would not list them again.
                self._backlog(receipt, self._follow_ups(receipt))
                print(tr("publish остановлен: в ревью есть P0–P1 (список выше)"))
                return 1
            # Two rounds are the limit: what they leave goes to the backlog, nobody is asked.
            self._backlog(receipt, [index for index, item in enumerate(receipt["findings"], 1)
                                    if blocks(item) and str(index) not in receipt.get("disputes", {})])
        self._still(head)
        verdict = Evidence(self.repository, self.store).verdict(("test", "review"))
        if not verdict.passed:
            print(tr("publish остановлен:") + "\n- " + "\n- ".join(verdict.problems))
            return 1
        receipt = self.store.review_at(head) or {}
        # A receipt shared with another branch names its P0-P1 moved to the backlog: this PR lists them too.
        self._backlog(receipt, sorted({*self._follow_ups(receipt), *map(int, receipt.get("filed", {}))}))
        text = (description or requirements).read_text(encoding="utf-8", errors="replace").strip()
        accepted = dict.fromkeys(reason for one in self._receipts(receipt) if (reason := (one.get("convergence") or {}).get("accepted")))
        if accepted:
            text += "\n\n## Convergence\n\n" + "\n".join(
                tr("код исправлений растет без убывания P0–P1, автор принял это: {reason}", reason=reason) for reason in accepted)
        if receipt.get("switched"):
            text += "\n\n## Reviewer\n\n" + "\n".join(f"- {note}" for note in receipt["switched"])
        heading = next((line.lstrip("#").strip() for line in text.splitlines() if line.strip()), "")
        # Every round's backlog of this PR, not only the last one's: an update keeps the earlier links.
        follow_ups = [f"- {entry['priority']} {entry['file']}:{entry['line']} {entry['title']}"
                      + (f": {entry['url']}" if entry.get("url") else "") for entry in self._filed(receipt)]
        body = text + ("\n\n## Follow-ups\n\n" + "\n".join(follow_ups) if follow_ups else "") + "\n"
        with tempfile.TemporaryDirectory() as folder:
            body_file = Path(folder) / "body.md"
            body_file.write_text(body, encoding="utf-8")
            self._still(head)  # filing the tasks takes a while, and the push sends HEAD
            try:
                url = self.repository.adapter.publish(self.repository.root, title or heading or head[:10], body_file)
            except ADAPTER_FAILED as error:
                raise EvidenceError(str(error)) from error
        log(f"publish {head[:10]} -> {url}")
        if self.repository.adapter.opens_pr(self.repository.root):
            print(tr("опубликовано: {url} (HEAD {head})", url=url, head=head[:10]))
            return 0
        # Not among the receipts: the gate keeps commands off them, and this text is there to be copied.
        kept = Path(tempfile.mkdtemp(prefix="ml-setup-publish-")) / "description.md"
        kept.write_text(body, encoding="utf-8")
        print(tr("ветка отправлена (HEAD {head}), запрос на слияние на этом хостинге открывает человек.\n"
                 "Где: {url}\nЗаголовок: {title}\nОписание: {path}", head=head[:10], path=kept,
                 url=url or tr("на сайте хостинга, ссылку сервер не прислал"), title=title or heading or head[:10]))
        return 0

    BOTH_TEXTS = (
        "Ветка меняет только документацию. Ниже описание PR и ТЗ утвержденной задачи, которая сейчас в работе; ТЗ может "
        "относиться к другой задаче. Если ветка делает работу по этому ТЗ, проверяй ее по нему. Если нет, проверяй по "
        "описанию PR: то, что ветка не делает работу из ТЗ, тогда не находка.\n\n"
        "# Описание PR\n\n{description}\n\n# ТЗ утвержденной задачи\n\n{spec}"
    )

    def _requirements_file(self, run: TaskRun | None, description: Path | None) -> Path | None:
        """What the reviewer checks against: the spec the person approved, its user path included. --description is the
        PR's text, and the requirements only for a no-spec change or documentation without a run. Documentation needs
        no run of its own, so beside an approved one it may be the approved task or another small edit: nothing here
        tells which, and the reviewer gets both texts."""
        if run is None or not run.digest("spec"):
            return description
        spec, both_texts = run.path("spec"), run.directory / "review-requirements.md"
        if description is None or description.resolve() == spec.resolve():
            return spec
        if not description.is_file():
            raise EvidenceError(f"description file {description} is missing")
        text, plan = (path.read_text(encoding="utf-8", errors="replace").strip() for path in (description, spec))
        changed = self._changed()
        if not changed:
            # A workplace base can be the pushed branch: nothing is left to review, what this HEAD was reviewed against
            # stands. The PR's text can still be corrected; another spec cannot pass for the reviewed one.
            earlier = (self.store.review_at(self.repository.head()) or {}).get("requirements")
            if earlier == str(both_texts) and both_texts.is_file() and plan in both_texts.read_text(encoding="utf-8"):
                return both_texts
            return description if earlier == str(description) else spec
        if not self._documentation_only(changed):
            return spec
        if not run.approved("spec"):  # a no-spec run: its spec.md is a draft nobody approved
            return description
        # The reviewer sees the start of a long text: beside a long spec the description keeps a quarter of that room.
        # Its rest follows, so that a change there is a change of the requirements too.
        share = max(DESCRIPTION_CHARS - len(tr(self.BOTH_TEXTS, description="…", spec=plan)), DESCRIPTION_CHARS // 4)
        both = tr(self.BOTH_TEXTS, description=text[:share] + ("…" if text[share:] else ""), spec=plan)
        both_texts.write_text(both + (f"\n\n…{text[share:]}" if text[share:] else ""), encoding="utf-8")
        return both_texts

    def _changed(self) -> list[PurePosixPath]:
        return [PurePosixPath(path) for path in self.repository.patch(self.repository.default_base()).paths()]

    def _documentation_only(self, paths: list[PurePosixPath]) -> bool:
        """Whether the branch changes nothing but documentation the edit gate lets through without a run. A `.txt` is
        not enough here: requirements.txt and CMakeLists.txt change what is built."""
        return only_documentation(paths, self.repository.root) and all(path.suffix.lower() in DOC_SUFFIXES for path in paths)

    @classmethod
    def _grows(cls, receipt: dict, accept_growth: str | None) -> bool:
        """True (publish stops) when a later round's fixes added more code than they removed and the blockers did not
        get fewer: another patch would grow it again; the solution has to get simpler. A dispute after the round makes
        them fewer, and a reason accepted for this round (a publish cut short after it) stands."""
        convergence, now = receipt.get("convergence"), len(cls._open(receipt))
        if not convergence or now == 0 or now < convergence["before"] \
                or convergence["added"] <= convergence["removed"]:
            return False
        accepted = (accept_growth or "").strip() or convergence.get("accepted")
        if accepted:
            print("! " + tr("код исправлений растет без убывания P0–P1, автор принял это: {reason}", reason=accepted))
            convergence["accepted"] = accepted  # kept with the receipt: a later publish keeps it in the PR
            return False
        print(tr("publish остановлен: исправления добавили {added} строк кода и убрали {removed}, а P0–P1 не стало меньше "
                 "(было {before}, стало {now}). Упрости решение — убери код или замени эвристику простым отказом — и "
                 "запусти publish снова; если упростить нельзя, publish --accept-growth '<почему>'", **{**convergence, "now": now}))
        return True

    def merge(self, number: str) -> int:
        """Merges the PR when its head, as the PR tool has it, has a passing test run and a review without open P0-P1."""
        try:
            head, command = self.repository.adapter.merge(self.repository.root, number)
        except ADAPTER_FAILED as error:
            raise EvidenceError(str(error)) from error
        verdict = Evidence(self.repository, self.store).verdict(("test", "review"), head=head)
        if not verdict.passed:
            print(tr("мерж PR {number} остановлен, у его head {head} нет доказательств:", number=number, head=head[:10])
                  + "\n- " + "\n- ".join(verdict.problems))
            return 1
        result = run(command, self.repository.root, 120)
        print((result.stdout + result.stderr).strip())
        log(f"merge {number} head={head[:10]} exit={result.returncode}")
        return 0 if result.returncode == 0 else 1

    def check(self, kind: str) -> int:
        kinds = ("test", "review") if kind == "all" else (kind,)
        verdict = Evidence(self.repository, self.store).verdict(kinds)
        for line in verdict.summary + [f"warning: {line}" for line in verdict.warnings] + [f"missing: {line}" for line in verdict.problems]:
            print(line)
        return 0 if verdict.passed else 1


# The folder is part of the command: StateM keeps the runs of each working copy apart.
NO_RUN = "нет активного запуска StateM: cd {root} && statem start ~/.claude/statem/dev-task.yaml --run-id <задача>"


def task_command(options) -> int:
    """approved spec|plan, no-spec REASON: the task's approvals in the project's active StateM run."""
    folder = Path(options.repo).expanduser()
    run, root = TaskRun.active(folder), shlex.quote(str(ProjectState(folder).root()))
    if options.action == "no-spec":
        if run is None:
            try:
                run = TaskRun.start(folder)
            except RuntimeError as error:
                print(tr("запуск StateM не начат, исключение не записано: {error}", error=str(error)), file=sys.stderr)
                return 1
            print(tr("начат запуск StateM {run}", run=str(run.directory)))
        run.declare_exception(options.reason)
        print(tr("записано: правки без ТЗ и плана, поведение не меняется ({reason}); довод проверит ревьюер", reason=options.reason))
        if run.node() == "spec":
            print(tr("Дальше: cd {root} && statem goto build --yes", root=root))
        return 0
    if run is None:
        print(tr(NO_RUN, root=root), file=sys.stderr)
        return 1
    if run.approved(options.kind):
        print(f"{TaskRun.FILES[options.kind]}: approved")
        return 0
    if run.exception():
        print(f"{TaskRun.FILES[options.kind]}: not needed, the change keeps behaviour ({run.exception()})")
        return 0
    print(tr("{name} не утвержден человеком или изменен после утверждения: {path}", name=TaskRun.FILES[options.kind],
             path=str(run.path(options.kind))), file=sys.stderr)
    return 1


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action", required=True)
    approved = commands.add_parser("approved", help="whether the person approved the spec or the plan of the active run")
    approved.add_argument("kind", choices=("spec", "plan"))
    approved.add_argument("--repo", default=os.getcwd())
    no_spec = commands.add_parser("no-spec", help="edit without a spec and a plan: the change keeps behaviour")
    no_spec.add_argument("reason")
    no_spec.add_argument("--repo", default=os.getcwd())
    publish = commands.add_parser("publish", help="tests, review and the PR in one command")
    publish.add_argument("--repo", default=os.getcwd())
    publish.add_argument("--tests", action="append", default=[], metavar="RUNNER",
                         help="a test command, as one string; repeat it for every suite")
    publish.add_argument("--description", type=Path, help="the PR description (default: spec.md of the active "
                                                          "StateM run); the reviewer's requirements are that spec.md, "
                                                          "this file only for a no-spec change or "
                                                          "documentation without a run, and both for "
                                                          "documentation beside an approved run")
    publish.add_argument("--title")
    publish.add_argument("--large-diff", metavar="REASON")
    publish.add_argument("--no-behavior-change", metavar="REASON")
    publish.add_argument("--accept-growth", metavar="REASON",
                         help="publish although a later round's fixes grew the code and the P0-P1 did not get fewer")
    merge = commands.add_parser("merge", help="merge a PR whose head has tests and a review on record")
    merge.add_argument("number")
    merge.add_argument("--repo", default=os.getcwd())
    for name in ("test", "review", "dispute", "check", "status"):
        sub = commands.add_parser(name)
        sub.add_argument("--repo", default=os.getcwd())
        if name == "test":
            sub.add_argument("--cwd")
            sub.add_argument("--no-behavior-change", metavar="REASON",
                             help="the change keeps the behaviour (a refactoring): no test has to fail on the base")
            sub.add_argument("--timeout", type=int, default=3600)
            sub.add_argument("--base", help="an earlier commit to run the tests on, e.g. after a push (see review --base)")
            sub.add_argument("argv", nargs=argparse.REMAINDER)
        if name == "review":
            sub.add_argument("--requirements", required=True, type=Path)
            sub.add_argument("--base", help="an earlier commit to review from, e.g. after a push; it must hold every "
                                            "commit not yet in the publication base")
            sub.add_argument("--large-diff", metavar="REASON",
                             help=f"review a diff over {SPLIT_LINES} lines of code that cannot be split into PRs; the "
                                  "reason goes to the reviewer and is shown at the gate; give it in every round")
        if name == "dispute":
            sub.add_argument("number", type=int)
            sub.add_argument("--reason", required=True)
        if name == "check":
            sub.add_argument("kind", choices=("test", "review", "all"))
    options = parser.parse_args(arguments)
    forget_git_context()
    if options.action in ("approved", "no-spec"):
        return task_command(options)
    try:
        cli = EvidenceCommands(Repository(Path(options.repo)))
        if options.action == "test":
            argv = options.argv[1:] if options.argv[:1] == ["--"] else options.argv
            return cli.test(argv, options.cwd, options.timeout, options.no_behavior_change, options.base)
        if options.action == "review":
            return cli.review(options.requirements.expanduser().resolve(), options.base, options.large_diff)
        if options.action == "dispute":
            return cli.dispute(options.number, options.reason)
        if options.action == "publish":
            # A runner is one command: the shell reader splits it as the shell would (no shell runs it).
            runners = [ShellCommand(runner).commands() for runner in options.tests]
            if any(len(commands) != 1 for commands in runners):
                raise EvidenceError("--tests takes one command; give --tests once per command")
            return cli.publish([commands[0] for commands in runners],
                               options.description.expanduser().resolve() if options.description else None,
                               options.title, options.large_diff, options.no_behavior_change, options.accept_growth)
        if options.action == "merge":
            return cli.merge(options.number)
        return cli.check("all" if options.action == "status" else options.kind)
    except EvidenceError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
