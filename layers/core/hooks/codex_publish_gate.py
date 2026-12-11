"""PreToolUse hook: a pull request is published only with a review of its own diff on record.

Publishing makes a PR visible to reviewers: `gh pr create` without --draft, `gh pr ready [N]`, and the
publishing commands of a workplace version control adapter (review_common.VcsRegistry). Drafts and pushes
are not checked here (review_gate.py checks pushes, for git and gh only).

A gh PR is published in two steps: `gh pr create --draft`, then `gh pr ready N`. `gh pr create` without --draft is
refused: which code it sends (a fork's branch, local commits it pushes, a refspec, another host) can only be guessed
before the PR exists. `gh pr ready N` publishes the PR's head against its base as GitHub has them, in the repository
-R names. The hook runs no reviewer: it builds that diff, spelled as review_evidence.py spells the diff it reviews, and
lets the command through when a review of exactly that diff is on record with no undisputed P0-P1. A PR stacked on
another one's branch may instead have the whole stack reviewed, from where the default branch meets its head, as the
review rules ask: that diff holds every change of the PR. It has no exemption: a
repository that may take direct pushes still gets its PRs reviewed. A crash before the command is recognised as a
publication lets it through with a warning; a failure after that denies it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_common import PatchSet, Publication, PullRequestSource, blocks, run  # noqa: E402
from hook_text import tr  # noqa: E402
from review_evidence import ReceiptStore  # noqa: E402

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
    """Lets a publication through when a review on record covers exactly its diff."""

    def __init__(self, publication: Publication):
        self.publication = publication
        self.commits: tuple[str, str] | None = None  # the PR's (head, base) once GitHub named them
        self.url = ""  # the PR's address: its host and repository, whatever -R, GH_REPO or a URL argument named

    def published(self) -> tuple[PatchSet | None, str]:
        """The diff the command publishes, spelled as review_evidence spells the diff it reviews; (None, why) when this
        clone cannot tell. For `gh pr ready [N]`: the PR's head and base as GitHub has them, in the repository -R names,
        from the commit where they meet to the head, with full object ids. An adapter gives its own diff."""
        p = self.publication
        if p.vcs != "gh":
            return PatchSet(PullRequestSource(p).patch()), ""
        if p.slug == Publication.UNKNOWN_REPO:
            return None, tr("репозиторий задан в команде через GH_REPO или GH_HOST: назови его через -R")
        repo = p.repo
        try:
            head, base, self.url = (self.github(["pr", "view", *([p.pr] if p.pr else []), "--json", "headRefOid,baseRefOid,url",
                                                 "-q", '.headRefOid + " " + .baseRefOid + " " + .url']).split() + ["", "", ""])[:3]
        except (OSError, subprocess.SubprocessError, RuntimeError) as error:
            return None, tr("GitHub не ответил, какой код у PR: {error}", error=str(error)[:200])
        if not head or not base:
            return None, tr("GitHub не ответил, какой код у PR: {error}", error=f"{head!r} {base!r}")
        missing = [name for name in (base, head) if run(["git", "cat-file", "-e", f"{name}^{{commit}}"], repo, 30).returncode != 0]
        if missing:
            return None, tr("коммита {missing} нет в этом клоне: git fetch origin", missing=", ".join(missing))
        self.commits = (head, base)
        start = run(["git", "merge-base", base, head], repo, 30).stdout.strip()
        if not start:
            return None, tr("у {head} и базы {base} нет общего коммита", head=head, base=base)
        # From the root's view whatever directory the command runs in, as review_evidence diffs from the root.
        diff = run(["git", "diff", "--full-index", "--no-relative", start, head], repo, 600)
        if diff.returncode != 0:
            return None, tr("git diff не выполнен: {error}", error=diff.stderr.strip()[:200])
        return PatchSet(diff.stdout), ""

    def github(self, args: list[str]) -> str:
        """gh's answer, from the repository the command publishes to; RuntimeError when it gives none."""
        slug = self.publication.slug
        result = run(["gh", *args], self.publication.repo, 60, {**os.environ, "GH_REPO": slug} if slug else None)
        answer = result.stdout.strip()
        if result.returncode != 0 or not answer:
            raise RuntimeError(result.stderr.strip()[:200] or "empty answer")
        return answer

    def stack(self) -> PatchSet | None:
        """The diff of the whole stack under a PR whose base is not the default branch: from where the default branch
        (as GitHub has it) meets the PR's head. None when the PR goes into the default branch, or when the stack does
        not hold every commit of the PR (a base older than the default branch)."""
        if self.commits is None:
            return None
        head, base = self.commits
        repo = self.publication.repo
        where = re.match(r"https?://([^/]+)/([^/]+)/([^/]+)/pull/\d+$", self.url)
        if not where:
            return None
        host, owner, name = where.groups()
        try:
            default = self.github(["api", "--hostname", host, f"repos/{owner}/{name}/commits/HEAD", "--jq", ".sha"])
        except (OSError, subprocess.SubprocessError, RuntimeError):
            return None
        if default == base or run(["git", "cat-file", "-e", f"{default}^{{commit}}"], repo, 30).returncode != 0:
            return None
        start = run(["git", "merge-base", default, head], repo, 30).stdout.strip()
        own = run(["git", "merge-base", base, head], repo, 30).stdout.strip()
        if not start or run(["git", "merge-base", "--is-ancestor", start, own], repo, 30).returncode != 0:
            return None
        diff = run(["git", "diff", "--full-index", "--no-relative", start, head], repo, 600)
        return PatchSet(diff.stdout) if diff.returncode == 0 else None

    @staticmethod
    def recorded_review(patches: PatchSet) -> tuple[dict | None, str]:
        """(receipt, "") when review_evidence recorded a review of exactly this diff and it lets it out; otherwise
        (None, why). The same diff is the same reviewed change wherever it sits, as review_evidence's reuse has it."""
        receipt = ReceiptStore().review_by_digest(patches.digest())
        if not receipt:
            return None, tr("нет ревью этого диффа")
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
        if self.publication.vcs == "gh" and self.publication.action == "create":
            return "deny", tr("PR публикуется в два шага: gh pr create --draft, затем gh pr ready <номер>. Хук проверяет "
                              "ревью диффа PR таким, каким его видит GitHub, а до создания PR этот дифф можно только угадать.")
        patches, why = self.published()
        if patches is not None and not patches.parts:
            return "allow", ""
        receipt = None
        if patches is not None:
            receipt, why = self.recorded_review(patches)
            stack = self.stack() if receipt is None and why == tr("нет ревью этого диффа") else None
            if stack is not None and ReceiptStore().review_by_digest(stack.digest()):
                patches = stack  # the stack's review decides, blockers and all
                receipt, why = self.recorded_review(stack)
        if receipt is None:
            log(f"{self.publication.repo}: not published: {why}")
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
