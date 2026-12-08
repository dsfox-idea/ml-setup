"""PreToolUse hook: Codex reviews a pull request before it is published.

Publishing makes a PR visible to reviewers: `gh pr create` without --draft, `gh pr ready [N]`, and the
publishing commands of a workplace version control adapter (review_common.VcsRegistry). Drafts and pushes
are not checked here.

Codex (review_model of the person's Codex configuration, else its model; medium effort, read-only sandbox) gets the PR diff without documents and
the PR description as the requirement. Findings P0-P1 deny the command once per diff; publishing
the same diff again is allowed with a warning, so a disputed finding does not lock the PR. P2-P3
are shown as a warning. A verdict is remembered per diff and not repeated. A crash before the command is
recognised as a publication lets it through with a warning; a failure after that denies it. A commit whose
diff review_evidence.py already had Codex review in every round, without open P0-P1, is not reviewed a second time.

Manual mode for PRs published in a web UI:
    codex_publish_gate.py --gh-pr N --repo DIR
    codex_publish_gate.py --pr ID --vcs NAME [--repo DIR]   (a workplace adapter's PR)
A stacked PR is reviewed as its own layer: --base PARENT --head BRANCH (the working copy should be
checked out at BRANCH, Codex reads it for context).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_common import (  # noqa: E402
    BLOCKING, LEFTOVERS, CodexReviewer, PatchSet, Publication, PullRequestSource, ReviewSandbox, VcsRegistry,
    WorkingCopyChanged, blocks, proof_label, settled, run,
)
from hook_text import tr  # noqa: E402
from review_evidence import EvidenceError, ReceiptStore, Repository  # noqa: E402

HOME = Path.home()
STATE_DIR = HOME / ".claude" / "codex-review"
MARKS = STATE_DIR / "publish"
LOG = STATE_DIR / "gate.log"


# The hook is registered with 900 s (tests/test_hook_budgets.py); past it the agent runs the command unchecked.
HOOK_LIMIT = 880


def log(message: str) -> None:
    """Best effort: a full disk must not turn a denial into an exception, which lets the command through."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    except OSError:
        pass


ANSWERED = threading.Lock()  # the watchdog and the gate may both answer: only the first one is printed


def emit(decision: str, message: str) -> None:
    if not ANSWERED.acquire(blocking=False):
        return
    if decision == "deny":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": message},
                          "systemMessage": message.splitlines()[1] if "\n" in message else message}, ensure_ascii=False),
              flush=True)
    elif message:
        print(json.dumps({"systemMessage": message}, ensure_ascii=False), flush=True)


OVERRUN = threading.Event()


def overrun() -> None:
    """Every step has a limit, but their sum can pass the hook's: deny before the agent drops the hook."""
    OVERRUN.set()
    emit("deny", tr("Публикация PR остановлена: Codex-ревью не уложилось в {hook_limit} с. Повтори команду.", hook_limit=HOOK_LIMIT))
    LEFTOVERS.abandon()  # os._exit skips every cleanup: the reviewer and its copy would outlive the hook
    os._exit(0)


