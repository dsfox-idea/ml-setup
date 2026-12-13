"""Stop hook: keep working while this session's StateM run is on a non-terminal state.

Delegates the decision to StateM's own stop hook (integrations/hooks/statem_stop_hook.py), which allows the
stop when there is no active run, the state is terminal, or `stop_hook_active` is set. Before that, two
guards that StateM does not have:
- the state directory is per project (ProjectState), not `.statem/` in the cwd;
- the active run must appear in this session's transcript, so a run started in one session does not keep
  another session in the same project from stopping.
Fail-open: any error lets the session stop.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from project_state import ProjectState  # noqa: E402

STATEM_HOOK = HOME / ".local" / "share" / "statem" / "src" / "integrations" / "hooks" / "statem_stop_hook.py"
STATEM_VENV = HOME / ".venvs" / "statem"
STATEM_PYTHON = STATEM_VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
STATEM_COMMAND = HOME / ".local" / "bin" / ("statem.cmd" if os.name == "nt" else "statem")


class SessionRun:
    """The active StateM run of the project, if this session started or used it."""

    def __init__(self, payload: dict):
        self.payload = payload
        self.project = ProjectState(Path(str(payload.get("cwd") or Path.cwd())))

    def active_run_id(self) -> str | None:
        marker = self.project.state_dir() / "active_run"
        if not marker.is_file():
            return None
        return marker.read_text(encoding="utf-8").strip() or None

    def belongs_to_session(self, run_id: str) -> bool:
        transcript = Path(str(self.payload.get("transcript_path") or ""))
        if not transcript.is_file():
            return False
        with transcript.open("rb") as handle:
            return run_id.encode() in handle.read()


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw or "{}")
        session_run = SessionRun(payload)
        run_id = session_run.active_run_id()
        if run_id is None or not session_run.belongs_to_session(run_id):
            return 0
        environment = session_run.project.environment()
        environment["STATEM_COMMAND"] = str(STATEM_COMMAND)
        result = subprocess.run(
            [str(STATEM_PYTHON), str(STATEM_HOOK)], input=raw, capture_output=True, text=True,
            env=environment, timeout=25, check=False,
        )
        sys.stdout.write(result.stdout)
    except Exception as error:  # noqa: BLE001 - the hook must never keep a session from stopping by its own fault
        print(json.dumps({"systemMessage": f"statem_stop failed open: {type(error).__name__}: {error}"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
