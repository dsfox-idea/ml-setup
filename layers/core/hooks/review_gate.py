"""PreToolUse hook for Claude Code and Codex: a PR is published only with recorded evidence for HEAD.

Gated: `gh pr create` (not --draft), `gh pr ready`, and `git push` from a branch with an open non-draft PR.
Evidence comes from review_evidence.py, which runs the tests and an independent review itself: a passing test
run on HEAD and a review of the diff without undisputed P0-P1 (Claude reviews when Claude Code is installed,
otherwise Codex). The agent cannot write either. Pushes without a PR (a personal project's main) are not gated.

A crash before the command is recognised as a publication lets it through with a warning: the gate must not
stop ordinary work because of its own bug. Once it is recognised, evidence that cannot be checked, any failure,
or a check that runs past DEADLINE blocks it: a hook that runs past its own timeout would let it through.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_common import ShellCommand, run, windows_drive_path  # noqa: E402
from review_evidence import Evidence, EvidenceError, Repository  # noqa: E402

DEADLINE = 50  # seconds, inside the hook timeout of layer.json (tests/test_hook_budgets.py)
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


class OpenPullRequest:
    """Whether a branch (None: the one checked out in the directory) has an open PR that reviewers see."""

    @staticmethod
    def exists(directory: Path, branch: str | None = None) -> bool:
        if branch is None:
            command = ["gh", "pr", "view", "--json", "state,isDraft"]
        else:
            command = ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "state,isDraft"]
        try:
            result = run(command, directory, 20)
        except (OSError, subprocess.SubprocessError):
            return False  # no gh or no answer: nothing says a PR is open
        if result.returncode != 0:
            return False
        try:
            data = json.loads(result.stdout)
        except ValueError:
            return False
        pulls = data if isinstance(data, list) else [data]
        return any(isinstance(pull, dict) and pull.get("state") == "OPEN" and not pull.get("isDraft") for pull in pulls)


PUSH_OPTIONS_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec", "--signed"}


def pushed_branches(arguments: list[str]) -> list[str | None] | None:
    """Branches a `git push` sends (None: the checked-out one), or None when it publishes no code: --delete,
    --dry-run, or only tags."""
    words = arguments
    if set(words) & {"--delete", "-d", "--dry-run", "-n"}:
        return None
    positional, index = [], 0
    while index < len(words):
        word = words[index]
        if word in PUSH_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if not word.startswith("-"):
            positional.append(word)
        index += 1
    refspecs = positional[1:]
    if not refspecs:
        return [None]
    branches: list[str | None] = []
    for refspec in refspecs:
        target = refspec.lstrip("+").split(":", 1)[-1]
        if not target or target.startswith("refs/tags/"):
            continue  # `:branch` deletes it; tags are not code under review
        if target == "HEAD":
            branches.append(None)
        else:
            branches.append(target.removeprefix("refs/heads/"))
    return branches or None


def git_subcommand(words: list[str], directory: Path) -> tuple[str | None, Path]:
    """`git -C dir -c k=v push ...` -> ("push", dir)."""
    index = 1
    while index < len(words) and words[index].startswith("-"):
        option = words[index]
        if option in GIT_OPTIONS_WITH_VALUE and index + 1 < len(words):
            if option == "-C":
                target = Path(windows_drive_path(os.path.expanduser(words[index + 1])))
                directory = target if target.is_absolute() else directory / target
            index += 2
        else:
            index += 1
    return (words[index] if index < len(words) else None), directory


def gated_directory(command: str, cwd: Path, pull_requests=OpenPullRequest) -> Path | None:
    """The directory of the first command of the line that publishes code to reviewers, or None."""
    for words, directory in ShellCommand(command).launched(cwd, {"git", "gh"}):
        if Path(words[0]).name == "gh":
            if words[1:3] == ["pr", "ready"] and "--undo" not in words:
                return directory
            if words[1:3] == ["pr", "create"] and not set(words[3:]) & {"--draft", "-d"}:
                return directory
            continue
        subcommand, directory = git_subcommand(words, directory)
        if subcommand != "push":
            continue
        branches = pushed_branches(words[words.index("push") + 1:])
        if branches and any(pull_requests.exists(directory, branch) for branch in branches):
            return directory
    return None


def deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def command_of(tool_input: dict) -> str:
    command = tool_input.get("command") or tool_input.get("cmd") or ""
    return shlex.join(command) if isinstance(command, list) else str(command)


def within(seconds: float, work):
    """(True, work()) when work finishes in `seconds`, else (False, None). Its exceptions are raised here."""
    outcome: dict = {}

    def run_work() -> None:
        try:
            outcome["value"] = work()
        except BaseException as error:  # noqa: BLE001 - handed to the caller
            outcome["error"] = error

    worker = threading.Thread(target=run_work, daemon=True)
    worker.start()
    worker.join(max(seconds, 0))
    if worker.is_alive():
        return False, None
    if "error" in outcome:
        raise outcome["error"]
    return True, outcome.get("value")


def decide(payload: dict, pull_requests=OpenPullRequest, started: float | None = None) -> dict | None:
    """Recognising the command is not bounded here: a slow `gh` before it is known to publish lets the hook time out,
    which lets the command through. The evidence of a recognised publication is checked by DEADLINE from `started`."""
    started = time.monotonic() if started is None else started
    if payload.get("tool_name") not in ("Bash", "exec_command"):
        return None
    tool_input = payload.get("tool_input") or {}
    cwd = Path(str(tool_input.get("workdir") or payload.get("cwd") or os.getcwd()))
    directory = gated_directory(command_of(tool_input), cwd, pull_requests)
    if directory is None:
        return None
    try:
        finished, verdict = within(DEADLINE - (time.monotonic() - started), lambda: Evidence(Repository(directory)).verdict())
    except Exception as error:  # noqa: BLE001 - a publication whose evidence was not checked does not go out
        return deny(f"Публикация PR заблокирована: доказательства не проверены ({type(error).__name__}: {error})")
    if not finished:
        return deny(f"Публикация PR заблокирована: доказательства не проверены за {DEADLINE} с. Повтори команду.")
    if verdict.passed:
        return None
    reason = "Публикация PR заблокирована, не хватает доказательств:\n- " + "\n- ".join(verdict.problems)
    if verdict.warnings:
        reason += "\nПредупреждения:\n- " + "\n- ".join(verdict.warnings)
    return deny(reason)


def decide_in_time(payload: dict, deadline: float = DEADLINE, judge=None) -> dict | None:
    """judge(payload) (this gate's decide() by default) that blocks the command when it does not finish in time:
    for a gate whose recognition is only parsing. Its exceptions are raised here."""
    finished, decision = within(deadline, lambda: (judge or decide)(payload))
    if not finished:
        return deny(f"Команда остановлена: гейт публикации не проверил ее за {deadline:.0f} с. Повтори команду.")
    return decision


def main() -> None:
    try:
        decision = decide(json.loads(sys.stdin.read(1_000_000) or "{}"))
    except Exception as error:  # noqa: BLE001 - a crash before a publication is recognised lets the command through
        print(f"review_gate failed open: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if decision:
        print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