class PublishGate:
    """Reviews a publication once per diff and decides whether it may proceed."""

    def __init__(self, publication: Publication, status: int = ReviewSandbox.CLEANUP):
        self.publication = publication
        # The hook's time runs from here: the diff and the review copy count against CodexReviewer.TIMEOUT.
        self.deadline = time.monotonic() + CodexReviewer.TIMEOUT
        # Seconds for the status of a working copy used in place after the review: the hook keeps the short default
        # to stay inside its own limit, a manual run waits as long as that status needs (a large arc copy: minutes).
        self.status = status

    def revision(self) -> str | None:
        """The commit the published code is at, for the review copy; None when this clone does not have it."""
        publication = self.publication
        if publication.head:
            return publication.head
        # `gh pr create` publishes the local branch; `gh pr ready [N]` the PR's head on GitHub.
        if publication.vcs != "gh" or publication.action == "create":
            return "HEAD"
        try:
            result = run(["gh", "pr", "view", *([publication.pr] if publication.pr else []), "--json", "headRefOid", "-q",
                          ".headRefOid"], publication.repo, 60)
        except (OSError, subprocess.SubprocessError):
            return None
        commit = result.stdout.strip()
        if result.returncode != 0 or not commit:
            return None
        present = run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], publication.repo, 30).returncode == 0
        return commit if present else None

    def recorded_codex_review(self, patches: PatchSet, revision: str | None) -> dict | None:
        """The review_evidence receipt of the published commit when it is exactly this diff, Codex reviewed every round
        of it, and nothing in it stops publishing: the same reviewer is not run twice on the same code. A round reviews
        only the changes since the previous one, so a chain with a Claude round in it does not count."""
        # An existing PR of a workplace adapter without a named commit is at one this clone may not be at: the "HEAD"
        # revision() puts in by default says nothing about it. A HEAD named on the command line is that commit.
        if revision is None or (revision == "HEAD" and self.publication.pr and not self.publication.head):
            return None
        try:
            repository = Repository(self.publication.repo)
            store = ReceiptStore()
            # review_evidence keys a receipt by Repository.head(); an adapter's resolve may return "HEAD" as it is.
            head = repository.head() if revision == "HEAD" else repository.adapter.resolve(repository.root, revision)
            pointer = store.review_pointer(head)
            if not pointer or pointer.get("digest") != patches.digest():
                return None
            receipt = store.review_by_digest(pointer["digest"])
            # Reviews of one diff on two commits share a file: it must be this commit's.
            if not receipt or receipt.get("head") != head or receipt.get("proof_problem"):
                return None
            reviewers = receipt.get("reviewers") or ([receipt["reviewer"]] if receipt.get("round", 1) == 1 else [])
            if not reviewers or not all(str(name).startswith("Codex") for name in [*reviewers, receipt["reviewer"]]):
                return None
            disputed = receipt.get("disputes") or {}
            if any(blocks(item) and str(index) not in disputed for index, item in enumerate(receipt["findings"], 1)):
                return None
            return receipt
        except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError, EvidenceError) as error:
            # The shortcut is optional: anything unusable leaves the gate's own review.
            log(f"no usable recorded review ({type(error).__name__}: {error})")
            return None

    def check(self) -> tuple[str, str]:
        """Returns (decision, message): decision is allow, warn or deny."""
        source = PullRequestSource(self.publication)
        patches = PatchSet(source.patch())
        if not patches.parts:
            return "allow", ""
        mark = MARKS / f"{patches.digest()}.json"
        try:
            previous = json.loads(mark.read_text(encoding="utf-8")) if mark.is_file() else None
        except (OSError, ValueError) as error:  # a verdict cut off mid-write is no verdict
            log(f"unreadable verdict {mark}: {error}")
            previous = None
        # Only a whole verdict counts: one without a boolean `blocking` decided nothing, and a mark written before
        # reviews reported `completed` may hold a review that stopped short: review again.
        if isinstance(previous, dict) and isinstance(previous.get("blocking"), bool) and previous.get("completed") is True:
            if previous.get("blocking"):
                return "warn", (
                    tr("Публикация того же диффа поверх находок Codex P0–P1 без изменений кода. Отчет: {report}", report=previous.get('report', ''))
                )
            if not previous.get("retry"):
                return "allow", ""
            # A verdict without blocking findings that a new review could change (it can run them now): review again.
        revision = self.revision()
        recorded = self.recorded_codex_review(patches, revision)
        if recorded is not None:
            log(f"{self.publication.repo}: diff {patches.digest()[:12]} already reviewed by {recorded['reviewer']}, no second run")
            return "allow", tr("Codex уже проверил этот дифф через review_evidence ({reviewer}): {summary}",
                               reviewer=recorded["reviewer"], summary=recorded.get("summary", ""))
        started = time.time()
        workdir = patches.workdir(self.publication.repo)
        reviewer = CodexReviewer(workdir)
        try:
            if revision is None:
                # The PR's commit is not in this clone: a copy at HEAD would hold other code, so nothing is run.
                verdict = reviewer.review_and_prove(source.description(), patches.text(), workdir, None, self.deadline,
                                                    no_runs=tr("коммита PR нет в этом клоне (git fetch)"))
            else:
                # A copy to run reproductions in (git worktree at the PR's commit, or the working copy checked after).
                sandbox = ReviewSandbox(self.publication.repo, workdir, VcsRegistry.for_name(self.publication.vcs),
                                        revision, self.status)
                with sandbox as cwd:
                    verdict = reviewer.review_and_prove(source.description(), patches.text(), cwd, sandbox.scratch,
                                                        self.deadline)
        except RuntimeError as error:
            if isinstance(error, WorkingCopyChanged):
                # A voided review is not a failure of the gate: the publication waits, like one with findings.
                return "deny", tr("Публикация PR остановлена: {error}", error=error)
            raise
        findings = verdict.get("findings", [])
        blocking = [item for item in findings if blocks(item)]
        unconfirmed = [item for item in findings if item.get("priority") in BLOCKING and not blocks(item)]
        report = self._report(patches, verdict, time.time() - started, reviewer.label)
        # Remembered always, so a second publication of a diff with blocking findings passes with a warning; `retry`
        # (a failed rerun, a missing PR commit) makes a verdict without them be reviewed again.
        MARKS.mkdir(parents=True, exist_ok=True)
        mark.write_text(json.dumps({"blocking": bool(blocking), "report": str(report), "completed": True,
                                    "retry": not settled(reviewer.warnings)}), encoding="utf-8")
        listing = "\n".join(
            f"- {item['priority']} {item['file']}:{item['line']} — {item['title']} "
            f"[{proof_label(item)}]. {item['body']}" for item in findings
        )
        notes = "".join(f"\n! {warning}" for warning in reviewer.warnings)
        summary = (tr("{label}: {findings} находок, P0–P1 блокируют: {blocking}, не подтверждено: {unconfirmed}. Отчет: {report}{notes}", label=reviewer.label, findings=len(findings), blocking=len(blocking), unconfirmed=len(unconfirmed), report=report, notes=notes))
        if blocking:
            return "deny", (
                tr("Публикация PR остановлена: независимое ревью Codex нашло P0–P1. Исправь (с тестом, где это поведение) или объясни пользователю, почему это не дефект; повторная публикация того же диффа пройдет с предупреждением.\n{summary}\n{review}\n{listing}", summary=summary,
                   review=verdict.get("summary", ""), listing=listing)
            )
        if findings:
            return "warn", summary + "\n" + listing
        return "allow", summary

    def _report(self, patches: PatchSet, verdict: dict, seconds: float, label: str) -> Path:
        directory = STATE_DIR / "reports"
        directory.mkdir(parents=True, exist_ok=True)
        name = self.publication.pr or self.publication.repo.name
        path = directory / f"{time.strftime('%Y%m%d-%H%M%S')}-{self.publication.vcs}-{name}.md"
        lines = [f"# {label} review, {seconds:.0f} s", "", f"Repository: {self.publication.repo}",
                 f"PR: {self.publication.pr or '(current branch)'}", "Files: " + ", ".join(patches.files), "",
                 verdict.get("summary", ""), ""]
        for item in verdict.get("findings", []):
            proof = item.get("proof") or {}
            check = item.get("proof_check") or {}
            evidence = (tr("\n  Подтверждена запуском: `{command}` (код {code})", command=proof.get('command', ''),
                         code=check.get('exit_code'))
                        if item.get("confirmed") else f"\n  {proof_label(item).capitalize()}.")
            lines.append(f"- **{item['priority']}** `{item['file']}:{item['line']}` {item['title']}\n  {item['body']}{evidence}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path


def hook() -> int:
    try:
        payload = json.load(sys.stdin)
        if payload.get("tool_name") != "Bash":
            return 0
        publication = Publication.parse((payload.get("tool_input") or {}).get("command", ""), Path(payload.get("cwd") or os.getcwd()))
        if publication is None:
            return 0
    except Exception as error:  # a crash before a publication is recognised must not stop ordinary work
        log(f"gate error: {error!r}")
        print(json.dumps({"systemMessage": tr("Codex-ревью перед публикацией не выполнено: {error}", error=str(error)[:300])}, ensure_ascii=False))
        return 0
    global ANSWERED
    ANSWERED = threading.Lock()  # one hook call, one answer
    OVERRUN.clear()
    watchdog = threading.Timer(HOOK_LIMIT, overrun)
    watchdog.daemon = True
    watchdog.start()
    try:
        decision, message = PublishGate(publication).check()
    except Exception as error:  # a publication that was not reviewed does not go out
        decision, message = "deny", tr("Публикация PR остановлена: Codex-ревью не выполнено ({kind}: {error})",
                                     kind=type(error).__name__, error=str(error)[:300])
        log(f"gate error: {error!r}")
    finally:
        watchdog.cancel()
    emit(decision, message)
    if OVERRUN.is_set():
        watchdog.join(LEFTOVERS.BUDGET + 5)  # the watchdog removes the review copy and then ends the process
    return 0


def manual(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Codex review of a PR before publishing it in the UI")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--gh-pr")
    group.add_argument("--pr", help="PR of the version control system named by --vcs")
    parser.add_argument("--vcs", help="adapter name for --pr")
    parser.add_argument("--repo", default=os.getcwd())
    parser.add_argument("--base", help="parent branch of a stacked PR: review only its own layer")
    parser.add_argument("--head", help="branch of the stacked PR, required with --base")
    options = parser.parse_args(arguments)
    if bool(options.base) != bool(options.head):
        parser.error("--base and --head go together")
    if options.pr and not options.vcs:
        parser.error("--pr needs --vcs")
    vcs, pr = (options.vcs, options.pr) if options.pr else ("gh", options.gh_pr)
    action = "layer" if options.base else "publish"
    publication = Publication(vcs, action, Path(options.repo), pr, options.base, None, options.head)
    # Nothing limits a run from the command line: a working copy reviewed in place may take minutes to report status.
    decision, message = PublishGate(publication, ReviewSandbox.STATUS).check()
    print(decision.upper())
    print(message)
    return 2 if decision == "deny" else 0


if __name__ == "__main__":
    sys.exit(manual(sys.argv[1:]) if len(sys.argv) > 1 else hook())
