"""PreToolUse hook for Claude Code and Codex: a PR is published only with recorded evidence for HEAD.

Gated: `gh pr create` (not --draft), `gh pr ready`, and `git push` from a branch with an open non-draft PR.
Evidence comes from review_evidence.py, which runs the tests and an independent review itself: a passing test
run on HEAD and a review of the diff without undisputed P0-P1 (Claude reviews when Claude Code is installed,
otherwise Codex). The agent cannot write either. A push to main, master or the remote's default branch is
denied: code reaches it only through a PR (an empty remote may take its first branch). Other pushes without a
PR are not gated. Merging a PR (`gh pr merge`, or the merge through `gh api`) asks the person in Claude Code and is
denied in Codex, which has no question to ask.

Evidence that cannot be checked blocks the command. Fail-open only when the gate itself crashes: it must not
stop work because of its own bug; a warning is returned then.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from review_common import ShellCommand, run, windows_drive_path  # noqa: E402
from review_evidence import Evidence, EvidenceError, Repository  # noqa: E402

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


class ProtectedBranches:
    """Branches that take code only through a pull request: main, master and the remote's default branch."""

    NAMES = {"main", "master"}

    @staticmethod
    def _git(directory: Path, arguments: list[str]) -> str | None:
        try:
            result = run(["git", *arguments], directory, 20)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    def current(self, directory: Path) -> str | None:
        branch = self._git(directory, ["rev-parse", "--abbrev-ref", "HEAD"])
        return branch if branch and branch != "HEAD" else None

    def names(self, directory: Path, remote: str) -> set[str]:
        default = self._git(directory, ["symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD"])
        return self.NAMES | ({default.split("/", 1)[-1]} if default else set())

    def remote_has_branches(self, directory: Path, remote: str) -> bool:
        """An empty configured remote takes its first branch by a direct push. A URL or an unknown name counts as
        not empty without asking it: `git ls-remote` on an `ext::` URL would run a program before the decision."""
        configured = self._git(directory, ["remote"])
        if not configured or remote not in configured.split():
            return True
        heads = self._git(directory, ["ls-remote", "--heads", remote])
        return heads is None or bool(heads)


ALL_BRANCHES = "*"


def pushed_remote(arguments: list[str]) -> str:
    index = 0
    while index < len(arguments):
        word = arguments[index]
        if word in PUSH_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if not word.startswith("-"):
            return word
        index += 1
    return "origin"


def push_targets(arguments: list[str]) -> list[str | None]:
    """Branch names (or patterns) a `git push` writes to; None is the checked-out branch."""
    words = set(arguments)
    if words & {"--dry-run", "-n", "--delete", "-d"}:
        return []
    if words & {"--all", "--mirror", "--branches"}:
        return [ALL_BRANCHES]
    positional, index = [], 0
    while index < len(arguments):
        word = arguments[index]
        if word in PUSH_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if not word.startswith("-"):
            positional.append(word)
        index += 1
    refspecs = positional[1:]
    if not refspecs:
        return [] if "--tags" in words else [None]
    targets: list[str | None] = []
    for refspec in refspecs:
        spec = refspec.lstrip("+")
        if spec == ":":
            targets.append(ALL_BRANCHES)  # "matching": every branch that exists on both sides
            continue
        target = spec.split(":", 1)[-1]
        if not target or target.startswith("refs/tags/"):
            continue
        target = target.removeprefix("refs/heads/").removeprefix("heads/")
        targets.append(None if target in ("HEAD", "@") else target)
    return targets


def protected_push(command: str, cwd: Path, protected=None) -> str | None:
    """What protected branch the first matching `git push` of the line writes to, or None.
    A push of the checked-out branch counts as protected when that branch cannot be found."""
    protected = protected or ProtectedBranches()
    for words, directory in ShellCommand(command).launched(cwd, {"git"}):
        subcommand, directory = git_subcommand(words, directory)
        if subcommand != "push":
            continue
        arguments = words[words.index("push") + 1:]
        targets = push_targets(arguments)
        if not targets:
            continue
        remote = pushed_remote(arguments)
        names = protected.names(directory, remote)
        hit = None
        for target in targets:
            if target is None:
                target = protected.current(directory)
                if target is None:
                    hit = "текущую ветку (не удалось определить, какая это ветка)"
                    break
            matched = sorted(name for name in names if fnmatch.fnmatchcase(name, target))
            if matched:
                hit = matched[0]
                break
        if hit and protected.remote_has_branches(directory, remote):
            return hit
    return None


def merges_pull_request(command: str, cwd: Path) -> bool:
    """`gh pr merge` in any spelling the shell runs, and the REST or GraphQL merge through `gh api`."""
    for words, _directory in ShellCommand(command).launched(cwd, {"gh"}):
        if words[1:2] == ["pr"]:
            rest, index = words[2:], 0
            while index < len(rest) and rest[index].startswith("-"):
                index += 2 if rest[index] in ("-R", "--repo") else 1
            if rest[index:index + 1] == ["merge"]:
                return True
        if words[1:2] == ["api"] and any(re.search(r"pulls/\d+/merge\b|mergePullRequest", word) for word in words[2:]):
            return True
    return False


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


def decide(payload: dict, pull_requests=OpenPullRequest, protected=None) -> dict | None:
    if payload.get("tool_name") not in ("Bash", "exec_command"):
        return None
    tool_input = payload.get("tool_input") or {}
    cwd = Path(str(tool_input.get("workdir") or payload.get("cwd") or os.getcwd()))
    branch = protected_push(command_of(tool_input), cwd, protected)
    if branch:
        return deny(f"Push в {branch} заблокирован: код попадает в основную ветку только через PR. "
                    "Закоммить в рабочую ветку, запушь ее и открой PR (`gh pr create`).")
    if merges_pull_request(command_of(tool_input), cwd):
        reason = "Мерж PR — только по просьбе человека."
        if payload.get("tool_name") == "Bash":
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": reason}}
        return deny(reason + " Попроси его смержить PR самому.")
    directory = gated_directory(command_of(tool_input), cwd, pull_requests)
    if directory is None:
        return None
    try:
        verdict = Evidence(Repository(directory)).verdict()
    except (EvidenceError, subprocess.SubprocessError, OSError, ValueError) as error:
        return deny(f"Публикация PR заблокирована: доказательства не проверены ({type(error).__name__}: {error})")
    if verdict.passed:
        return None
    reason = "Публикация PR заблокирована, не хватает доказательств:\n- " + "\n- ".join(verdict.problems)
    if verdict.warnings:
        reason += "\nПредупреждения:\n- " + "\n- ".join(verdict.warnings)
    return deny(reason)


def main() -> None:
    try:
        decision = decide(json.loads(sys.stdin.read(1_000_000) or "{}"))
    except Exception as error:  # noqa: BLE001 - fail-open by design
        print(f"review_gate failed open: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if decision:
        print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
