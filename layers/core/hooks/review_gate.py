"""PreToolUse hook for Claude Code and Codex: code reaches the main branch only through a PR the evidence tool publishes.

Refused, the same in both harnesses:
- a `git push` to main, master or the remote's default branch (an empty remote may take its first branch; repositories
  in `direct_push_repos` or with the GitHub topic `agent-direct-push` are exempt);
- `gh pr create` and `gh pr ready`: review_evidence.py publish runs the tests and the review and creates the PR;
- the commands GitLab or a layer's git hosting names as opening requests (HostingAdapter.publishing): publish does that too;
- the other ways to a request that is open, ready or merged: `gh api`, `glab api`, the push options `merge_request.*`, and
  a line of a GitLab comment or description that GitLab carries out (`/ready`, `/merge`);
- `gh pr merge` and a merge through `gh api`: review_evidence.py merge checks the PR head's evidence first;
- writing code or refs through `gh api`.
Asked of the person with Claude Code's own prompt, refused in Codex, whose hooks cannot ask: rewriting history or dropping
work, adding repository topics, and a merge request's new title without `Draft:`. What is refused on the same line stays refused.
Everything else passes. The line alone decides, except a push to a default branch, which may ask git and GitHub
whether the repository is exempt or the remote is empty. A crash lets the command through with a warning: the gate
must not stop ordinary work because of its own bug.
"""

from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_config import HookConfig  # noqa: E402
from hook_text import tr  # noqa: E402
from review_common import GIT_OPTIONS_WITH_VALUE, GITHUB, SCRIPT_BLOCK, SHELL_TOOLS, GitAdapter, GitLabAdapter, HostingAdapter, ShellCommand, VcsRegistry, hidden_commands, on_github, posix_spelling, program_name, reads_powershell, run, ssh_hostname, windows_drive_path  # noqa: E402

DEADLINE = 50  # seconds, inside the hook timeout of layer.json (tests/test_hook_budgets.py); decide_in_time's default


PUSH_OPTIONS_WITH_VALUE = {"-o", "--push-option", "--repo", "--receive-pack", "--exec", "--recurse-submodules"}
# What may accompany a push to the main branch; --no-verify, --force, --all and the like may not.
PUSH_OPTIONS = {"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--progress", "--porcelain"}
# The others an agent may use. The value of an option that is not known here would be taken for the remote or a branch;
# --repo names another remote, and --receive-pack a program to run there.
OTHER_OPTIONS = (PUSH_OPTIONS_WITH_VALUE - {"--repo", "--receive-pack", "--exec"}) | {
    "--all", "--branches", "--mirror", "--tags", "--follow-tags", "--no-follow-tags", "--delete", "-d", "--prune", "--dry-run", "-n",
    "--force", "-f", "--force-with-lease", "--force-if-includes", "--atomic", "--no-atomic", "--thin", "--no-thin", "--signed", "--no-signed",
    "--verify", "--no-verify", "--no-recurse-submodules", "--no-progress", "-4", "--ipv4", "-6", "--ipv6"}
FETCH_OPTIONS_WITH_VALUE = {"--depth", "--deepen", "--shallow-since", "--shallow-exclude", "--upload-pack", "-o", "--server-option",
                            "--negotiation-tip", "--refmap", "--filter", "--cleanup", "-j", "--jobs", "-s", "--strategy", "-X", "--strategy-option"}


def history_rewrite(command: str, cwd: Path, protected=None) -> str | None:
    """The PUB-2 command a line runs (rewriting history or dropping work): git commit --amend, reset --hard,
    push --force, every form of checkout, switch, restore, clean and stash the gate cannot show to be harmless, the
    forced forms of commands that overwrite files (forced_loss), and a branch deleted or moved off commits that are
    nowhere else (forced_move lists the commands). Only the person allows them. `merge --abort` and
    its kin pass: they keep the changes made before the merge, and without them an agent stays in the middle of it."""
    protected = protected or ProtectedBranches()
    switched = False  # an earlier command of the line may have moved HEAD: the current branch is no longer known
    commands = []
    for words, directory in ShellCommand(command).launched(cwd, {"git"}):
        subcommand, rest, directory = git_arguments(words, directory)
        if subcommand is None:
            continue
        if subcommand == "commit" and has_option(rest, "--amend"):
            return "commit --amend"
        if subcommand == "reset":
            for mode in ("--hard", "--merge"):  # --merge drops what is staged
                if has_option(rest, mode):
                    return f"reset {mode}"
        if subcommand == "push":
            if forced(rest) or any(word.startswith("+") for word in rest):
                return "push --force"
        dropped = dropped_work(subcommand, rest, directory, protected, switched) or forced_loss(subcommand, rest, directory, protected)
        if dropped:
            return dropped
        commands.append((words, subcommand, rest, directory))
        switched = switched or subcommand in ("checkout", "switch")
    return lost_branch(commands, protected)


def forced(arguments: list[str]) -> bool:
    """Whether the options of a push force every ref of it."""
    return (has_option(push_switches(arguments), "--force", "f", valued="o")
            or any(word.startswith("--force-w") for word in arguments))


def has_option(words: list[str], name: str, letter: str = "", valued: str = "") -> bool:
    """Whether the options hold `name`, as git reads it: whole, shortened (`--har`), or as `letter` in a bundle of short
    ones (`-fu`), where a letter of `valued` takes the rest of the word as its value."""
    for word in words:
        if word == "--":
            break
        if word.startswith("--"):
            if len(word) > 2 and name.startswith(word.split("=", 1)[0]):
                return True
        elif word.startswith("-"):
            for char in word[1:]:
                if char == letter:
                    return True
                if char in valued:
                    break
    return False


def forced_loss(subcommand: str, rest: list[str], directory: Path, protected) -> str | None:
    """The command that overwrites or deletes changed files because it is told to: without the force git refuses the same
    one or leaves the files alone. Tried on real repositories (#402)."""
    forced = has_option(rest, "--force", "f")
    if subcommand in ("rm", "mv") and forced and not has_option(rest, "--dry-run", "n"):
        return f"{subcommand} -f"  # `rm -f --cached` drops what is only staged
    if subcommand == "checkout-index" and forced:
        return "checkout-index -f"
    if subcommand == "read-tree" and has_option(rest, "--reset") and has_option(rest, "", "u") and not has_option(rest, "--dry-run", "n"):
        return "read-tree -u --reset"
    action = next((word for word in rest if not word.startswith("-")), "")
    if subcommand == "submodule" and action in ("update", "deinit") and forced:
        return f"submodule {action} --force"
    if subcommand == "worktree" and action == "remove" and forced:
        names = [word for word in rest if not word.startswith("-")][1:]
        if not names or any(opaque(name) or protected.unsaved_changes(directory, name) for name in names):  # none: from a pipe
            return "worktree remove --force"
    return None


HEADS, REMOTE_REFS, TAGS = "refs/heads/", "refs/remotes/", "refs/tags/"
WRITES_COMMITS = {"commit", "merge", "rebase", "reset", "cherry-pick", "revert", "am", "pull"}


def may_be(ref: str, kind: str) -> bool:
    """Whether a ref is of a kind (HEADS, REMOTE_REFS, TAGS), or may be: a pattern, a name the shell or xargs completes,
    or none on the line (it comes from a pipe) shows only its beginning."""
    shown, *hidden = re.split(r"[$`*?\[{]", ref, maxsplit=1)
    return ref.startswith(kind) or (bool(hidden) or not ref) and (kind.startswith(shown) or shown.startswith(kind))


def deleted_by_push(rest: list[str], directory: Path, protected) -> tuple[str, list[str]]:
    """(remote, names) of `git push <remote> --delete x`, `-d x` or `:x`; the remote is "." for this repository, a name
    that comes from a pipe is "*"."""
    remote, *refspecs = push_positional(rest) or [""]
    if has_option(push_switches(rest), "--delete", "d", valued="o"):
        names = refspecs or ["*"]
    else:
        names = [spec[1:] for spec in refspecs if spec.startswith(":") and spec != ":"]
    return "." if names and protected.is_here(directory, remote) else remote, names


def removed_refs(subcommand: str, rest: list[str], git_options: list[str], directory: Path, protected) -> set[str]:
    """The refs other than local branches that a command removes or moves here; REMOTE_REFS for any of the remote-tracking
    ones, TAGS for any tag."""
    operands = [word for word in rest if not word.startswith("-")]
    if subcommand == "push":
        remote, names = deleted_by_push(rest, directory, protected)
        if remote == ".":  # git takes a short name for a branch, a tag or a remote-tracking one
            named = next(iter(push_positional(rest)), "")
            tracked = [f"{REMOTE_REFS}{named}/"] if named and not opaque(named) else []  # a configured remote's copy goes too
            return {f"{prefix}{name.removeprefix(HEADS) if prefix in tracked else name}" for name in names
                    for prefix in ("", "refs/", TAGS, REMOTE_REFS, *tracked)}
        return {f"{REMOTE_REFS}{remote}/{name.removeprefix(HEADS)}" for name in names}
    if subcommand == "update-ref":
        return set(update_ref_operands(rest)[:1])
    if subcommand == "remote" and operands[:1] in (["remove"], ["rm"], ["prune"]):
        return {REMOTE_REFS}
    if subcommand in ("fetch", "pull") or subcommand == "remote" and operands[:1] == ["update"]:
        return fetched_over(subcommand, rest, git_options, directory, protected)
    if subcommand == "tag" and has_option(rest, "--delete", "d"):
        return {f"refs/tags/{name}" for name in operands}
    if subcommand == "branch" and has_option(rest, "--remotes", "r") and (has_option(rest, "--delete", "d") or has_option(rest, "", "D")):
        return {f"{REMOTE_REFS}{name}" for name in operands}
    return set()


def update_ref_operands(rest: list[str]) -> list[str]:
    """The ref and the commits of `git update-ref`, without the text of -m (`-dm why` too)."""
    kept, value = [], False
    for word in rest:
        if value or word.startswith("-"):
            value = not value and not word.startswith("--") and word.find("m") == len(word) - 1
        else:
            kept.append(word)
    return kept


def local_branch_of(ref: str) -> str:
    """The local branch the target of a refspec means in this repository, a pattern when it may be one (`refs/*`); ""
    for a ref of another kind."""
    for prefix in (HEADS, "heads/"):
        if ref.startswith(prefix):
            return ref.removeprefix(prefix)
    return "" if ref.startswith(("refs/", "tags/", "remotes/")) and not may_be(ref, HEADS) else ref


