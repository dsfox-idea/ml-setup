"""A code review the person asks for: an open PR by number or link, or the committed changes of the current branch.

The same engine as `review_evidence.py publish` (reviewer choice, prompt, checklist, proof runs in a sandbox), but
outside a publication: nothing is recorded, nothing blocks, nothing is posted. The findings are printed.

    review_pr.py [TARGET] [--repo DIR] [--requirements FILE]

TARGET is a PR number or link of the working copy's system (a GitHub PR for git; a workplace layer adds its own).
Without it, the branch from the publication base to HEAD is reviewed, with its commit messages as the requirements.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_common import DESCRIPTION_CHARS, PatchSet, PrSource, ReviewSandbox, run  # noqa: E402
from review_evidence import (  # noqa: E402
    REVIEW_SECONDS, SPLIT_LINES, EvidenceError, Repository, ReviewerChoice, log, show_findings,
)


class OnRequestReview:
    """One review of a PR or of the current branch in the working copy holding `path`."""

    def __init__(self, path: Path):
        self.repository = Repository(path)
        self.adapter = self.repository.adapter
        self.root = self.repository.root

    def run(self, target: str | None, requirements: Path | None) -> int:
        if target:
            number = self.adapter.pr_number(self.root, target)
            if number is None:
                raise EvidenceError(f"{target} is not a PR number or link of this {self.repository.vcs} working copy")
            source = self.adapter.pr_source(self.root, number)
            label = f"PR {number}"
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
        saved = self.adapter.pr_checkout(self.root, number)
        log(f"review-pr {label}: checked out in place, restore {saved}")
        try:
            return self._review(label, text, patches, "HEAD")
        finally:
            try:
                self.adapter.pr_restore(self.root, saved)
                log(f"review-pr {label}: restored {saved}")
            except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                log(f"review-pr {label}: restore of {saved} failed: {error}")
                print(f"! the working copy is still on {label}; bring it back by hand ({error})", file=sys.stderr)

    def _branch(self) -> PrSource:
        if self.repository.is_clean(untracked=False) is not True:
            raise EvidenceError("uncommitted changes: the reviewer reads commits, commit first")
        base = self.repository.default_base()
        return PrSource("", self.adapter.commit_messages(self.root, base), self.repository.patch(base).text(), "HEAD")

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
        reviewer = ReviewerChoice.make(workdir)
        deadline = time.monotonic() + REVIEW_SECONDS
        started = time.time()
        try:
            sandbox = ReviewSandbox(self.root, workdir, self.adapter, revision=revision, status=ReviewSandbox.STATUS)
            with sandbox as cwd:
                answer = reviewer.review_and_prove(text[:DESCRIPTION_CHARS], patches.text(), cwd, sandbox.scratch,
                                                   deadline=deadline)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            log(f"review-pr {label} failed: {reviewer.label}: {type(error).__name__}: {error}")
            raise EvidenceError(f"review by {reviewer.label} failed ({type(error).__name__}: {str(error)[:300]})") from error
        log(f"review-pr {label} findings={len(answer['findings'])} cost={reviewer.cost_usd} "
            f"seconds={round(time.time() - started, 1)}")
        print(f"{reviewer.label}: {answer.get('summary', '')}")
        show_findings(list(reviewer.warnings), answer["findings"])
        return 0


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("target", nargs="?", help="a PR number or link; without it, the current branch")
    parser.add_argument("--repo", default=os.getcwd(), help="a folder of the working copy (default: the current one)")
    parser.add_argument("--requirements", type=Path, help="a file to use instead of the PR description")
    options = parser.parse_args(arguments)
    try:
        requirements = options.requirements.expanduser().resolve() if options.requirements else None
        if requirements and (not requirements.is_file() or requirements.stat().st_size == 0):
            raise EvidenceError(f"requirements file {requirements} is missing or empty")
        return OnRequestReview(Path(options.repo)).run(options.target, requirements)
    except (EvidenceError, RuntimeError, NotImplementedError, OSError, subprocess.SubprocessError, ValueError) as error:
        print(f"review not done: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
