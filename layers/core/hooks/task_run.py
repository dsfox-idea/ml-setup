"""The active StateM run of a project and what the person approved in it: the spec and the plan of the task.

A run keeps `spec.md` and `plan.md` in its folder (~/.local/state/statem/<project>/runs/<id>). The person approves
once, the plan together with the spec: the approval records the sha256 of both files; editing either afterwards voids
it. `no-spec.json` records the
agent's statement that a change does not alter behaviour, which the reviewer then checks.

Only hooks write approvals: task_gate.py records them from the person's answer to a question form or from the
person's own message. review_evidence.py reads them (`approved`) and records the exception (`no-spec`).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import unicodedata
from pathlib import Path, PurePath

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from project_state import STATE_ROOT, ProjectState, statem_command  # noqa: E402

PROSE = {".md", ".txt", ".rst"}
# Files and folders that set how agents behave: a change there is a change of behaviour, whatever its suffix.
# Compared without case: macOS and Windows file systems open agents.md as AGENTS.md.
AGENT_FILES = {"claude.md", "claude.local.md", "agents.md", "agents.override.md", "skill.md", "review_checklist.md"}
AGENT_FOLDERS = {"rules", "phases", "phases.en", "skills", "agents", "commands", ".claude", ".codex"}


def once(known: dict, key: tuple, work):
    """work(), asked once per decision: `known` keeps the answers of git, which a patch of many files needs again."""
    if key not in known:
        known[key] = work()
    return known[key]


def only_documentation(paths: list[PurePath], root: Path, known: dict | None = None) -> bool:
    """Whether every file, by its path from the root of its repository, is documentation or a text result outside the
    agents' own files: such an edit needs no spec and no run (rule 41). A repository inside another one is judged by
    its place there too: `.claude/commands` may be a submodule. A document a link among the agents' own files leads to
    (`CLAUDE.md -> docs/guide.md`) is one of them."""
    known = {} if known is None else known
    if not paths or not all(map(_prose, paths)):
        return False
    copies = [(root, PurePath()), *once(known, ("places", root), ProjectState(root).places)]
    if not all(_prose(place / path) for _, place in copies for path in paths):
        return False
    for copy, place in copies:
        linked = once(known, ("links", copy), lambda: linked_by_agents(copy))
        if any(not linked.isdisjoint([path, *path.parents]) for path in (_folded(place / path) for path in paths)):
            return False
    return True


def _prose(inside: PurePath) -> bool:
    return inside.suffix.lower() in PROSE and not _agents_own(inside)


def _agents_own(inside: PurePath) -> bool:
    return inside.name.casefold() in AGENT_FILES or bool(AGENT_FOLDERS & {part.casefold() for part in inside.parts})


def _folded(path: PurePath) -> PurePath:
    """One spelling for the names a file system takes for one: case, and composed or decomposed letters."""
    return PurePath(unicodedata.normalize("NFC", str(path)).casefold())


def linked_by_agents(copy: Path) -> set[PurePath]:
    """The files and folders the tracked symbolic links among the agents' own files lead to, by folded path from the
    root of the copy: every step of a chain, and where the links inside a folder so reached lead. A link to the root
    itself (a repository that is a skill) makes no document the agents' own. Empty outside Git."""
    copy = copy.resolve()
    try:
        links = _tracked_links(copy)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Git that cannot list its links clears no document: the whole copy counts as theirs.
        return {PurePath()} if ProjectState(copy).in_git() else set()
    found, pending = set(), [link for link in links if _agents_own(link.relative_to(copy))]
    while pending:
        new = {path for link in pending for path in _trail(link, links, copy) if copy in path.parents} - found
        found |= new
        pending = [link for link in links if not new.isdisjoint(link.parents)]
    return {_folded(path.relative_to(copy)) for path in found}


def _tracked_links(copy: Path) -> dict[Path, str]:
    """Each symbolic link in the index and its target. From Git, not from the disk: with core.symlinks=false (Windows)
    a link is checked out as a text file, and a sparse checkout leaves it out."""
    def git(*arguments: str, given: bytes = b"") -> bytes:
        return subprocess.run(["git", *arguments], cwd=copy, input=given, capture_output=True, timeout=4, check=True).stdout

    entries = [entry.split(b"\t", 1) for entry in git("ls-files", "-s", "-z").split(b"\0") if entry.startswith(b"120000 ")]
    blobs, links = git("cat-file", "--batch", given=b"".join(head.split()[1] + b"\n" for head, _ in entries)) if entries else b"", {}
    for _, name in entries:
        header, blobs = blobs.split(b"\n", 1)  # <sha> blob <size>
        size = int(header.split()[-1])
        links[copy / os.fsdecode(name)], blobs = os.fsdecode(blobs[:size]), blobs[size + 1:]
    return links


def _trail(link: Path, links: dict[Path, str], copy: Path) -> set[Path]:
    """The links passed on the way from a link to its file, and that file. The path is walked here, not by the system,
    which may not know the links (see _tracked_links)."""
    passed, at, rest, followed = set(), copy, list(link.relative_to(copy).parts), 0
    while rest:
        part = rest.pop(0)
        at = at.parent if part == ".." else at / part
        if part == ".." or not (at in links or os.path.islink(at)):
            continue
        followed += 1
        if followed > 40:  # a circle: the system gives up there too
            return passed
        passed.add(at)
        rest, at = [*PurePath(links.get(at) or os.readlink(at)).parts, *rest], at.parent
    return passed | {at}