def forced_refspecs(rest: list[str]) -> tuple[str, list[tuple[str, str]]]:
    """(remote, [(source, target)]) of the refspecs a fetch or a pull is told to force: `+main:topic`, `-f main:topic`, and
    a pattern with --prune, which deletes what the source does not have."""
    remote, *refspecs = [word for word in without_option_values(rest, FETCH_OPTIONS_WITH_VALUE) if not word.startswith("-")] or [""]
    forced, prunes = has_option(rest, "--force", "f", valued="jo"), has_option(rest, "--prune", "p", valued="jo")
    pairs = [spec.lstrip("+").split(":", 1) for spec in refspecs if ":" in spec and (forced or spec.startswith("+") or prunes and "*" in spec)]
    return remote, [(source or "HEAD", target) for source, target in pairs]


def fetched_over(subcommand: str, rest: list[str], git_options: list[str], directory: Path, protected) -> set[str]:
    """The refs other than local branches a fetch may take off their commits: those it is told to overwrite, and those it
    prunes, by its options or by the settings. With refspecs on the line git prunes only what a pattern of theirs names."""
    refspecs = [word for word in without_option_values(rest, FETCH_OPTIONS_WITH_VALUE) if not word.startswith("-")][1:]
    targets = {f"refs/{target.removeprefix('refs/')}" for _source, target in forced_refspecs(rest)[1] if not local_branch_of(target)}
    if has_option(rest, "--no-prune") or subcommand != "remote" and refspecs and not has_option(rest, "--multiple") \
            and not any("*" in spec for spec in refspecs):
        return targets
    settings = protected.prune_settings(directory, git_options)
    if not has_option(rest, "--prune", "p") and "prune" not in settings:
        return targets
    tags = (has_option([word for word in rest if word != "--prune"], "--prune-tags", "P") or "prunetags" in settings
            or any(f":{TAGS}" in spec for spec in refspecs))
    return targets | {REMOTE_REFS} | ({TAGS} if tags else set())


def rehearsal(subcommand: str, rest: list[str]) -> bool:
    return subcommand in ("fetch", "pull", "push", "remote") and has_option(
        push_switches(rest) if subcommand == "push" else rest, "--dry-run", "n" if subcommand in ("push", "remote") else "", valued="o")


def forced_move(subcommand: str, rest: list[str], directory: Path, protected) -> tuple[str, list[str], str] | None:
    """(command, branches, commit) of a command told to delete a branch (no commit) or to put it on another commit; the
    branch HEAD is the one checked out. A command that hides its branches names none."""
    operands = [word for word in rest if not word.startswith("-")]
    if subcommand == "reset" and has_option(rest, "--keep") and operands[:1] not in ([], ["HEAD"], ["@"]):
        return "reset --keep", ["HEAD"], operands[0]
    if subcommand == "update-ref":
        if has_option(rest, "--stdin"):
            return "update-ref --stdin", [], ""
        ref, *commits = update_ref_operands(rest) or [""]
        if ref == "HEAD" or may_be(ref, HEADS):
            deleted = has_option(rest, "", "d", valued="m")
            return "update-ref", [ref.removeprefix(HEADS)], "" if deleted or not commits else commits[0]
    if subcommand in ("fetch", "pull"):
        if has_option(rest, "--stdin"):
            return f"{subcommand} --stdin", [], ""
        remote, pairs = forced_refspecs(rest)
        moves = [(source, name) for source, target in pairs if (name := local_branch_of(target))]
        known = len(moves) == 1 and remote == "."  # what a ref of another repository points at is not known here
        return (f"{subcommand} --force", [name for _source, name in moves], moves[0][0] if known else "") if moves else None
    if subcommand == "push":
        remote, names = deleted_by_push(rest, directory, protected)
        names = [local for local in map(local_branch_of, names) if local]
        return ("push . --delete", names, "") if remote == "." and names else None
    if subcommand == "branch" and not has_option(rest, "--remotes", "r"):
        forced = has_option(rest, "--force", "f")
        if has_option(rest, "", "D") or forced and has_option(rest, "--delete", "d"):
            return "branch -D", operands, ""
        if has_option(rest, "", "M") or has_option(rest, "", "C") or forced and (
                has_option(rest, "--move", "m") or has_option(rest, "--copy", "c")):
            return "branch -M", operands[-1:], operands[0] if len(operands) > 1 else "HEAD"
        if forced:
            return "branch -f", operands[:1], operands[1] if len(operands) > 1 else "HEAD"
    letter, before = {"checkout": ("B", 0), "switch": ("C", 0), "worktree": ("B", 2)}.get(subcommand, ("", 0))
    for index, word in enumerate(rest if letter else []):
        if word in (f"-{letter}", "--force-create"):
            names, others = rest[index + 1:index + 2], rest[:index] + rest[index + 2:]
        elif word.startswith((f"-{letter}", "--force-create=")):
            names, others = [word[2:] if word[1] == letter else word.split("=", 1)[1]], rest[:index] + rest[index + 1:]
        else:
            continue
        start = [other for other in others if other == "-" or not other.startswith("-")][before:]  # `worktree add <path>` first
        return f"{subcommand} -{letter}", names, {"-": "@{-1}"}.get(start[0], start[0]) if start else "HEAD"
    if subcommand == "worktree" and has_option(rest, "", "B"):  # in a bundle: `worktree add -fB topic`
        return "worktree -B", [], "HEAD"
    return None


def lost_branch(commands: list[tuple[list[str], str, list[str], Path]], protected) -> str | None:
    """The command of a line that deletes a branch, or moves it, off commits that no other branch, remote-tracking ref or
    tag keeps. The line is read to its end first: the other copy may go before the branch or after it. What the line does
    not show plainly (names from a pipe or a variable, commits the same line adds) counts as lost."""
    commands = [command for command in commands if not rehearsal(command[1], command[2])]
    moves = [forced_move(subcommand, rest, directory, protected) for _words, subcommand, rest, directory in commands]
    if not any(moves):
        return None
    state, gone, written, moved = LineState(protected), set(), set(), []
    for (words, subcommand, rest, directory), move in zip(commands, moves):
        current = state.current(directory)
        if move and any((folder / ".git").exists() for folder in (directory, *directory.parents)):  # else the line makes the repository
            operation, names, start = move
            if names == ["HEAD"]:
                names = [current or "?"]
                if current is None and state.untouched(directory) and protected.detached(directory):
                    names, move = [], None  # no branch is checked out: none moves
            for name in [name or "?" for name in names] or (["?"] if move else []):
                if start == name or start == "HEAD" and current == name:
                    continue  # it stays where it is
                if (opaque(name) or not plain_branch(name) or name.startswith("-") or "{" in name or name in written
                        or None in written and protected.local_branch(directory, name)
                        or any(word.startswith("--git-dir") for word in words[:words.index(subcommand)])):
                    return unconfirmed(operation, name)
                untouched = not (gone or written or state.branches)
                if not (start and untouched and protected.holds(directory, start, name)):
                    moved.append((operation, directory, name))
            gone |= {f"refs/heads/{name}" for name in names}
        gone |= removed_refs(subcommand, rest, words[:words.index(subcommand)], directory, state.protected)
        if subcommand in WRITES_COMMITS:
            written.add(current)
        elif subcommand == "branch" and (has_option(rest, "--move", "m") or has_option(rest, "", "M")):
            written.update([word for word in rest if not word.startswith("-")][-1:])  # another branch's commits
        state.follow(words, directory)
    gone |= {kind for kind in (REMOTE_REFS, TAGS) for ref in gone if opaque(ref) or "{" in ref if may_be(ref, kind)}
    return next((unconfirmed(operation, name) for operation, directory, name in moved if protected.only_copy(directory, name, gone)), None)


def unconfirmed(operation: str, name: str) -> str:
    return tr("{operation} (не видно, что коммиты ветки {name} есть где-то еще)", operation=operation, name=name)


SWITCH_FLAGS = {"-q", "--quiet", "-t", "--track", "--no-track", "--detach", "--guess", "--no-guess"}
CREATE_OPTIONS = {"-b", "-B", "-c", "-C", "--create", "--force-create", "--orphan"}
RESTORE_FLAGS = {"--staged", "-S", "-q", "--quiet"}


def opaque(word: str) -> bool:
    """A word the shell or git expands later (a substitution or a pathspec pattern): what it names is unknown."""
    return unresolved(word) or any(mark in word for mark in "*?[")


def dropped_work(subcommand: str, rest: list[str], directory: Path, protected, switched: bool = False) -> str | None:
    """The git command that may throw away uncommitted changes, named; None only for the forms the line shows to be
    harmless: a branch switch, a file from another local branch, the index only, a dry run, a stash kept. Anything
    else is refused: an exact parse of git's options keeps missing forms (bundled flags, values, abbreviations)."""
    if subcommand == "stash":
        return f"stash {rest[0]}" if rest[:1] in (["drop"], ["clear"]) else None
    if subcommand not in ("checkout", "switch", "restore", "clean"):
        return None
    if any(opaque(word) for word in rest):
        return subcommand
    separated = "--" in rest
    options = rest[:rest.index("--")] if separated else rest
    after = rest[rest.index("--") + 1:] if separated else []
    flags = [word for word in options if word.startswith("-")]
    if subcommand == "restore":
        return None if flags and set(flags) <= RESTORE_FLAGS and {"--staged", "-S"} & set(flags) else "restore"
    if subcommand == "clean":
        return None if {"-n", "--dry-run"} & set(flags) and "--no-dry-run" not in flags else "clean"
    names, creating, index = [], False, 0
    while index < len(options):
        word = options[index]
        if word in CREATE_OPTIONS:
            creating, index = True, index + 2
        elif (word.split("=", 1)[0] in CREATE_OPTIONS and "=" in word) \
                or (word[:2] in CREATE_OPTIONS and len(word) > 2 and not word.startswith("--")):
            creating, index = True, index + 1  # --create=x, -bx
        elif word in SWITCH_FLAGS or word.startswith("--track="):
            index += 1
        elif word.startswith("-") and word != "-":  # `-` is the previous branch
            return subcommand  # -f, --discard-changes, --conflict, --pathspec-from-file, a bundle like -qf, ...
        else:
            names, index = names + [word], index + 1
    if subcommand == "switch" or creating:
        return None if not separated and len(names) <= 1 else subcommand
    if separated or len(names) > 1:
        # `checkout <branch> -- <paths>` or `checkout <branch> <paths>`: a file from another local branch (#52)
        shaped = (len(names) == 1 and bool(after)) if separated else len(names) >= 2
        revision = names[0] if names else ""
        current = protected.current(directory)
        other_branch = (shaped and not switched and plain_branch(revision) and current is not None
                        and revision != current and protected.local_branch(directory, revision))
        return None if other_branch else "checkout <paths>"
    if not names or names[0] == "-" or protected.local_branch(directory, names[0]):
        return None
    if names[0] == "." or os.path.lexists(directory / names[0]):
        return "checkout <path>"
    return None  # a tag, a commit or a remote branch: a switch carries the changes over or stops


