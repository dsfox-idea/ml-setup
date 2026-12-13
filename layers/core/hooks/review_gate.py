"""PreToolUse hook for Claude Code and Codex: a PR is published only with recorded evidence for HEAD.

Gated: `gh pr create` (not --draft) and `gh pr ready` need a passing test run on HEAD and a review of the diff
without undisputed P0-P1 (one Codex with the setup's checklist when it is signed in, otherwise Claude); a `git push`
from a branch with an open non-draft PR needs the test run only. A PR is published in two steps, `gh pr create
--draft` and then `gh pr ready N` (a direct `gh pr create` is refused): `gh pr ready` and a workplace adapter's
publishing commands also need a review of exactly the diff the PR has on GitHub (PublishGate), with no exemption. Evidence comes from review_evidence.py, which runs
the tests and the review itself: the agent cannot write either. A push to main, master or the remote's default branch is
denied: code reaches it only through a PR (an empty remote may take its first branch). Other pushes without a
PR are not gated. Merging a PR (`gh pr merge`, or the merge through `gh api`) asks the person in Claude Code and is
denied in Codex, which has no question to ask.

A crash before the command is recognised as a publication lets it through with a warning: the gate must not
stop ordinary work because of its own bug. Once it is recognised, evidence that cannot be checked, any failure,
or a check that runs past DEADLINE blocks it: a hook that runs past its own timeout would let it through.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_config import HookConfig  # noqa: E402
from hook_text import tr  # noqa: E402
from review_common import (  # noqa: E402
    GitAdapter, PatchSet, Publication, PullRequestSource, ShellCommand, blocks, run, windows_drive_path,
)
from review_evidence import Evidence, EvidenceError, ReceiptStore, Repository, log as evidence_log  # noqa: E402

# Seconds, inside the hook timeout of layer.json (tests/test_hook_budgets.py). A PR's publication asks GitHub for its
# commits (gh, 60 s), whether this clone has them (git, 30 s) and its diff: past the hook's timeout the agent would run
# the command unchecked.
DEADLINE = 170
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

    def branch_exists(self, directory: Path, name: str) -> bool:
        """A local branch, or a remote-tracking one that `git checkout <name>` turns into a local branch."""
        if self._git(directory, ["show-ref", "--verify", "--quiet", f"refs/heads/{name}"]) is not None:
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

    GITHUB = "github.com"

    def on_github(self, url: str) -> bool:
        """Whether a remote URL points at github.com: by its host, or for an SSH host alias (`git@github-work:o/r`)
        by the host name ssh resolves it to. Local paths and other hosts are not."""
        url = url.strip()
        match = re.match(r"(https?|git)://(?:[^@/]*@)?([^/:]+)", url, re.IGNORECASE)
        if match:
            return match.group(2).lower() == self.GITHUB
        match = (re.match(r"(?:ssh|git\+ssh|ssh\+git)://(?:([^@/]*)@)?([^/:]+)(?::(\d+))?", url, re.IGNORECASE)
                 or re.match(r"(?:([^@/:]+)@)?([^/:]{2,}):(?!//)()", url))  # scp-like host:path; `C:` is a drive
        if not match:
            return False
        user, host, port = match.group(1), match.group(2).lower(), match.group(3) or None
        if host == self.GITHUB:
            return True
        return self.ssh_hostname(f"{user}@{host}" if user else host, port) == self.GITHUB

    @staticmethod
    def ssh_hostname(alias: str, port: str | None = None) -> str | None:
        """The host name ssh connects to for `[user@]alias` on `port` (its HostName setting), or None."""
        if alias.startswith("-"):
            return None
        try:
            result = run(["ssh", "-G", *(["-p", port] if port else []), alias], Path.home(), 5)
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        return next((line.split(None, 1)[1].strip().lower() for line in result.stdout.splitlines()
                     if line.lower().startswith("hostname ") and len(line.split(None, 1)) == 2), None)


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


def push_targets(arguments: list[str]) -> list:
    """Destinations a `git push` writes to, as refspec patterns; None is the checked-out branch."""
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
        return [] if "--tags" in words else [CONFIGURED]
    targets: list[str | None] = []
    for refspec in refspecs:
        if unresolved(refspec):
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
        self.branches: dict[str, str] = {}
        self.remotes: dict[tuple[str, str], str] = {}

    def follow(self, words: list[str], directory: Path) -> None:
        if Path(words[0]).name == "gh":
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
                self.branches[key] = UNKNOWN if unresolved(branch) else branch
        elif subcommand == "branch" and rest[:1] in (["-m"], ["-M"], ["--move"]):
            names = [word for word in rest[1:] if not word.startswith("-")]
            self.branches[key] = names[0] if len(names) == 1 and not unresolved(names[0]) else UNKNOWN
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

    CREATES = {"-b", "-B", "-c", "-C", "--orphan", "--create", "--force-create"}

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
                return value  # --create=NAME
            if word[:2] in self.CREATES and len(word) > 2 and not word.startswith("--"):
                return word[2:]  # -bNAME
            if word in self.CREATES:
                return rest[index + 1] if index + 1 < len(rest) else UNKNOWN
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
    for words, directory in ShellCommand(command).launched(cwd, {"git", "gh"}):
        if Path(words[0]).name == "gh":
            state.follow(words, directory)
            continue
        subcommand, push_directory = git_subcommand(words, directory)
        if subcommand != "push":
            state.follow(words, directory)
            continue
        arguments = words[words.index("push") + 1:]
        targets = push_targets(arguments)
        if not targets:
            continue
        remote = pushed_remote(arguments) or protected.push_remote(push_directory, state.current(push_directory))
        overridden = overrides_destination(words[:words.index("push")])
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
    WRITE_PATHS = re.compile(r"(?:^|/)(?:merges|git/refs(?:/|$)|contents/)")
    MERGE_MUTATIONS = re.compile(r"\b(?:mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest)\b")
    WRITE_MUTATIONS = re.compile(r"\b(?:mergeBranch|createCommitOnBranch|updateRefs?|createRef)\b")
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

    def slug(self) -> str | None:
        """`owner/name` from the path; None for gh's `{owner}/{repo}` placeholders, which mean the current repository."""
        match = re.search(r"repos/([^/\s]+/[^/\s]+)/", self.path)
        return match.group(1) if match and "{" not in match.group(1) else None

    def action(self) -> str | None:
        """"topic", "merge", "write", "unresolved" or None."""
        # A topic write replaces the whole list, and its value can come from a file, stdin or a variable: an agent
        # does not write topics through the API at all, whatever the command spells out.
        if self.method != "GET" and re.search(r"(?:^|/)(?:repos/[^/\s]+/[^/\s]+|repositories/[^/\s]+)/topics/?(?:\?|$)",
                                              self.path):
            return "topic"
        if self.is_graphql() and re.search(r"\bupdateTopics\b", " ".join(self.words)):
            return "topic"
        if self.is_graphql():
            body = " ".join(self.words)
            if self.MERGE_MUTATIONS.search(body):
                return "merge"
            if self.WRITE_MUTATIONS.search(body):
                return "write"
            return "unresolved" if any(self._hidden_query(field) for field in self.fields) else None
        if self.method == "GET":
            return None
        if self.MERGE_PATHS.search(self.path):
            return "merge"
        if self.WRITE_PATHS.search(self.path):
            return "write"
        return "unresolved" if unresolved(self.path) else None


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
            # Values can arrive as globs, CSV quoting or through xargs: an agent adds no topics at all.
            found.append(("topic", None, default_host, directory))
        elif (plain := GitAdapter.gh_words(words)[0])[1:2] == ["pr"]:  # -R may stand before the command group too
            rest, index = plain[2:], 0
            while index < len(rest) and rest[index].startswith("-"):
                index += 1
            if rest[index:index + 1] == ["merge"]:
                found.append(("merge", None, default_host, directory))
        elif words[1:2] == ["api"]:
            call = GhApiCall(words)
            action = call.action()
            if action:
                hostname = call.hostname if call.hostname != (os.environ.get("GH_HOST") or "github.com") else default_host
                found.append((action, call.slug(), hostname, directory))
    return found


