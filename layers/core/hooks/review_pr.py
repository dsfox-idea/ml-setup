"""A code review the person asks for: an open PR by number or link, commits, or the committed changes of the current
branch.

The same engine as `review_evidence.py publish` (reviewer choice, prompt, checklist, proof runs in a sandbox), but
outside a publication: nothing is recorded, nothing blocks, nothing is posted. The findings are printed.

    review_pr.py [TARGET] [--repo DIR] [--requirements FILE]

TARGET is a PR number or link of the working copy's system (a GitHub PR for git; a workplace layer adds its own), or in
git a commit (its hash, HEAD~n) or a range `<from>..<to>`, reviewed with the commit messages as the requirements.
Digits only are a PR number: give more of a hash that starts with them.
Without it, the branch from the publication base to HEAD is reviewed, with its commit messages as the requirements.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_common import DESCRIPTION_CHARS, GitAdapter, LimitReached, PatchSet, PrSource, ReviewSandbox, forget_git_context, run  # noqa: E402
from review_evidence import (  # noqa: E402
    REVIEW_SECONDS, SPLIT_LINES, EvidenceError, Repository, ReviewerChoice, gate_dir, log, show_findings,
)


class OnRequestReview:
    """One review of a PR or of the current branch in the working copy holding `path`."""

    def __init__(self, path: Path):
        self.repository = Repository(path)
        self.adapter = self.repository.adapter
        self.root = self.repository.root

    def run(self, target: str | None, requirements: Path | None) -> int:
        # A review in place owns the working copy from the status check to the restore: a second one would switch
        # the copy under the first.
        with CopyLock(self.root) if self.in_place else contextlib.nullcontext():
            return self._run(target, requirements)

    @property
    def in_place(self) -> bool:
        """A system without throwaway copies: the reviewer works in the working copy itself."""
        return not isinstance(self.adapter, GitAdapter)

    def _run(self, target: str | None, requirements: Path | None) -> int:
        if target:
            number = self.adapter.pr_number(self.root, target)
            source = self.adapter.commits(self.root, target) if number is None else self.adapter.pr_source(self.root, number)
            if source is None:
                raise EvidenceError(f"{target} is not a PR number or link of this {self.repository.vcs} working copy" + (
                    "" if self.in_place else ", nor a commit (its hash, HEAD~n) or a range <from>..<to>. A branch is reviewed "
                                             "checked out, without an argument"))
            label = f"commits {target} ({source.revision[:10]})" if number is None else f"PR {number}"
        else:
            number, source, label = None, self._branch(), "branch"
        text = requirements.read_text(encoding="utf-8", errors="replace") if requirements else \
            f"{source.title}\n\n{source.description}".strip()
        patches = PatchSet(source.patch)
        if not patches.parts:
            raise EvidenceError(f"{label}: no changes to review")
        self._warn(text, patches)
        if source.revision is not None:
            return self._review(label, text, patches, source.revision)
        if self.repository.is_clean(untracked=False) is not True:
            status = run(self.adapter.status_command(False), self.root, 600).stdout
            raise EvidenceError(f"the working copy {self.root} has uncommitted changes; {label} would be checked out "
                                f"over them. Commit or stash them first:\n{status.strip()[:1500]}")
        # Saved before the checkout: a checkout cut short by Ctrl+C or SIGTERM is restored as well.
        saved = self.adapter.pr_saved(self.root)
        try:
            log(f"review-pr {label}: checking out in place, restore {saved}")
            self.adapter.pr_checkout(self.root, number)
            code = self._review(label, text, patches, "HEAD")
        finally:
            restored = self._restore(label, saved)
        return code if restored else 1

    def _restore(self, label: str, saved: str) -> bool:
        try:
            self.adapter.pr_restore(self.root, saved)
            log(f"review-pr {label}: restored {saved}")
            return True
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            log(f"review-pr {label}: restore of {saved} failed: {error}")
            print(f"! the working copy {self.root} is still on {label}; before the review it was on {saved}, bring it back "
                  f"by hand: {error}", file=sys.stderr)
            return False

    def _branch(self) -> PrSource:
        """The diff, the messages and the reviewed tree are of one commit: HEAD is read once and checked after."""
        if self.repository.is_clean(untracked=False) is not True:
            raise EvidenceError("uncommitted changes: the reviewer reads commits, commit first")
        head = self.repository.head()
        base = self.repository.default_base()
        source = PrSource("", self.adapter.commit_messages(self.root, base, head), self.repository.patch(base).text(), head)
        if self.repository.head() != head:
            raise EvidenceError("HEAD moved while the diff was read; run the review again")
        return source

    @staticmethod
    def _warn(text: str, patches: PatchSet) -> None:
        if not text:
            print("! no description or commit messages: the reviewer checks the code alone")
        size = patches.changed_lines()
        if size > SPLIT_LINES:
            print(f"! {size} changed lines of code (over {SPLIT_LINES}): a review of a diff this large misses more")
        if patches.truncated:
            print("! the diff is longer than the reviewer reads: its end is cut off")

    def _review(self, label: str, text: str, patches: PatchSet, revision: str) -> int:
        workdir = patches.workdir(self.root)
        started = time.time()
        # In place the status check does not see a switch to another commit: HEAD is compared as well.
        before = self.repository.head() if self.in_place else None

        def attempt(reviewer):
            deadline = time.monotonic() + REVIEW_SECONDS
            try:
                sandbox = ReviewSandbox(self.root, workdir, self.adapter, revision=revision, status=ReviewSandbox.STATUS)
                with sandbox as cwd:
                    return reviewer.review_and_prove(text[:DESCRIPTION_CHARS], patches.text(), cwd, sandbox.scratch,
                                                     deadline=deadline)
            except LimitReached:
                raise
            except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                log(f"review-pr {label} failed: {reviewer.label}: {type(error).__name__}: {error}")
                raise EvidenceError(f"review by {reviewer.label} failed ({type(error).__name__}: {str(error)[:300]})") from error

        reviewer, answer, _switched = ReviewerChoice.run(ReviewerChoice.make(workdir), workdir, attempt)
        if before is not None and self.repository.head() != before:
            raise EvidenceError(f"the working copy moved to another commit during the review of {label}: the reviewer "
                                "read other code; run it again")
        log(f"review-pr {label} findings={len(answer['findings'])} cost={reviewer.cost_usd} "
            f"seconds={round(time.time() - started, 1)}")
        print(f"{reviewer.label}: {answer.get('summary', '')}")
        show_findings(list(reviewer.warnings), answer["findings"])
        return 0


class CopyLock:
    """One review in place per working copy. A lock left by a killed run names its file: delete it by hand."""

    def __init__(self, root: Path):
        self.path = gate_dir() / f"review-pr-{hashlib.sha256(str(root).encode()).hexdigest()[:16]}.lock"

    def __enter__(self) -> "CopyLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise EvidenceError(f"another review uses this working copy in place (lock {self.path}); wait for it to "
                                "end, or delete the lock if no review runs") from None
        with os.fdopen(descriptor, "w") as handle:
            handle.write(f"{os.getpid()}\n")
        return self

    def __exit__(self, *details) -> None:
        self.path.unlink(missing_ok=True)


def end_on_signals() -> None:
    """SIGTERM and SIGHUP (a background run stopped) end Python without `finally`: they become an exception, so a
    working copy checked out in place is restored. run_tree keeps these handlers and kills its child on them."""
    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) is signal.SIG_DFL:
            signal.signal(getattr(signal, name), stop)


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("target", nargs="?", help="a PR number or link, a commit or <from>..<to>; without it, the current branch")
    parser.add_argument("--repo", default=os.getcwd(), help="a folder of the working copy (default: the current one)")
    parser.add_argument("--requirements", type=Path, help="a file to use instead of the PR description")
    options = parser.parse_args(arguments)
    forget_git_context()
    try:
        requirements = options.requirements.expanduser().resolve() if options.requirements else None
        if requirements and (not requirements.is_file() or requirements.stat().st_size == 0):
            raise EvidenceError(f"requirements file {requirements} is missing or empty")
        return OnRequestReview(Path(options.repo)).run(options.target, requirements)
    except (EvidenceError, RuntimeError, NotImplementedError, OSError, subprocess.SubprocessError, ValueError) as error:
        print(f"review not done: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    end_on_signals()
    sys.exit(main(sys.argv[1:]))