def plain_branch(name: str) -> bool:
    """A short branch name, not HEAD, a full ref or a revision expression that may resolve to the current branch."""
    return name != "HEAD" and not name.startswith("refs/") and not any(mark in name for mark in "@~^:")


EVIDENCE_MARKS = ("review-gate/", "review-gate\\", "approvals.json", "no-spec.json")
EVIDENCE_READERS = {"cat", "head", "tail", "less", "ls", "jq", "wc", "stat", "grep", "rg", "file", "diff",
                    "get-content", "gc", "type", "get-childitem", "gci", "dir", "test-path", "select-string", "convertfrom-json",
                    "select-object", "measure-object", "format-list", "format-table", "out-string"}


def touches_evidence(command: str, cwd: Path) -> bool:
    """A line that names the receipts or a run's approval records and may write them: anything but a plain reader, or
    a redirection. Only review_evidence.py and the hooks write them; a slip of the shell must not forge one."""
    if not any(mark in command for mark in EVIDENCE_MARKS):
        return False
    programs = [program_name(words[0]).lower() for words, _directory in ShellCommand(command).programs(cwd)]
    return ">" in command or any(program not in EVIDENCE_READERS for program in programs)


def published_branch_push(command: str, cwd: Path) -> str | None:
    """A branch with a PR that publish opened (its git config mark), which a plain `git push` of the line sends: its
    next commits go through publish, with tests and a review. A forced push is history_rewrite's: the person is asked.
    Read from the local git config, no network."""
    for words, directory in ShellCommand(command).launched(cwd, {"git"}):
        subcommand, arguments, push_directory = git_arguments(words, directory)
        if subcommand != "push":
            continue
        if any(word in ("--dry-run", "-n", "--delete", "-d") for word in arguments):
            continue
        # A lease with a value forces the branch it names only: the others go out as usual.
        leases = [word for word in arguments if word.startswith("--force-w") and "=" in word]
        if forced([word for word in arguments if word not in leases]):
            continue
        leased = {word.partition("=")[2].split(":", 1)[0].removeprefix("refs/heads/") for word in leases}
        named = [word for word in arguments if not word.startswith("-")][1:]
        refspecs = [spec for spec in named if not spec.startswith("+")]
        if named and not refspecs:
            continue
        # Both sides of src:dst: a fix prepared on another local branch still lands on the PR's branch.
        sides = [side for spec in refspecs for side in spec.split(":", 1)] or ["HEAD"]
        for source in sides:
            try:
                if source in ("HEAD", "@", ""):
                    answer = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], push_directory, 10)
                    source = answer.stdout.strip() if answer.returncode == 0 else ""
                name = source.removeprefix("refs/heads/")
                if name and name not in leased and run(["git", "config", "--get", f"branch.{name}.ml-setup-published"], push_directory,
                                10).stdout.strip() == "true":
                    return name
            except (OSError, subprocess.SubprocessError):
                continue  # git cannot tell: no mark
    return None


def git_subcommand(words: list[str], directory: Path) -> tuple[str | None, Path]:
    """`git -C dir -c k=v push ...` -> ("push", dir)."""
    subcommand, _rest, directory = git_arguments(words, directory)
    return subcommand, directory


def git_arguments(words: list[str], directory: Path) -> tuple[str | None, list[str], Path]:
    """`git -C dir -c k=v push origin x` -> ("push", ["origin", "x"], dir): the arguments from the same parse that
    reads -C, so a directory named like the subcommand is not taken for it."""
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
    if index >= len(words):
        return None, [], directory
    return words[index], words[index + 1:], directory


DIRECT_PUSH_TOPIC = "agent-direct-push"