def gate_log(message: str) -> None:
    """Best effort: a full disk must not turn a denial into an exception, which lets the command through."""
    try:
        evidence_log(message)
    except OSError:
        pass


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
            gate_log(f"publish {self.publication.repo}: not published: {why}")
            return "deny", tr("Публикация PR остановлена: {why}. Сначала на ветке PR: review_evidence.py test -- <раннер> и "
                              "review --requirements <описание PR>; находки P0–P1 исправь или оспорь (dispute).", why=why)
        gate_log(f"publish {self.publication.repo}: diff {patches.digest()[:12]} reviewed by {receipt['reviewer']}")
        return "allow", tr("ревью этого диффа есть ({reviewer}): {summary}", reviewer=receipt["reviewer"],
                           summary=receipt.get("summary", ""))


PUBLICATION = ("test", "review")
PUSH_TO_PR = ("test",)  # a push to the branch of an open PR: the review was needed when the PR was published


def gated(command: str, cwd: Path, pull_requests=OpenPullRequest) -> tuple[Path, tuple[str, ...]] | None:
    """Where the line publishes code to reviewers and the evidence it needs: a PR publication anywhere in the line
    needs the review (`git push && gh pr ready` must not pass on the push's rule), else the first push to an open PR."""
    pushed = None
    for words, directory in ShellCommand(command).launched(cwd, {"git", "gh"}):
        if Path(words[0]).name == "gh":
            if GitAdapter().match(words, directory):  # gh pr create (not a draft) or gh pr ready, as gh reads the options
                return directory, PUBLICATION
            continue
        subcommand, directory = git_subcommand(words, directory)
        if subcommand != "push":
            continue
        branches = pushed_branches(words[words.index("push") + 1:])
        # A directory the hook cannot resolve says nothing about open PRs: the evidence check decides.
        if pushed is None and branches and (unresolved(str(directory))
                                            or any(pull_requests.exists(directory, branch) for branch in branches)):
            pushed = directory, PUSH_TO_PR
    return pushed


