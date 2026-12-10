"""PreToolUse hook: a pull request is published only with a review of its own diff on record.

Publishing makes a PR visible to reviewers: `gh pr create` without --draft, `gh pr ready [N]`, and the
publishing commands of a workplace version control adapter (review_common.VcsRegistry). Drafts and pushes
are not checked here (review_gate.py checks pushes, for git and gh only).

The hook runs no reviewer: it reads the receipt review_evidence.py wrote for the published commit and lets the
command through when that review covers exactly this diff and leaves no undisputed P0-P1. It reads the PR's own
diff and commit (`gh pr ready N` publishes the PR's head, not the local branch), and it has no exemption: a
repository that may take direct pushes still gets its PRs reviewed. A crash before the command is recognised as a
publication lets it through with a warning; a failure after that denies it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_common import PatchSet, Publication, PullRequestSource, blocks, run  # noqa: E402
from hook_text import tr  # noqa: E402
from review_evidence import Evidence, ReceiptStore, Repository  # noqa: E402

HOME = Path.home()
STATE_DIR = HOME / ".claude" / "codex-review"
LOG = STATE_DIR / "gate.log"


# The hook is registered with 180 s (tests/test_hook_budgets.py); past it the agent runs the command unchecked. The
# PR's diff and commit come from gh with their own limits; the watchdog denies before the agent drops the hook.
HOOK_LIMIT = 170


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
    emit("deny", tr("Публикация PR остановлена: проверка ревью не уложилась в {hook_limit} с. Повтори команду.", hook_limit=HOOK_LIMIT))
    os._exit(0)


class PublishGate:
    """Lets a publication through when the review on record covers its diff."""

    def __init__(self, publication: Publication):
        self.publication = publication

    def revision(self) -> str | None:
        """The commit the published code is at; None when this clone does not have it."""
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

    def recorded_review(self, patches: PatchSet, revision: str | None) -> tuple[dict | None, str]:
        """(receipt, "") when the review_evidence receipt of the published commit lets it out; otherwise (None, why).
        The receipt is found as review_gate finds it, by the commit (its diff from the publication base was what the
        reviewer saw). An adapter's PR named without a commit can only be the checked-out branch: its diff must then
        be the reviewed one."""
        if revision is None:
            return None, tr("коммита PR нет в этом клоне: выгрузи ветку PR (git fetch, checkout)")
        repository = Repository(self.publication.repo)
        # review_evidence keys a receipt by Repository.head(); an adapter's resolve may return "HEAD" as it is.
        head = repository.head() if revision == "HEAD" else repository.adapter.resolve(repository.root, revision)
        receipt = Evidence(repository, ReceiptStore()).review_for(head)
        # Reviews of one diff on two commits share a file: it must be this commit's.
        if not receipt or receipt.get("head") != head:
            return None, tr("нет ревью этого диффа")
        if revision == "HEAD" and self.publication.pr and not self.publication.head and receipt.get("digest") != patches.digest():
            return None, tr("код PR не совпадает с выгруженной веткой: выгрузи ветку PR и проверь ее")
        if receipt.get("proof_problem"):
            return None, tr("перепроверка доказательств ревью не прошла: запусти review еще раз")
        disputed = receipt.get("disputes") or {}
        open_blocking = [item for index, item in enumerate(receipt["findings"], 1) if blocks(item) and str(index) not in disputed]
        if open_blocking:
            listed = "; ".join(f"{item['priority']} {item['file']}:{item['line']} {item['title']}" for item in open_blocking)
            return None, tr("в ревью есть неоспоренные P0–P1: {listed}", listed=listed)
        return receipt, ""

    def check(self) -> tuple[str, str]:
        """Returns (decision, message): decision is allow or deny."""
        patches = PatchSet(PullRequestSource(self.publication).patch())
        if not patches.parts:
            return "allow", ""
        receipt, why = self.recorded_review(patches, self.revision())
        if receipt is None:
            log(f"{self.publication.repo}: diff {patches.digest()[:12]} not published: {why}")
            return "deny", tr("Публикация PR остановлена: {why}. Сначала на ветке PR: review_evidence.py test -- <раннер> и "
                              "review --requirements <описание PR>; находки P0–P1 исправь или оспорь (dispute).", why=why)
        log(f"{self.publication.repo}: diff {patches.digest()[:12]} reviewed by {receipt['reviewer']}")
        return "allow", tr("ревью этого диффа есть ({reviewer}): {summary}", reviewer=receipt["reviewer"],
                           summary=receipt.get("summary", ""))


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
        print(json.dumps({"systemMessage": tr("проверка ревью перед публикацией не выполнена: {error}", error=str(error)[:300])}, ensure_ascii=False))
        return 0
    global ANSWERED
    ANSWERED = threading.Lock()  # one hook call, one answer
    OVERRUN.clear()
    watchdog = threading.Timer(HOOK_LIMIT, overrun)
    watchdog.daemon = True
    watchdog.start()
    try:
        decision, message = PublishGate(publication).check()
    except Exception as error:  # a publication whose review was not checked does not go out
        decision, message = "deny", tr("Публикация PR остановлена: ревью не проверено ({kind}: {error})",
                                     kind=type(error).__name__, error=str(error)[:300])
        log(f"gate error: {error!r}")
    finally:
        watchdog.cancel()
    emit(decision, message)
    if OVERRUN.is_set():
        watchdog.join(5)  # the watchdog's denial is being written: the process must not end before it is out
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:  # the manual mode is gone: a script that called it must not read success
        print("codex_publish_gate.py takes no arguments any more: review a PR with review_evidence.py review on its branch",
              file=sys.stderr)
        sys.exit(2)
    sys.exit(hook())