class RepositoryTopics:
    """GitHub topics of a repository. The topic DIRECT_PUSH_TOPIC is the owner's mark, readable on any machine, that
    agents may push to the repository's default branch. An agent can write the cache file, so the cache only spares
    GitHub a question whose answer grants nothing: an answer without DIRECT_PUSH_TOPIC is reused for an hour, a
    failed lookup for five minutes, and the mark itself is asked from GitHub every time. Without an answer from
    GitHub the repository has no topics and the push stays refused."""

    TTL_SECONDS = 3600
    FAILURE_TTL_SECONDS = 300
    CACHE = Path.home() / ".cache" / "ml-setup" / "repo-topics.json"

    def __init__(self, cache: Path | None = None, clock=time.time):
        self.cache, self.clock = cache or self.CACHE, clock

    def of(self, slug: str) -> set[str]:
        key = slug.lower()
        cached = self._load()
        entry = self._fresh(cached.get(key))
        if entry is not None:
            return set(entry["topics"])
        fetched = self._fetch(slug)
        # Read again before writing: another hook may have saved its answer while this one waited for GitHub.
        latest = self._load()
        latest[key] = {"topics": fetched or [], "at": self.clock(), **({"failed": True} if fetched is None else {})}
        try:
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            partial = self.cache.with_name(f"{self.cache.name}.{os.getpid()}.tmp")
            partial.write_text(json.dumps(latest, indent=1), encoding="utf-8")
            os.replace(partial, self.cache)
        except OSError:
            pass
        return set(fetched or [])

    def _fresh(self, entry) -> dict | None:
        """A cache entry that may answer: well formed, written in the past and inside its time to live, and without
        the mark. Anything else is asked again."""
        if not isinstance(entry, dict):
            return None
        topics, written = entry.get("topics"), entry.get("at")
        if not isinstance(topics, list) or not all(isinstance(topic, str) for topic in topics):
            return None
        if isinstance(written, bool) or not isinstance(written, (int, float)):
            return None
        if not isinstance(entry.get("failed", False), bool):
            return None
        ttl = self.FAILURE_TTL_SECONDS if entry.get("failed") is True else self.TTL_SECONDS
        try:
            age = self.clock() - float(written)
        except OverflowError:
            return None
        if not 0 <= age < ttl or DIRECT_PUSH_TOPIC in topics:
            return None
        return entry

    def _load(self) -> dict:
        try:
            loaded = json.loads(self.cache.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        return loaded if isinstance(loaded, dict) else {}

    @staticmethod
    def _fetch(slug: str) -> list[str] | None:
        try:
            result = run(["gh", "api", "--hostname", "github.com", f"repos/{slug}/topics", "-q", ".names[]"], Path.home(), 10)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout.split() if result.returncode == 0 else None


class SettingUnreadable(Exception):
    """git did not answer about a setting: unlike a setting that is not there, nothing may be assumed."""


class ProtectedBranches:
    """Branches that take code only through a pull request (main, master and the remote's default branch), and the
    repositories exempt from that rule: `direct_push_repos` in the hook config, or the GitHub topic
    DIRECT_PUSH_TOPIC on the repository (older projects that keep pushing to their default branch)."""

    NAMES = {"main", "master"}
    UNSAFE_URL_PREFIXES = ("ext::", "fd::")
    # ls-remote may use only these: the URL is read again when it runs, so a check of it beforehand is not enough.
    SAFE_PROTOCOLS = "file:git:ssh:http:https"

    def __init__(self, config: HookConfig | None = None, topics: RepositoryTopics | None = None):
        self.config = config or HookConfig()
        self.topics = topics or RepositoryTopics()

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

    def root(self, directory: Path) -> str:
        """One key per working copy: the top level, or the normalized path outside a repository."""
        return self._git(directory, ["rev-parse", "--show-toplevel"]) or os.path.normpath(str(directory))

    def local_branch(self, directory: Path, name: str) -> bool:
        return self._git(directory, ["show-ref", "--verify", "--quiet", f"refs/heads/{name}"]) is not None

    def branch_exists(self, directory: Path, name: str) -> bool:
        """A local branch, or a remote-tracking one that `git checkout <name>` turns into a local branch."""
        if self.local_branch(directory, name):
            return True
        return bool(self._git(directory, ["for-each-ref", "--format=%(refname)", f"refs/remotes/*/{name}"]))

    def push_remote(self, directory: Path, branch: str | None) -> str | None:
        """The remote a `git push` without one goes to, by git's own order of settings; None when git does not say."""
        keys = ([f"branch.{branch}.pushRemote"] if branch else []) + ["remote.pushDefault"] + ([f"branch.{branch}.remote"] if branch else [])
        for key in keys:
            value = self._git(directory, ["config", "--get", key])
            if value and value != ".":
                return value
        # Without a setting git takes origin, or the only remote when there is one under another name.
        listed = self._git(directory, ["remote"])
        if listed is None:
            return None
        remotes = listed.split()
        return remotes[0] if len(remotes) == 1 else "origin"

    def push_remotes(self, directory: Path) -> set[str | None]:
        """Every remote a `git push` without one may go to while the checked-out branch is unknown: by the settings of
        each branch, and without any."""
        default = self._git(directory, ["config", "--get", "remote.pushDefault"])
        found = {self.push_remote(directory, None)}
        listed = self._git(directory, ["config", "--get-regexp", r"^branch\..*\.(pushremote|remote)$"]) or ""
        for key, _space, value in (line.partition(" ") for line in listed.splitlines()):
            if value and value != "." and (key.endswith(".pushremote") or not default):
                found.add(value)
        return found

    def only_copy(self, directory: Path, name: str, gone: set[str]) -> bool:
        """Whether a local branch has commits that no other branch, remote-tracking ref or tag keeps (`gone` ones and a
        stash, which `pop` removes, do not count). No such branch: no. git did not answer: yes."""
        listed = self._git(directory, ["for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"])
        if listed is None:
            return True
        tips = dict(line.split(" ", 1) for line in listed.splitlines())
        ref = f"refs/heads/{name}"  # a disk that ignores the case finds `Topic` as `topic`
        tip = tips.get(ref) or next((tip for other, tip in tips.items() if other.casefold() == ref.casefold()), None)
        if tip is None:
            return False
        holders = self._git(directory, ["for-each-ref", "--contains", tip, "--format=%(refname)", "refs/heads", REMOTE_REFS, "refs/tags"])
        removed, kinds = {other.casefold() for other in gone}, tuple(gone & {REMOTE_REFS, TAGS})
        return not any(holder.casefold() not in removed and not holder.startswith(kinds) for holder in (holders or "").split())

    def is_here(self, directory: Path, remote: str) -> bool:
        """Whether a push or a fetch names this repository itself: `.`, `.git`, a path to it or to another working copy, or a
        configured remote with such an address."""
        shell = re.match(r"\$(?:PWD\b|\{PWD\})", remote)
        if shell:  # the shell's folder: this one, or one above it that `git -C` left
            return any(self._leads_here(directory, f"{folder}{remote[shell.end():]}") for folder in (directory, *directory.parents))
        if not remote or opaque(remote):
            return False
        addresses = self._git(directory, ["remote", "get-url", "--push", "--all", remote]) or remote
        return any(self._leads_here(directory, address) for address in addresses.splitlines())

    def _leads_here(self, directory: Path, remote: str) -> bool:
        if os.path.normpath(remote) == ".":
            return True
        path = windows_drive_path(os.path.expanduser(remote.removeprefix("file://")))
        for base in {directory, Path(self.root(directory))}:  # git reads the path from the top level
            if (base / path / ".git").exists() or (base / path / "HEAD").is_file():
                own, other = (self._git(place, ["rev-parse", "--git-common-dir"]) for place in (base, base / path))
                if None in (own, other) or (base / own).resolve() == (base / path / other).resolve():
                    return True
        return False

    def detached(self, directory: Path) -> bool:
        return self._git(directory, ["rev-parse", "--abbrev-ref", "HEAD"]) == "HEAD"

    def prune_settings(self, directory: Path, git_options: list[str]) -> set[str]:
        """"prune" and "prunetags" when the settings, `git -c` ones too, make a plain fetch drop the remote-tracking
        branches or the tags the server no longer has. git did not answer: both."""
        given = [part for index, word in enumerate(git_options) if word == "-c" for part in git_options[index:index + 2]]
        try:
            result = run(["git", *given, "config", "--type=bool", "--get-regexp", r"^(fetch|remote\..*)\.prune(tags)?$"], directory, 20)
        except (OSError, subprocess.SubprocessError):
            return {"prune", "prunetags"}
        if result.returncode not in (0, 1) or any(word.startswith("--config-env") for word in git_options):
            return {"prune", "prunetags"}
        values = dict(line.rsplit(" ", 1) for line in result.stdout.splitlines())  # the last value of a key counts
        return {key.rsplit(".", 1)[1] for key, value in values.items() if value == "true"}

    def holds(self, directory: Path, revision: str, branch: str) -> bool:
        """Whether a commit has the tip of the local branch in its history."""
        return self._git(directory, ["merge-base", "--is-ancestor", f"refs/heads/{branch}", revision]) is not None

    def unsaved_changes(self, directory: Path, name: str) -> bool:
        """Whether a working copy that `git worktree remove` may mean has uncommitted or untracked files: git takes the
        end of its path for a name first, then a path from here."""
        listed = self._git(directory, ["worktree", "list", "--porcelain"])
        if listed is None:
            return True
        target = directory / os.path.expanduser(name)
        copies = [Path(line.removeprefix("worktree ")) for line in listed.splitlines() if line.startswith("worktree ")]
        named = [copy for copy in copies if copy.is_dir() and (
            f"/{copy.as_posix()}".casefold().endswith(f"/{name.strip('/')}".casefold()) or target.is_dir() and target.samefile(copy))]
        return any(self._git(copy, ["-c", "core.fsmonitor=false", "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"]) != "" for copy in named)

    def configured_targets(self, directory: Path, remote: str, branch: str | None) -> list:
        """Where a `git push` without a refspec writes, by git's order: `remote.<remote>.mirror`,
        `remote.<remote>.push`, then `push.default`. None is the branch of the same name; UNKNOWN when `upstream`
        has no upstream branch to name, or when a setting cannot be read (a missing one is not a failure)."""
        try:
            if self._config(directory, f"remote.{remote}.mirror", "--type=bool") == ["true"]:
                return [ALL_BRANCHES]
            refspecs = self._config(directory, f"remote.{remote}.push", "--get-all")
            if refspecs:
                return push_targets([remote, *refspecs])
            mode = (self._config(directory, "push.default") or ["simple"])[0]
            if mode == "matching":
                return [ALL_BRANCHES]
            if mode in ("upstream", "tracking"):
                merge = self._config(directory, f"branch.{branch}.merge") if branch else []
                return [merge[0].removeprefix("refs/heads/")] if merge else [UNKNOWN]
        except SettingUnreadable:
            return [UNKNOWN]
        return [None]

    @staticmethod
    def _config(directory: Path, key: str, *options: str) -> list[str]:
        """The values of a git setting, [] when it is not set; SettingUnreadable when git does not answer."""
        flags = [option for option in options if option != "--get-all"]
        mode = "--get-all" if "--get-all" in options else "--get"
        try:
            result = run(["git", "config", *flags, mode, key], directory, 20)
        except (OSError, subprocess.SubprocessError) as error:
            raise SettingUnreadable(key) from error
        if result.returncode == 1 and not result.stdout.strip():
            return []
        if result.returncode != 0:
            raise SettingUnreadable(key)
        return result.stdout.strip().splitlines()

    def sends_elsewhere(self, directory: Path, remote: str) -> bool:
        """Settings with which `git push origin feature` goes to the branch they name, not to feature."""
        return bool(self._config(directory, f"remote.{remote}.push", "--get-all")
                    or self._config(directory, "push.default")[:1] in (["upstream"], ["tracking"]))

    def names(self, directory: Path, remote: str) -> set[str]:
        default = self._git(directory, ["symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD"])
        return self.NAMES | ({default.split("/", 1)[-1]} if default else set())

    def remote_url(self, directory: Path, remote: str) -> str | None:
        return self._git(directory, ["remote", "get-url", remote])

    def remote_has_branches(self, directory: Path, remote: str) -> bool:
        """An empty configured remote takes its first branch by a direct push. A URL, an unknown name or a remote
        whose URL is unsafe counts as not empty without asking it: `git ls-remote` on an `ext::` URL would run a
        program before the decision."""
        configured = self._git(directory, ["remote"])
        if not configured or remote not in configured.split():
            return True
        # A configured remote's URL (after insteadOf) may be ext:: too.
        url = self.remote_url(directory, remote)
        if url is None or url.startswith(self.UNSAFE_URL_PREFIXES):
            return True
        return self.url_has_branches(directory, remote)

    MISSING_REPOSITORY = re.compile(r"repository not found|does not appear to be a git repository|does not exist", re.IGNORECASE)

    def url_has_branches(self, directory: Path, remote_or_url: str, missing_is_empty: bool = False) -> bool:
        """Whether the remote has branches. A remote whose answer cannot be read counts as having them; with
        `missing_is_empty`, an explicit "repository not found" counts as empty (made later in the same line)."""
        if remote_or_url.startswith(self.UNSAFE_URL_PREFIXES) or unresolved(remote_or_url):
            return True
        try:
            result = run(["git", "ls-remote", "--heads", remote_or_url], directory if directory.is_dir() else Path.home(), 20,
                         env={**os.environ, "GIT_ALLOW_PROTOCOL": self.allowed_protocols()})
        except (OSError, subprocess.SubprocessError):
            return True
        if result.returncode == 0:
            return bool(result.stdout.strip())
        return not (missing_is_empty and self.MISSING_REPOSITORY.search(result.stderr or ""))

    def allowed_protocols(self) -> str:
        """SAFE_PROTOCOLS, narrowed by a GIT_ALLOW_PROTOCOL the caller set."""
        own = self.SAFE_PROTOCOLS.split(":")
        caller = os.environ.get("GIT_ALLOW_PROTOCOL")
        return ":".join(own if caller is None else [name for name in own if name in caller.split(":")])

    def exempt_slug(self, slug: str | None, on_github: bool = True) -> bool:
        """The local list answers for any host; GitHub is asked about its topics only for a repository on it."""
        if not slug:
            return False
        if slug.lower() in self.config.direct_push_repos():
            return True
        return on_github and DIRECT_PUSH_TOPIC in self.topics.of(slug)

    def exempt(self, directory: Path, remote_or_url: str) -> bool:
        """Whether a push to the remote may go to its default branch: every URL it pushes to (pushurl, several of
        them) belongs to an exempt repository."""
        if repository_slug(remote_or_url) and "/" in remote_or_url:
            urls = [remote_or_url]
        else:
            listed = self._git(directory, ["remote", "get-url", "--push", "--all", remote_or_url])
            urls = listed.splitlines() if listed else []
        return bool(urls) and all(self.exempt_slug(repository_slug(url), self.on_github(url)) for url in urls)

    ssh_hostname = staticmethod(ssh_hostname)

    def on_github(self, url: str) -> bool:
        return on_github(url, self.ssh_hostname)


def repository_slug(url: str) -> str | None:
    """`owner/name` of a remote URL: https://host/owner/name.git, git@host-alias:owner/name.git, ssh://host/owner/name."""
    match = re.search(r"[:/]([^/:\s]+/[^/:\s]+?)(?:\.git)?/?$", url.strip())
    return match.group(1) if match else None


UNKNOWN = "?"
CREATED_IN_LINE = "<repository created in this line>"
UNRESOLVED_PUSH = "<unresolved>"
ALL_BRANCHES = "*"
CONFIGURED = object()  # no refspec on the command line: git's settings choose the destination; equals no refspec


def unresolved(word: str) -> bool:
    """A word the shell expands later: the hook cannot know what it becomes."""
    return any(mark in word for mark in ("$", "`")) or word in ("(", ")")


def pushed_remote(arguments: list[str]) -> str | None:
    """The remote named on the command line, or None when git chooses it from its settings."""
    index = 0
    while index < len(arguments):
        word = arguments[index]
        if word in PUSH_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if not word.startswith("-"):
            return word
        index += 1
    return None


def without_option_values(arguments: list[str], valued: set[str] = PUSH_OPTIONS_WITH_VALUE) -> list[str]:
    """`-o --dry-run origin` -> [`-o`, `origin`]: the value of an option is neither a switch nor a ref. git reads a
    shortened option (`--filt x`) and the last letter of a bundle (`-qo x`) the same way."""
    def takes_next(word: str) -> bool:
        if word.startswith("--"):
            return len(word) > 2 and any(option.startswith(word) for option in valued)
        letters = [index for index, char in enumerate(word) if index and f"-{char}" in valued]
        return word.startswith("-") and letters[:1] == [len(word) - 1]

    kept, index = [], 0
    while index < len(arguments):
        kept.append(arguments[index])
        index += 2 if takes_next(arguments[index]) else 1
    return kept


def push_switches(arguments: list[str]) -> list[str]:
    return [word for word in without_option_values(arguments) if word.startswith("-")]


def push_positional(arguments: list[str]) -> list[str]:
    return [word for word in without_option_values(arguments) if not word.startswith("-")]


def braces(word: str) -> bool:
    """`{topic,main}`: Bash makes several words of it."""
    return bool(re.search(r"\{[^}]*(?:,|\.\.)[^}]*\}", word))


def unclear_force(command: str, cwd: Path, protected) -> bool:
    """Whether a forced push of the line may reach the main branch by a way protected_push does not follow: settings that
    send a branch elsewhere, a shortened option, a deletion. The question to the person could not name main."""
    changed = False
    for words, directory in ShellCommand(command).launched(cwd, {"git"}):
        subcommand, arguments, directory = git_arguments(words, directory)
        if subcommand != "push":
            changed = changed or subcommand in ("config", "remote", "branch")
            continue
        positional = push_positional(arguments)
        refs = [ref.lstrip("+") for ref in positional[1:]]
        if not forced(arguments) and refs == positional[1:]:
            continue
        switches = push_switches(arguments)
        if changed or overrides_destination(words[:len(words) - len(arguments) - 1]) or any(braces(word) for word in positional):
            return True
        if any(word.startswith("--") and not word.startswith("--forc") and word.partition("=")[0] not in PUSH_OPTIONS | OTHER_OPTIONS
               for word in switches):
            return True
        remote = positional[0] if positional else protected.push_remote(directory, protected.current(directory)) or ""
        if "--delete" in switches or any(re.fullmatch(r"-[a-z0-9]*d[a-z0-9]*", word) for word in switches):
            if any(unresolved(ref) or matches_branch(ref, main) for ref in refs for main in protected.names(directory, remote)):
                return True
        if any(":" not in ref and not ref.startswith("refs/tags/") for ref in refs) and protected.sends_elsewhere(directory, remote):
            return True
    return False


def push_targets(arguments: list[str]) -> list:
    """Destinations a `git push` writes to, as refspec patterns; None is the checked-out branch."""
    words = set(push_switches(arguments))
    if words & {"--dry-run", "-n", "--delete", "-d"}:
        return []
    if words & {"--all", "--mirror", "--branches"}:
        return [ALL_BRANCHES]
    positional = push_positional(arguments)
    refspecs = positional[1:]
    if not refspecs:
        return [] if "--tags" in words else [CONFIGURED]
    targets: list[str | None] = []
    for refspec in refspecs:
        if unresolved(refspec) or braces(refspec):
            targets.append(UNKNOWN)
            continue
        spec = refspec.lstrip("+")
        if spec == ":":
            targets.append(ALL_BRANCHES)  # "matching": every branch that exists on both sides
            continue
        target = spec.split(":", 1)[-1]
        if not target or target.startswith("refs/tags/"):
            continue
        targets.append(None if target in ("HEAD", "@") else target)
    return targets


def matches_branch(pattern: str, name: str) -> bool:
    return any(fnmatch.fnmatchcase(spelling, pattern) for spelling in (name, f"heads/{name}", f"refs/heads/{name}"))


class LineState:
    """What earlier commands of the same line change before a push runs: the checked-out branch and new remotes,
    kept per working copy so a `cd` into a subdirectory between them does not lose them."""

    def __init__(self, protected):
        self.protected = protected
        self.blocks: list[set[str]] = []  # per open script block: the working copies whose branch it changed
        self.branches: dict[str, str] = {}
        self.remotes: dict[tuple[str, str], str] = {}

    def untouched(self, directory: Path) -> bool:
        return self.protected.root(directory) not in self.branches

    def _switch(self, key: str, branch: str) -> None:
        self.branches[key] = branch
        for block in self.blocks:
            block.add(key)

    def follow(self, words: list[str], directory: Path) -> None:
        if words[0] == SCRIPT_BLOCK["{"]:
            self.blocks.append(set())
            return
        if words[0] == SCRIPT_BLOCK["}"]:
            for key in self.blocks.pop() if self.blocks else ():
                self._switch(key, UNKNOWN)  # the block may not have run
            return
        if program_name(words[0]) == "gh":
            self._follow_gh(words, directory)
            return
        subcommand, directory = git_subcommand(words, directory)
        if subcommand is None:
            return
        rest = words[words.index(subcommand) + 1:]
        key = self.protected.root(directory)
        if subcommand in ("checkout", "switch"):
            branch = self._switched_to(subcommand, rest, directory)
            if branch is not None:
                self._switch(key, UNKNOWN if unresolved(branch) else branch)
        elif subcommand == "branch" and rest[:1] in (["-m"], ["-M"], ["--move"]):
            names = [word for word in rest[1:] if not word.startswith("-")]
            self._switch(key, names[0] if len(names) == 1 and not unresolved(names[0]) else UNKNOWN)
        elif subcommand == "symbolic-ref" and "HEAD" in (operands := update_ref_operands(rest)) and len(operands) > 1:
            branch = operands[1].removeprefix(HEADS)
            moved = operands == ["HEAD", HEADS + branch] and not has_option(rest, "--delete", "d", valued="m")
            self._switch(key, branch if moved and self.protected.local_branch(directory, branch) else UNKNOWN)
        elif subcommand == "remote" and rest[:1] in (["add"], ["set-url"]):
            names = [word for word in rest[1:] if not word.startswith("-")]
            if len(names) >= 2:
                self.remotes[(key, names[0])] = names[1]

    def _follow_gh(self, words: list[str], directory: Path) -> None:
        """`gh repo create ... --source=DIR [--remote=NAME]` makes an empty repository and adds it as a remote."""
        if words[1:3] != ["repo", "create"]:
            return
        source, remote, index = None, "origin", 3
        while index < len(words):
            option, equals, value = words[index].partition("=")
            if option in ("-s", "--source", "-r", "--remote") and not equals and index + 1 < len(words):
                value, index = words[index + 1], index + 1
            if option in ("-s", "--source"):
                source = value
            elif option in ("-r", "--remote"):
                remote = value
            index += 1
        if source is not None:
            target = Path(source) if Path(source).is_absolute() else directory / source
            self.remotes[(self.protected.root(target), remote)] = CREATED_IN_LINE

    RESETS = {"-B", "-C", "--force-create"}  # these take an existing branch over; the other creates fail on one
    CREATES = {"-b", "-c", "--orphan", "--create", *RESETS}

    def _created(self, option: str, name: str, directory: Path) -> str:
        """The branch checked out after creating `name`. Creating one that exists fails and leaves the old one checked
        out: `git switch -c topic; git push origin HEAD` would push that."""
        if option in self.RESETS or name == self.current(directory) or not self.protected.local_branch(directory, name):
            return name
        return UNKNOWN

    def _switched_to(self, subcommand: str, rest: list[str], directory: Path) -> str | None:
        """The branch checked out afterwards; UNKNOWN when it cannot be told; None when the branch stays."""
        if "--" in rest:
            if rest[rest.index("--") + 1:]:
                return None  # `git checkout [X] -- paths` restores files
            rest = [word for word in rest if word != "--"]  # `git checkout X --` only disambiguates X as a branch
        if "-" in rest:
            return UNKNOWN  # the previously checked-out branch
        for index, word in enumerate(rest):
            option, equals, value = word.partition("=")
            if option in self.CREATES and equals and option.startswith("--"):
                return self._created(option, value, directory)  # --create=NAME
            if word[:2] in self.CREATES and len(word) > 2 and not word.startswith("--"):
                return self._created(word[:2], word[2:], directory)  # -bNAME
            if word in self.CREATES:
                return self._created(word, rest[index + 1], directory) if index + 1 < len(rest) else UNKNOWN
            if word == "--detach" or (word == "-d" and subcommand == "switch"):
                return UNKNOWN
            if word in ("-t", "--track"):
                tracked = next((other for other in rest[index + 1:] if not other.startswith("-")), None)
                return tracked.split("/", 1)[-1] if tracked else UNKNOWN
        names = [word for word in rest if not word.startswith("-")]
        if not names or (subcommand == "checkout" and len(names) > 1):
            return None  # `git checkout <tree-ish> <paths>` restores files and keeps the branch
        if unresolved(names[0]):
            return UNKNOWN
        # A path (`git checkout README.md`) or a commit leaves no branch checked out under a new name.
        return names[0] if self.protected.branch_exists(directory, names[0]) else None

    def current(self, directory: Path) -> str | None:
        branch = self.branches.get(self.protected.root(directory))
        if branch is None:
            return self.protected.current(directory)
        return None if branch == UNKNOWN else branch

    def added_url(self, directory: Path, remote: str) -> str | None:
        return self.remotes.get((self.protected.root(directory), remote))


DESTINATION_SETTINGS = re.compile(r"push\.default|remote\.pushdefault|remote\..+\.(?:push|mirror)"
                                  r"|branch\..+\.(?:merge|remote|pushremote)", re.IGNORECASE)


def overrides_destination(git_options: list[str]) -> bool:
    """Whether `git -c KEY=VALUE` / `--config-env` before the subcommand sets where a push without a refspec goes."""
    for index, word in enumerate(git_options):
        if word.startswith("--config-env"):
            return True
        if word == "-c" and index + 1 < len(git_options):
            if DESTINATION_SETTINGS.fullmatch(git_options[index + 1].split("=", 1)[0]):
                return True
    return False


def exempt_safely(protected, directory: Path, remote_or_url: str) -> bool:
    """Whether the repository is exempt; a failure to tell (a broken cache, config or answer) is no exemption."""
    try:
        return bool(protected.exempt(directory, remote_or_url))
    except Exception:  # noqa: BLE001 - the push is already known to hit a protected branch: refuse rather than crash open
        return False


def protected_push(command: str, cwd: Path, protected=None) -> str | None:
    """What protected branch the first matching `git push` of the line writes to, or None. A push to a branch
    the hook cannot resolve (an unknown checked-out branch, a refspec the shell expands) counts as protected."""
    protected = protected or ProtectedBranches()
    state = LineState(protected)
    for words, directory in ShellCommand(command).launched(cwd, {"git", "gh", *SCRIPT_BLOCK.values()}):
        if program_name(words[0]) != "git":
            state.follow(words, directory)
            continue
        subcommand, arguments, push_directory = git_arguments(words, directory)
        if subcommand != "push":
            state.follow(words, directory)
            continue
        targets = push_targets(arguments)
        if not targets:
            continue
        remote, branch = pushed_remote(arguments), state.current(push_directory)
        if remote is None and branch is None:
            remotes = protected.push_remotes(push_directory)
            remote = remotes.pop() if len(remotes) == 1 else None
        elif remote is None:
            remote = protected.push_remote(push_directory, branch)
        overridden = overrides_destination(words[:len(words) - len(arguments) - 1])
        # The remote is chosen by settings when the line names none, whatever branches go; the branches when it
        # names no refspec.
        if remote is None or (overridden and (pushed_remote(arguments) is None or targets[:1] == [CONFIGURED])):
            # Unknown remote, or `git -c push.default=... push`: settings the hook does not read. Neither the
            # destination nor the repository it belongs to is known, so no exemption applies either.
            return UNRESOLVED_PUSH
        if targets[:1] == [CONFIGURED]:
            targets = protected.configured_targets(push_directory, remote, state.current(push_directory))
        added_url = state.added_url(push_directory, remote)
        if added_url == CREATED_IN_LINE:
            continue  # the repository was created empty in this line: its first branch comes by a direct push
        names = protected.names(push_directory, remote)
        # `^refs/heads/main` (git 2.29+) keeps a branch out of what the other refspecs send; git matches it against
        # the full ref name only, so `^main` keeps nothing out.
        excluded = [target[1:] for target in targets if isinstance(target, str) and target.startswith("^")]
        hit = None
        for target in targets:
            if isinstance(target, str) and target.startswith("^"):
                continue
            if target is None:
                target = state.current(push_directory)
            if target in (None, UNKNOWN):
                hit = UNRESOLVED_PUSH
                break
            matched = sorted(name for name in names if matches_branch(target, name)
                             and not any(fnmatch.fnmatchcase(f"refs/heads/{name}", pattern) for pattern in excluded))
            if matched:
                hit = matched[0]
                break
        if not hit:
            continue
        # Asked only now: the exemption may ask GitHub, and only a push to a protected branch needs it.
        if exempt_safely(protected, push_directory, added_url or remote):
            continue
        if added_url:
            # A remote added in this line may not exist yet (`gh repo create` in the same line); only a readable
            # remote with branches, or an unsafe URL, keeps the first push out.
            has_branches = protected.url_has_branches(push_directory, added_url, missing_is_empty=True)
        else:
            has_branches = protected.remote_has_branches(push_directory, remote)
        if has_branches:
            return hit
    return None


class GhApiCall:
    """A `gh api` call that merges a pull request or writes code or refs around a pull request."""

    MERGE_PATHS = re.compile(r"pulls/[^/\s]+/merge\b")
    WRITE_PATHS = re.compile(r"(?:^|/)(?:merges|merge-upstream|git/refs(?:/|$)|contents/)")
    MERGE_MUTATIONS = re.compile(r"\b(?:mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest)\b")
    CREATE_PATHS = re.compile(r"(?:^|/)(?:repos/[^/\s]+/[^/\s]+|repositories/[^/\s]+)/pulls/?(?:\?|$)")
    CREATE_MUTATIONS = re.compile(r"\b(?:createPullRequest|revertPullRequest)\b")
    WRITE_MUTATIONS = re.compile(r"\b(?:mergeBranch|createCommitOnBranch|updateRefs?|createRef|deleteRef)\b")
    FIELD_OPTIONS = {"-f", "-F", "--field", "--raw-field", "--input"}
    VALUE_OPTIONS = FIELD_OPTIONS | {"-X", "--method", "-H", "--header", "-q", "--jq", "-t", "--template", "-p",
                                     "--preview", "--hostname", "--cache"}

    def __init__(self, words: list[str]):
        self.words = words[2:]
        method, self.fields, self.path = None, [], ""
        self.hostname = os.environ.get("GH_HOST") or "github.com"
        index = 0
        while index < len(self.words):
            word = self.words[index]
            option, attached = self._split(word)
            value = attached if attached is not None else (self.words[index + 1] if index + 1 < len(self.words) else "")
            if option in self.VALUE_OPTIONS:
                if option in ("-X", "--method"):
                    method = value.upper()
                if option == "--hostname":
                    self.hostname = value
                if option in self.FIELD_OPTIONS:
                    self.fields.append(value if option != "--input" else "@" + value)
                index += 1 if attached is not None else 2
                continue
            if not word.startswith("-") and not self.path:
                self.path = word
            index += 1
        self.method = method or ("POST" if self.fields else "GET")

    @classmethod
    def _split(cls, word: str) -> tuple[str, str | None]:
        """`-XPUT`, `-X=PUT`, `-iXPUT`, `--field=a=b`, `-fa=b` -> (option, attached value); a bare option or a
        cluster of switches -> (option, None). In a cluster, the first option that takes a value takes the rest."""
        if word.startswith("--"):
            option, equals, value = word.partition("=")
            return option, (value if equals else None)
        if word.startswith("-") and len(word) > 2:
            for position, char in enumerate(word[1:], 1):
                if f"-{char}" in cls.VALUE_OPTIONS:
                    rest = word[position + 1:].removeprefix("=")
                    return f"-{char}", (rest if rest else None)
            return word, None
        return word, None

    def is_graphql(self) -> bool:
        path = self.path.split("?", 1)[0].rstrip("/")
        return path in ("graphql", "/graphql") or path.endswith("/graphql")

    @staticmethod
    def _hidden_query(field: str) -> bool:
        """A query the hook cannot read: from a file (`@file`, `--input`), or with a shell variable or substitution
        in it. GraphQL's own `$variables` are text: GraphQL requires each one used to be declared (`$id: ID!`), so a
        `$name` without a declaration, `${`, `$(` or a backtick is the shell's."""
        name, _equals, value = field.partition("=")
        if field.startswith("@") or (name == "query" and value.startswith("@")):
            return True
        if name != "query":
            return False
        if value.lstrip().startswith(("$", "`")) or any(mark in value for mark in ("${", "$(", "`")):
            return True
        # Declarations stand in the operations' variable lists, never in a comment or a string.
        code = re.sub(r'"""(?:.|\n)*?"""|"(?:\\.|[^"\\])*"|#[^\n]*', " ", value)
        headers = re.findall(r"\b(?:query|mutation|subscription)\b\s*\w*\s*\(([^)]*)\)", code)
        declared = {name for header in headers for name in re.findall(r"\$(\w+)\s*:", header)}
        return any(used not in declared for used in re.findall(r"\$(\w+)", value))

    def publishes(self) -> str | None:
        """"create" or "ready" when the call opens a pull request or takes its draft state away."""
        if not self.is_graphql():
            return "create" if self.method == "POST" and self.CREATE_PATHS.search(self.path) else None
        body = " ".join(self.words)
        if not re.search(r"\bmutation\b", body):
            return None  # a search for the name of one
        return "create" if self.CREATE_MUTATIONS.search(body) else "ready" if re.search(r"\bmarkPullRequestReadyForReview\b", body) else None

    def slug(self) -> str | None:
        """`owner/name` from the path; None for gh's `{owner}/{repo}` placeholders, which mean the current repository."""
        match = re.search(r"repos/([^/\s]+/[^/\s]+)/", self.path)
        return match.group(1) if match and "{" not in match.group(1) else None

    def action(self) -> str | None:
        """"topic", "hidden topic", "merge", "write", "create", "ready", "unresolved" or None."""
        # A topic write replaces the whole list, and its value can come from a file, stdin or a variable: the person is
        # asked about every one, whatever the command spells out.
        if self.method != "GET" and re.search(r"(?:^|/)(?:repos/[^/\s]+/[^/\s]+|repositories/[^/\s]+)/topics/?(?:\?|$)",
                                              self.path):
            return ("write" if self.WRITE_PATHS.search(self.path) or self.MERGE_PATHS.search(self.path)
                    else "unresolved" if unresolved(self.path) else "topic")
        if self.is_graphql():
            body = " ".join(self.words)
            if self.MERGE_MUTATIONS.search(body):
                return "merge"
            topics = re.search(r"\bupdateTopics\b", body)
            if self.WRITE_MUTATIONS.search(body):
                return "hidden topic" if topics else "write"  # a write may be exempt, a topic beside it never is
            if any(self._hidden_query(field) for field in self.fields):
                return "unresolved"
            if published := self.publishes():
                return "hidden topic" if topics else published
            # Last: the person is asked about a topic, and one request may hold a refused mutation too.
            return "topic" if topics else None
        if self.method == "GET":
            return None
        if self.MERGE_PATHS.search(self.path):
            return "merge"
        if self.WRITE_PATHS.search(self.path):
            return "write"
        return "unresolved" if unresolved(self.path) else self.publishes()


def topic_edit(words: list[str]) -> bool:
    """`gh repo ... --add-topic` wherever the option stands, or a `gh repo edit` whose words the shell assembles (a
    variable or substitution may become `--add-topic`)."""
    if not words[1:2] == ["repo"] and not (len(words) > 1 and unresolved(words[1])):
        return False
    if any(word.partition("=")[0] == "--add-topic" for word in words[2:]):
        return True
    rest = words[2:]
    if not any(unresolved(word) for word in rest):
        return False
    if rest[:1] and rest[0].startswith("-"):
        return True  # options before the subcommand: which word is it, and what the shell makes of it, is unknown
    return rest[:1] == ["edit"] or (bool(rest) and unresolved(rest[0]))


def gh_actions(command: str, cwd: Path) -> list[tuple[str, str | None, str, Path]]:
    """(action, repository slug or None for the current repository, host, directory) for every gh call of the line
    that merges, writes or hides what it does."""
    found: list[tuple[str, str | None, str, Path]] = []
    # GH_HOST set in the line (`GH_HOST=x gh ...`, `export GH_HOST=x`) points gh elsewhere than the hook sees.
    default_host = UNKNOWN if re.search(r"\bGH_HOST=", command) else os.environ.get("GH_HOST") or "github.com"
    for words, directory in ShellCommand(command).launched(cwd, {"gh"}):
        if topic_edit(words):
            # Values can arrive as globs, CSV quoting or through xargs: every topic is a question. A word the shell
            # assembles may turn the command into another one, so no question fits it.
            hidden = "edit" not in words[2:] or any(unresolved(word) for word in words[1:])
            found.append(("hidden topic" if hidden else "topic", None, default_host, directory))
        elif (plain := GitAdapter.gh_words(words)[0])[1:2] == ["pr"]:  # -R may stand before the command group too
            rest, index = plain[2:], 0
            while index < len(rest) and rest[index].startswith("-"):
                index += 1
            if rest[index:index + 1] in (["create"], ["new"], ["revert"], ["ready"], ["merge"]):  # `new` is gh's alias of create; revert opens a PR
                found.append(({"new": "create", "revert": "create"}.get(rest[index], rest[index]), None, default_host, directory))
        elif plain[1:3] == ["repo", "sync"]:
            named = [word for before, word in zip(plain[2:], plain[3:])
                     if not word.startswith("-") and before not in ("-b", "--branch", "-s", "--source")]
            if named:  # [HOST/]OWNER/REPO: its branch on GitHub is written; without it the local one
                *host, owner, name = ["", *named[0].split("/")]
                found.append(("write", f"{owner}/{name}", host[-1] if host[1:] else default_host, directory))
        elif words[1:2] == ["api"]:
            call = GhApiCall(words)
            action = call.action()
            if action:
                hostname = call.hostname if call.hostname != (os.environ.get("GH_HOST") or "github.com") else default_host
                found.append((action, call.slug(), hostname, directory))
                if action == "write" and (published := call.publishes()):  # an exempt repository takes the write alone
                    found.append((published, call.slug(), hostname, directory))
    return found


def opens(words: list[str], start: tuple[str, ...]) -> bool:
    """Whether a program's arguments begin with the words `start`, whatever options stand before and between them: which
    ones take a value the gate does not know, so an option counts both with the next word and without it."""
    at = {0}
    for wanted in start:
        if wanted.startswith("-"):  # an option stands anywhere behind them
            return any(word == wanted or word.startswith(f"{wanted}=") for word in words[min(at, default=len(words)):])
        after = set()
        for index, word in enumerate(words):
            if index in at:
                if word == wanted:
                    after.add(index + 1)
                if word.startswith("-"):
                    at |= {index + 1, index + 2}
        at = after
    return bool(at)


class GlabApiCall(GhApiCall):
    """A `glab api` call: gh's options and a few more."""

    FIELD_OPTIONS = GhApiCall.FIELD_OPTIONS | {"--form"}
    VALUE_OPTIONS = GhApiCall.VALUE_OPTIONS | {"--form", "--output", "--placeholder"}


class LineInput:
    """The texts a line may hand to a command of it: here-documents, files behind `<`, and what its programs may print,
    which is their words and the files they name. Read once, however many commands of the line ask."""

    def __init__(self, command: str, cwd: Path):
        self.command, self.cwd = command, cwd

    @functools.cached_property
    def here(self) -> tuple[list[str], list[str]]:
        return ShellCommand.inputs(self.command)

    @functools.cached_property
    def _printed(self) -> list[str]:
        texts, commands = [], [(self.command, self.cwd, 0)]
        while commands:
            command, cwd, depth = commands.pop()
            shell = ShellCommand(command)
            if depth < 3:
                commands += [(body, directory, depth + 1) for body, directory in shell.nested(cwd)]
            for words, directory in shell.programs(cwd):
                texts.append(" ".join(word for word in words[1:] if not re.fullmatch(r"-[neE]+", word)))
                if program_name(words[0]).lower() not in ("echo", "write-output"):  # they print their words on one line
                    # The first word too: a quoted text alone is a command that prints it in PowerShell.
                    texts += [*words, *(self.read(name, directory) for name in words[1:])]
        return texts

    def texts(self, directory: Path) -> list[str]:
        return [*self.here[0], *(self.read(name, directory) for name in self.here[1]), *self._printed]

    @staticmethod
    def read(name: str, directory: Path, limit: int = 1_000_000) -> str:
        """A file the line names, as far as it can be read: one the line itself writes is not there yet. GitLab takes no
        longer text than the limit."""
        try:
            path = directory / windows_drive_path(os.path.expanduser(name))
            if name and path.is_file():
                with path.open(encoding="utf-8", errors="replace") as file:
                    return file.read(limit)
        except (OSError, ValueError):
            pass
        return ""


class RequestEdit:
    """What a `glab` command or the push options of a `git push` do to a merge request past publish: "create" (opens it or
    makes it ready), "merge", "command" (GitLab carries out a line of the text sent) or "title" (the new title is no
    draft's; whether the request was a draft the line does not say)."""

    UPDATE_VALUES = {"--assignee", "--attach", "--description", "--description-file", "--label", "--merge-after", "--milestone",
                     "--re-request-review", "--repo", "--reviewer", "--state", "--target-branch", "--title", "--unlabel"}
    UPDATE_SHORT_VALUES = "adlmtuR"

    def __init__(self, line: LineInput, words: list[str], directory: Path):
        self.line, self.words, self.directory = line, words, directory

    def found(self) -> tuple[str, str] | None:
        """(the command to name to the agent, what it does)."""
        if program_name(self.words[0]) == "git":
            return self._push()
        arguments = self.words[1:]
        if opens(arguments, ("api",)):
            return self._api(GlabApiCall(["glab", *arguments[arguments.index("api"):]]))
        if not any(opens(arguments, ("mr", name)) for name in ("note", "comment", "update")):
            return None
        texts = [text for word in arguments for text in
                 ((word, word.partition("=")[2], re.sub(r"^-[A-Za-z]+(?=\$?/)", "", word)) if word.startswith("-") else (word,))]
        for word, following in zip(arguments, [*arguments[1:], ""]):
            name, _equals, value = word.partition("=")
            if name == "--description-file":
                texts += self._file(value or following)
        update = opens(arguments, ("mr", "update"))
        # Without -m the comment comes from the input.
        if self._substituted(arguments) or not update and not any(re.match(r"--message\b|-[A-Za-z]*m", word) for word in arguments):
            texts += self.line.texts(self.directory)
        if quick := self._quick(texts):
            return quick
        does = self._updates(arguments[arguments.index("update") + 1:]) if update else None
        return ("glab", does) if does else None

    @staticmethod
    def _substituted(words: list[str]) -> bool:
        return any("$(" in word or "`" in word for word in words)

    @staticmethod
    def _quick(texts: list[str]) -> tuple[str, str] | None:
        # `\n`: printf, $'...' and a push option write a new line so; of $'...' the words keep the `$`.
        return next(((name, "command") for text in texts if (name := GitLabAdapter.quick_action(
            re.sub(r"\\r(?=\\n|$)", "", text.removeprefix("$")).replace("\\n", "\n")))), None)

    @staticmethod
    def _undrafts(title: str) -> bool:
        return bool(title) and not GitLabAdapter.DRAFT.match(title.removeprefix("$"))

    def _file(self, name: str) -> list[str]:
        """The text of a file, and what the line may write into it before it is read."""
        return [LineInput.read(name, self.directory), *self.line.texts(self.directory)]

    def _updates(self, arguments: list[str]) -> str | None:
        """"title" when `glab mr update` sends one that is no draft's: its own, or a commit's (--fill); "create" when `-r`
        stands among joined options."""
        title, filled, index = "", False, 0
        while index < len(arguments):
            word, following = arguments[index], arguments[index + 1] if index + 1 < len(arguments) else ""
            index += 1
            if word.startswith("--"):
                name, equals, value = word.partition("=")
                if name in ("--draft", "--wip") and value.lower() not in ("false", "f", "0"):
                    return None  # glab puts `Draft:` before whatever title goes out
                filled = filled or name in ("--fill", "--fill-title")
                if name in self.UPDATE_VALUES and not equals:
                    value, index = following, index + 1
                title = value if name == "--title" else title
            elif word.startswith("-"):
                for position, char in enumerate(word[1:], 2):
                    if char == "r":
                        return "create"
                    filled = filled or char == "f"
                    if char in self.UPDATE_SHORT_VALUES:
                        value = word[position:].removeprefix("=")
                        if not value:
                            value, index = following, index + 1
                        title = value if char == "t" else title
                        break
        return "title" if (self._undrafts(title) if title else filled) else None

    @classmethod
    def _values(cls, name: str, value) -> list[tuple[str, str]]:
        """(field, text) for a value and, when it is JSON, for every text in it."""
        if isinstance(value, str):
            if value.lstrip()[:1] in ("{", "["):
                try:
                    value = json.loads(value)
                except (ValueError, RecursionError):
                    return [(name, value)]
            else:
                return [(name, value)]
        found, open_values = [], [(name, value)]
        while open_values:
            name, value = open_values.pop()
            if isinstance(value, dict):
                open_values += value.items()
            elif isinstance(value, list):
                open_values += [(name, item) for item in value]
            elif isinstance(value, str):
                found.append((name, value))
        return found

    def _sent(self, call: GlabApiCall) -> list[tuple[str, str]]:
        found = parse_qsl(call.path.partition("?")[2])
        for field in call.fields:
            name, _equals, value = ("", "", field) if field.startswith("@") else field.partition("=")
            if value.startswith("@"):
                found += self._values(name, LineInput.read(value[1:], self.directory))
            else:
                found += self._values(name, value)
            if value.startswith("@") or self._substituted([value]):
                found += [pair for text in self.line.texts(self.directory) for pair in self._values("", text)]
        return found

    def _api(self, call: GlabApiCall) -> tuple[str, str] | None:
        program = "glab api"
        if any(re.search(r"merge_requests/[^/\s]+/merge\b|mergeRequestAccept", word) for word in call.words):
            return program, "merge"
        path = call.path.partition("?")[0].rstrip("/")
        if call.method == "GET":
            return None
        if (unresolved(path) and re.fullmatch(r"[^/]+|.*(?:projects|merge_requests)/[^/]+/[^/]*[$`][^/]*", path, re.DOTALL)) or (
                call.is_graphql() and any(self._unseen(field) for field in call.fields)):
            return program, "hidden"
        if not call.is_graphql() and "merge_requests" not in path:
            return None
        if "merge_trains/" in path:
            return program, "merge"
        if call.method == "POST" and path.endswith("merge_requests"):
            return program, "create"
        sent = self._sent(call)
        texts = [text for _name, text in sent]
        titles = []
        if not call.is_graphql() and re.search(r"merge_requests/[^/]+$", path):
            titles = [text for name, text in sent if name == "title"]
            if "@-" in call.fields and not any(text.lstrip()[:1] == "{" and self._values("", text) != [("", text)]
                                               for text in self.line.texts(self.directory)):
                titles.append("?")  # another program writes the body: whether it names a title is not seen
        if call.is_graphql():
            query = "\n".join(texts)
            if re.search(r"\bmergeRequestAccept\b", query):
                return program, "merge"
            if re.search(r"\bmergeRequestCreate\b", query) or (
                    len(re.findall(r"\bmergeRequestSetDraft\b", query)) > len(re.findall(r"\bdraft\s*:\s*true\b", query))):
                return program, "create"
            texts += [block.strip() or line.replace('\\"', '"') for block, line in re.findall(r'"""(.*?)(?:"""|\Z)|"((?:\\.|[^"\\\n])*)"?', query, re.DOTALL)]
            if re.search(r"\bmergeRequestUpdate\b", query):
                titles = [text for name, text in sent if name == "title"]
                given = dict(sent)
                # `$title: String!` declares a variable and names no title.
                titles += [given.get(variable, "?") if variable else value
                           for variable, value in re.findall(r'(?<!\$)\btitle\s*:\s*(?:\$(\w+)|"*\s*([^"]*))', query)]
        return self._quick(texts) or ((program, "title") if any(map(self._undrafts, titles)) else None)

    def _unseen(self, field: str) -> bool:
        """A GraphQL query the line does not show: from a variable, or a file that cannot be read and is not written here."""
        name = field.partition("@")[2] if field.startswith(("@", "query=@")) else None
        if name is None:
            return GhApiCall._hidden_query(field)
        return not LineInput.read(name, self.directory) and not any(self.line.here) and name not in ("-", "/dev/stdin")

    def _push(self) -> tuple[str, str] | None:
        """GitLab opens, renames and merges a request by the options of a push (`-o merge_request.create`)."""
        subcommand, arguments, _directory = git_arguments(self.words, self.directory)
        if subcommand != "push":
            return None
        values = [word.partition("=")[2] for word in self.words if word.lower().startswith("push.pushoption=")]
        for word, following in zip(arguments, [*arguments[1:], ""]):
            option = re.fullmatch(r"(?:--pu[a-z-]*|-[a-zA-Z46]*?o)=?(.*)", word, re.DOTALL)
            if option:
                values.append((option[1] or following).removeprefix("$"))
        options = dict(option.groups() for value in values
                       if (option := re.fullmatch(r"(?:merge_request|mr)\.([^=]+)=?(.*)", value, re.DOTALL)))
        for name, does in (("create", "create"), ("auto_merge", "merge"), ("merge_when_pipeline_succeeds", "merge")):
            if name in options:
                return f"git push -o merge_request.{name}", does
        if quick := self._quick([options.get("description", "")]):
            return quick
        return ("git push", "title") if self._undrafts(options.get("title", "")) else None  # GitLab writes it over the draft option's


def hosting_request(command: str, cwd: Path) -> tuple[str, str] | None:
    """What this line does to a request of a git hosting beside GitHub (GitLab, one of a layer), as RequestEdit.found
    tells it; what is refused comes before a title, which the person is asked about.
    A layer whose adapters do not load is its own problem: the rest of the gate goes on."""
    def refused(adapters: list) -> set[tuple[str, str, tuple[str, ...]]]:
        return {(does, name, words) for adapter in adapters if isinstance(adapter, HostingAdapter) for name in adapter.names
                for does, starts in (("create", adapter.publishing), ("merge", adapter.merging)) for words in starts}
    try:
        starts = refused(VcsRegistry.adapters())
    except Exception:  # noqa: BLE001
        starts = refused([GitLabAdapter()])
    title, line = None, LineInput(command, cwd)
    shell = ShellCommand(command)
    # Two searches: in `sudo -u git glab mr merge` the user is no program.
    for words, directory in [*shell.launched(cwd, {name for _does, name, _words in starts}), *shell.launched(cwd, {"git"})]:
        program = program_name(words[0])
        found = next(((name, does) for does, name, start in starts if program == name and opens(words[1:], start)), None)
        if not found and program in ("git", "glab"):
            found = RequestEdit(line, words, directory).found()
        if found and found[1] != "title":
            return found
        title = title or found
    return title


def deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def ask(payload: dict, question: str) -> dict:
    """The person decides in Claude Code's own prompt. Codex, whose calls carry `turn_id`, runs a command its hook answers
    "ask" about: there it is refused."""
    if "turn_id" in payload or payload.get("tool_name") == "exec_command":
        return deny(question + " " + tr("В Codex хук не может спросить человека, поэтому команда отклонена: выбери обратимый путь (git revert, новая ветка) и не проси человека ввести команду."))
    decision = deny(question)
    decision["hookSpecificOutput"]["permissionDecision"] = "ask"
    return decision


def denies(decision: dict | None) -> bool:
    return bool(decision) and decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def command_of(tool_input: dict) -> str:
    command = tool_input.get("command") or tool_input.get("cmd") or ""
    return shlex.join(command) if isinstance(command, list) else str(command)


UNREADABLE = "Команда с байтом NUL или половиной суррогатной пары заблокирована: гейт не может ее прочитать. Убери этот символ и повтори."


def unreadable(command: str) -> bool:
    """A NUL byte or a lone surrogate: a shell drops or replaces it and runs the rest, while the gate would end on it (and
    let the command through) or read another branch."""
    return "\0" in command or any("\ud800" <= char <= "\udfff" for char in command)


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


def decide(payload: dict, protected=None) -> dict | None:
    """Only what the line says decides, except a push to the default branch of a repository that may be exempt.
    A PowerShell line is read twice (hidden_commands): what either reading refuses is refused."""
    if payload.get("tool_name") not in SHELL_TOOLS:
        return None
    if unreadable(command_of(payload.get("tool_input") or {})):
        return deny(tr(UNREADABLE))
    protected = protected or ProtectedBranches()
    decision = decide_reading(payload, protected)
    if denies(decision) or not reads_powershell(payload["tool_name"], command_of(payload.get("tool_input") or {})):
        return decision
    with hidden_commands():
        hidden = decide_reading(payload, protected)
    return hidden if denies(hidden) else decision or hidden


def decide_reading(payload: dict, protected) -> dict | None:
    tool_input = payload.get("tool_input") or {}
    cwd = Path(str(tool_input.get("workdir") or payload.get("cwd") or os.getcwd()))
    command = posix_spelling(payload["tool_name"], command_of(tool_input))
    branch = protected_push(command, cwd, protected)
    if branch == UNRESOLVED_PUSH:
        return deny(tr("Push заблокирован: не удалось заранее определить ветку (переменная, подстановка или неизвестная текущая ветка), а в основную ветку код попадает только через PR. Назови ветку явно: `git push -u origin <ветка>`."))
    if branch:
        return deny(tr("Push в {branch} заблокирован: код попадает в основную ветку только через PR. Закоммить в рабочую ветку, запушь ее и открой PR (`gh pr create`).", branch=branch))
    if touches_evidence(command, cwd):
        return deny(tr("Квитанции тестов и ревью и утверждения человека пишут только review_evidence.py и хуки: команда их не трогает. Читать можно cat, jq, ls; состояние — review_evidence.py status."))
    published = published_branch_push(command, cwd)
    if published:
        return deny(tr("У ветки {branch} уже есть PR: ее следующие коммиты отправляет только review_evidence.py publish, с тестами и ревью.", branch=published))
    actions = gh_actions(command, cwd)
    if any(action == "hidden topic" for action, _slug, _host, _directory in actions):
        return deny(hidden_topic())
    if any(action == "unresolved" for action, _slug, _host, _directory in actions):
        return deny(tr("`{program}` с путем или запросом из переменной, файла или stdin заблокирован: гейт не видит, что он меняет. Подставь путь и текст запроса прямо в команду (`-f query='...'`).", program="gh api"))

    def exempt(slug: str | None, host: str, directory: Path) -> bool:
        if not slug:
            # The current repository: its origin speaks only for writes to the host the line talks to.
            return host.lower() == GITHUB and exempt_safely(protected, directory, "origin")
        try:
            return bool(protected.exempt_slug(slug, host.lower() == GITHUB))
        except Exception:  # noqa: BLE001 - a failure to tell is no exemption
            return False

    if any(action == "write" and not exempt(slug, host, directory) for action, slug, host, directory in actions):
        return deny(tr("Запись кода или веток через `gh api` заблокирована: код попадает в репозиторий через push рабочей ветки и PR."))
    if any(action in ("create", "ready") for action, _slug, _host, _directory in actions):
        return deny(tr("PR публикует только review_evidence.py publish --tests '<раннер>': он прогоняет тесты, получает ревью и создает готовый PR (открытый обновляет). Прямые gh pr create и gh pr ready не используются."))
    if any(action == "merge" for action, _slug, _host, _directory in actions):
        return deny(tr("Мерж PR — только через review_evidence.py merge <номер>: он проверяет тесты и ревью head этого PR. В рабочих проектах — только по просьбе человека."))
    program, does = hosting_request(command, cwd) or ("", "")
    if does == "merge":
        return deny(tr("Запрос на слияние вливает человек на странице запроса: проверить тесты и ревью его последнего коммита здесь нечем. {program} для этого не используется.", program=program))
    if does == "create":
        return deny(tr("Запрос на слияние публикует только review_evidence.py publish --tests '<раннер>': он прогоняет тесты, получает ревью и сам открывает запрос. Прямой вызов {program} для этого не используется.", program=program))
    if does == "hidden":
        return deny(tr("`{program}` с путем или запросом из переменной, файла или stdin заблокирован: гейт не видит, что он меняет. Подставь путь и текст запроса прямо в команду (`-f query='...'`).", program=program))
    if does == "command":
        return deny(tr("В тексте для GitLab есть строка с {action}: он выполнит ее как команду. Готовым запрос делает только review_evidence.py publish, вливает его человек, а заголовок меняет glab mr update --title. Чтобы упомянуть команду, поставь ее внутрь фразы.", action=program))
    # The questions come last: a yes to one must not let through what the line is refused for.
    rewrite = history_rewrite(command, cwd, protected)
    if rewrite == "push --force" and unclear_force(command, cwd, protected):
        return deny(tr("Принудительный push заблокирован: по команде не видно, что он не попадет в основную ветку. Запусти его отдельно и назови ветку полностью: git push --force <remote> <ветка>:<ветка>."))
    questions = []
    if rewrite:
        questions.append(tr("PUB-2: git {operation} переписывает историю или выбрасывает правки — только с согласия человека. Обратимый путь: git revert.", operation=rewrite))
    if any(action == "topic" for action, _slug, _host, _directory in actions):
        questions.append(topic_question())
    if does == "title":
        questions.append(tr("Новый заголовок запроса на слияние не начинается с «Draft:»: если запрос был черновиком, он станет готовым без тестов и ревью. Разрешай, только если это не черновик."))
    return ask(payload, "\n".join(questions)) if questions else None  # one yes answers them all, so all are shown


def hidden_topic() -> str:
    return topic_question() + " " + tr("Добавь тему отдельной командой, без переменных и подстановок: иначе вопрос человеку не покажет всего, что она делает.")


def topic_question() -> str:
    return tr("Тему репозитория разрешает только человек: тема {direct_push_topic} разрешает агентам пушить прямо в main, и ее нельзя отличить по тексту команды.", direct_push_topic=DIRECT_PUSH_TOPIC)


def decide_in_time(payload: dict, deadline: float = DEADLINE, judge=None) -> dict | None:
    """judge(payload) (this gate's decide() by default) that blocks the command when it does not finish in time:
    for a gate whose recognition is only parsing. Its exceptions are raised here."""
    finished, decision = within(deadline, lambda: (judge or decide)(payload))
    if not finished:
        return deny(tr("Команда остановлена: гейт публикации не проверил ее за {deadline} с. Повтори команду.",
                       deadline=f"{deadline:.0f}"))
    return decision


def main() -> None:
    try:
        decision = decide_in_time(json.loads(sys.stdin.read() or "{}"))
    except Exception as error:  # noqa: BLE001 - a crash before a publication is recognised lets the command through
        print(f"review_gate failed open: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if decision:
        print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