class TaskRun:
    FILES = {"spec": "spec.md", "plan": "plan.md"}
    APPROVALS = "approvals.json"
    EXCEPTION = "no-spec.json"

    def __init__(self, directory: Path):
        self.directory = directory

    FINAL = ("report", "cancel")  # dev-task's final nodes: a finished task approves nothing any more

    @classmethod
    def active(cls, cwd: Path) -> "TaskRun | None":
        """The run StateM is checking a transition of (STATEM_RUN_ID), else the project's active run; None when there is
        none or it reached a final node."""
        state = ProjectState(cwd).state_dir()
        run_id = os.environ.get("STATEM_RUN_ID", "").strip()
        if not run_id:
            try:
                run_id = (state / "active_run").read_text(encoding="utf-8").strip()
            except OSError:
                return None
        directory = state / "runs" / run_id
        if not run_id or not directory.is_dir():
            return None
        try:
            current = json.loads((directory / "state.json").read_text(encoding="utf-8")).get("current")
        except (OSError, ValueError, AttributeError):
            current = None
        return None if current in cls.FINAL else cls(directory)

    @classmethod
    def start(cls, cwd: Path) -> "TaskRun":
        """A new dev-task run of the project, for a change without a spec: it has no name of a task to go by.
        RuntimeError with the reason when StateM did not start it."""
        project, run_id = ProjectState(cwd), time.strftime("no-spec-%Y%m%d-%H%M%S")
        command = [str(statem_command()), "start", str(Path.home() / ".claude" / "statem" / "dev-task.yaml"), "--run-id", run_id]
        try:
            result = subprocess.run(command, cwd=project.root(), env=project.environment(), capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"{type(error).__name__}: {error}") from error
        run = cls.active(cwd)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip()[-300:] or f"exit {result.returncode}")
        if run is None or run.directory.name != run_id:  # another session's task: the exception is not for its edits
            raise RuntimeError(f"{run_id} is not the active run: {run.directory if run else None}")
        return run

    def node(self) -> str | None:
        """The node of dev-task the run is on."""
        value = self._read("state.json").get("current")
        return value if isinstance(value, str) else None

    @classmethod
    def named(cls, run_id: str) -> "TaskRun | None":
        """The unfinished run with this id in any project, when exactly one has it: the run a question names by its path
        runs/<id>/spec.md. Not only the active one: a second task of a project moves the marker, the first stays open."""
        found = []
        for directory in STATE_ROOT.glob(f"*/runs/{run_id}"):
            try:
                current = json.loads((directory / "state.json").read_text(encoding="utf-8")).get("current")
            except (OSError, ValueError, AttributeError):
                continue
            if current and current not in cls.FINAL:
                found.append(cls(directory))
        return found[0] if len(found) == 1 else None

    @classmethod
    def active_in(cls, state: Path) -> "TaskRun | None":
        try:
            run_id = (state / "active_run").read_text(encoding="utf-8").strip()
        except OSError:
            return None
        directory = state / "runs" / run_id
        if not run_id or not directory.is_dir():
            return None
        try:
            current = json.loads((directory / "state.json").read_text(encoding="utf-8")).get("current")
        except (OSError, ValueError, AttributeError):
            current = None
        return None if current in cls.FINAL else cls(directory)

    def path(self, kind: str) -> Path:
        return self.directory / self.FILES[kind]

    def digest(self, kind: str) -> str | None:
        """sha256 of the spec or plan, None when the file is missing or empty."""
        try:
            data = self.path(kind).read_bytes()
        except OSError:
            return None
        return hashlib.sha256(data).hexdigest() if data.strip() else None

    def _read(self, name: str) -> dict:
        try:
            value = json.loads((self.directory / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _write(self, name: str, value: dict) -> None:
        target = self.directory / name
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temporary, target)

    def approve(self, source: str, expected: dict | None = None) -> str | None:
        """Records the person's one approval of the plan together with the spec it builds on, both as they are now.
        Returns the name of a missing or empty file, then nothing is recorded; None when both are recorded."""
        digests = {kind: self.digest(kind) for kind in self.FILES}
        missing = [self.FILES[kind] for kind, digest in digests.items() if digest is None]
        if missing:
            return ", ".join(missing)
        if expected is not None and digests != expected:
            return ", ".join(name for kind, name in self.FILES.items() if digests[kind] != expected.get(kind))
        at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        approvals = self._read(self.APPROVALS)
        for kind, digest in digests.items():
            approvals[kind] = {"sha256": digest, "at": at, "source": source}
        self._write(self.APPROVALS, approvals)
        return None

    def was_approved(self) -> bool:
        """Whether the person approved a plan of this run, this version or an earlier one."""
        return "plan" in self._read(self.APPROVALS)

    def approved(self, kind: str) -> bool:
        record = self._read(self.APPROVALS).get(kind)
        digest = self.digest(kind)
        return isinstance(record, dict) and digest is not None and record.get("sha256") == digest

    def declare_exception(self, reason: str) -> None:
        self._write(self.EXCEPTION, {"reason": reason, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})

    def exception(self) -> str | None:
        reason = self._read(self.EXCEPTION).get("reason")
        return reason if isinstance(reason, str) and reason.strip() else None

    def awaits_approval(self) -> bool:
        """Whether there is a plan the person has not approved yet."""
        return self.digest("plan") is not None and not self.ready_to_edit()

    def ready_to_edit(self) -> bool:
        return bool(self.exception()) or (self.approved("spec") and self.approved("plan"))