def gated_directory(command: str, cwd: Path, pull_requests=OpenPullRequest) -> Path | None:
    found = gated(command, cwd, pull_requests)
    return found[0] if found else None


def deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def command_of(tool_input: dict) -> str:
    command = tool_input.get("command") or tool_input.get("cmd") or ""
    return shlex.join(command) if isinstance(command, list) else str(command)


def running_agent(hooks_dir: Path | None = None) -> str:
    """"codex" when this copy of the hook is installed under the Codex home (ml-setup copies the hooks there for
    Codex), else "claude"."""
    hooks_dir = (hooks_dir or Path(__file__).resolve().parent).resolve()
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    return "codex" if hooks_dir.parent == codex_home else "claude"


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


def decide(payload: dict, pull_requests=OpenPullRequest, protected=None, agent: str | None = None,
           started: float | None = None) -> dict | None:
    """Recognising the command is not bounded here: a slow `gh` before it is known to publish lets the hook time out,
    which lets the command through. The evidence of a recognised publication is checked by DEADLINE from `started`."""
    started = time.monotonic() if started is None else started
    if payload.get("tool_name") not in ("Bash", "exec_command"):
        return None
    protected = protected or ProtectedBranches()
    tool_input = payload.get("tool_input") or {}
    cwd = Path(str(tool_input.get("workdir") or payload.get("cwd") or os.getcwd()))
    command = command_of(tool_input)
    branch = protected_push(command, cwd, protected)
    if branch == UNRESOLVED_PUSH:
        return deny(tr("Push заблокирован: не удалось заранее определить ветку (переменная, подстановка или неизвестная текущая ветка), а в основную ветку код попадает только через PR. Назови ветку явно: `git push -u origin <ветка>`."))
    if branch:
        return deny(tr("Push в {branch} заблокирован: код попадает в основную ветку только через PR. Закоммить в рабочую ветку, запушь ее и открой PR (`gh pr create`).", branch=branch))
    actions = gh_actions(command, cwd)
    if any(action == "topic" for action, _slug, _host, _directory in actions):
        return deny(tr("Темы репозитория добавляет только человек: тема {direct_push_topic} разрешает агентам пушить прямо в main, и ее нельзя отличить по тексту команды. Попроси человека добавить тему самому.", direct_push_topic=DIRECT_PUSH_TOPIC))
    if any(action == "unresolved" for action, _slug, _host, _directory in actions):
        return deny(tr("`gh api` с путем или запросом из переменной, файла или stdin заблокирован: гейт не видит, что он меняет. Подставь путь и текст запроса прямо в команду (`-f query='...'`)."))

    def exempt(slug: str | None, host: str, directory: Path) -> bool:
        if not slug:
            # The current repository: its origin speaks only for writes to the host the line talks to.
            return host.lower() == ProtectedBranches.GITHUB and exempt_safely(protected, directory, "origin")
        try:
            return bool(protected.exempt_slug(slug, host.lower() == ProtectedBranches.GITHUB))
        except Exception:  # noqa: BLE001 - a failure to tell is no exemption
            return False

    if any(action == "write" and not exempt(slug, host, directory) for action, slug, host, directory in actions):
        return deny(tr("Запись кода или веток через `gh api` заблокирована: код попадает в репозиторий через push рабочей ветки и PR."))
    publication = Publication.parse(command, cwd)  # gh pr create / ready, and a workplace adapter's publishing commands
    if publication is not None:
        # The review of exactly the diff the PR has on GitHub; no exemption: an exempt repository still gets its PRs reviewed.
        try:
            finished, outcome = within(DEADLINE - (time.monotonic() - started), lambda: PublishGate(publication).check())
        except Exception as error:  # noqa: BLE001 - a publication whose review was not checked does not go out
            gate_log(f"publish gate error: {error!r}")
            return deny(tr("Публикация PR остановлена: ревью не проверено ({kind}: {error})", kind=type(error).__name__,
                           error=str(error)[:300]))
        if not finished:
            return deny(tr("Публикация PR заблокирована: доказательства не проверены за {deadline} с. Повтори команду.", deadline=DEADLINE))
        decision, message = outcome
        if decision == "deny":
            return deny(message)
    found = gated(command, cwd, pull_requests)
    if found is not None:
        directory, kinds = found
        # Evidence first: an exempt repository is asked about (GitHub may be asked) only when evidence is missing,
        # inside what is left of the budget. The exemption lifts the evidence requirement only.
        def exempt_in_time() -> bool:
            done, answer = within(DEADLINE - (time.monotonic() - started), lambda: exempt_safely(protected, directory, "origin"))
            return bool(done and answer)

        try:
            finished, verdict = within(DEADLINE - (time.monotonic() - started), lambda: Evidence(Repository(directory)).verdict(kinds))
        except Exception as error:  # noqa: BLE001 - a publication whose evidence was not checked does not go out
            if not exempt_in_time():
                return deny(tr("Публикация PR заблокирована: доказательства не проверены ({name}: {error})", name=type(error).__name__, error=error))
            finished, verdict = True, None
        if not finished:
            return deny(tr("Публикация PR заблокирована: доказательства не проверены за {deadline} с. Повтори команду.", deadline=DEADLINE))
        if verdict is not None and not verdict.passed and not exempt_in_time():
            reason = tr("Публикация PR заблокирована, не хватает доказательств:\n- ") + "\n- ".join(verdict.problems)
            if verdict.warnings:
                reason += tr("\nПредупреждения:\n- ") + "\n- ".join(verdict.warnings)
            return deny(reason)
    if any(action == "merge" for action, _slug, _host, _directory in actions):
        reason = tr("Мерж PR — только по просьбе человека.")
        agent = agent or ("codex" if payload.get("tool_name") == "exec_command" else running_agent())
        if agent == "claude":
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": reason}}
        return deny(reason + tr(" Попроси его смержить PR самому."))
    return None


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
        decision = decide(json.loads(sys.stdin.read(1_000_000) or "{}"))
    except Exception as error:  # noqa: BLE001 - a crash before a publication is recognised lets the command through
        print(f"review_gate failed open: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if decision:
        print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
