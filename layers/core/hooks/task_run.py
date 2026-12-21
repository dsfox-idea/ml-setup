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
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from project_state import STATE_ROOT, ProjectState  # noqa: E402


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

    def approved(self, kind: str) -> bool:
        record = self._read(self.APPROVALS).get(kind)
        digest = self.digest(kind)
        return isinstance(record, dict) and digest is not None and record.get("sha256") == digest

    def declare_exception(self, reason: str) -> None:
        self._write(self.EXCEPTION, {"reason": reason, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})

    def exception(self) -> str | None:
        reason = self._read(self.EXCEPTION).get("reason")
        return reason if isinstance(reason, str) and reason.strip() else None

    def ready_to_edit(self) -> bool:
        return bool(self.exception()) or (self.approved("spec") and self.approved("plan"))
