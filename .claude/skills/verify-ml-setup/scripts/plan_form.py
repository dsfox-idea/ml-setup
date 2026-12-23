# /// script
# requires-python = ">=3.12"
# dependencies = ["pyte"]
# ///
"""Shows where Claude Code asks for the approval of a plan, in a real window of this machine's own setup.

    uv run .claude/skills/verify-ml-setup/scripts/plan_form.py [arguments for claude]

Starts `claude` in a throwaway repository, asks for a small change, waits for the plan, approves it and watches the side
pane. Exit 0 only when the plan and its buttons are in the chat with no pane beside them, and after the approval the pane
holds the steps with a finished one struck through. The screens stay in /tmp/verify-ml-setup/<time>-plan-form-*/.
Takes about a minute and a little of the account's limit; macOS and Linux. Of the run only the folder's trust entry stays, in
Claude Code's own ~/.claude.json: open windows write that file too, so the script leaves it alone.

Control: with `--plugin-dir <a copy of the plan-pane plugin>` it must fail.
"""

from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

import pyte

COLUMNS, ROWS = 190, 60  # a pane opens only in a wide window
REQUEST = ("Change hello.py so that it prints the current date after hello. Start with plan mode and a plan of three short "
           "steps. Ask nothing, start no subagents. After the approval keep the steps in task_plan.")
# The plan (it names hello.py), the question under it and its first button, in this order.
FORM, ELSEWHERE = r"Claude's plan:.*hello\.py.*Would you like to proceed\?\s+❯ 1\. Yes", r"ready to execute|Approve and execute|plan pane"


class Window:
    """Claude Code in a terminal of its own, its screen kept as text."""

    def __init__(self, folder: Path, arguments: list[str], evidence: Path):
        self.evidence, self.shots = evidence, 0
        self.screen = pyte.Screen(COLUMNS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        # Nothing of the Claude Code session that may be running this script.
        environment = {name: value for name, value in os.environ.items() if not name.startswith("CLAUDE") or name == "CLAUDE_CONFIG_DIR"}
        self.pid, self.terminal = pty.fork()
        if self.pid == 0:
            os.chdir(folder)
            os.execvpe("claude", ["claude", "--model", "sonnet", *arguments], {**environment, "TERM": "xterm-256color"})
        fcntl.ioctl(self.terminal, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))

    def text(self) -> str:
        return "\n".join(line.rstrip() for line in self.screen.display)

    def read(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if select.select([self.terminal], [], [], 0.2)[0]:
                try:
                    self.stream.feed(os.read(self.terminal, 65536))
                except OSError:
                    return  # the window is closed

    def wait(self, pattern: str, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if re.search(pattern, self.text(), re.IGNORECASE | re.DOTALL):
                self.read(1.5)  # the rest of the screen
                return True
            self.read(0.5)
        return False

    def press(self, keys: str) -> None:
        os.write(self.terminal, keys.encode())
        self.read(1.5)

    def shot(self, name: str) -> None:
        self.shots += 1
        (self.evidence / f"{self.shots}-{name}.txt").write_text(self.text() + "\n", encoding="utf-8")

    def pane(self) -> list[tuple[str, bool]]:
        """The rows of the side pane, each with whether it is struck through; empty when no pane is open."""
        cells = [[self.screen.buffer[row][column] for column in range(COLUMNS)] for row in range(ROWS)]
        edges = {column: sum(line[column].data == "│" for line in cells) for column in range(COLUMNS // 3, COLUMNS)}
        edge = max(edges, key=lambda column: edges[column])
        if edges[edge] < ROWS // 3:
            return []
        rows = []
        for line in cells:
            inside = line[edge + 1:]
            row = "".join(cell.data for cell in inside).strip(" ✕")
            if line[edge].data == "│" and row:
                rows.append((row, any(cell.strikethrough for cell in inside if cell.data.strip())))
        return rows

    def close(self) -> None:
        for stop in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(self.pid, stop)
            except ProcessLookupError:
                break
            self.read(2)
        os.waitpid(self.pid, 0)


def verdict(window: Window) -> str:
    """What is wrong, or an empty string."""
    window.wait(r"trust this folder|❯", 30)
    if re.search(r"trust this folder", window.text(), re.IGNORECASE):
        window.press("\x1b[B")
        window.press("\r")
        window.read(5)
    window.press(REQUEST)
    window.press("\r")
    asked = window.wait(f"{FORM}|{ELSEWHERE}", 180)
    window.shot("approval")
    if not asked:
        return "no plan came for approval in 3 minutes"
    if not re.search(FORM, window.text(), re.DOTALL):
        return "the plan and its buttons are not in the chat"
    if window.pane():
        return "a side pane is open beside the plan"
    window.press("\r")
    end = time.monotonic() + 120
    while time.monotonic() < end:
        window.read(1)
        steps = [row for row in window.pane() if re.match(r"[▶○⏸✓–] (?!\d+/\d+$)", row[0])]
        if any(struck for _, struck in steps):
            window.shot("steps")
            return "" if len(steps) >= 3 else "the pane does not hold the three steps"
    window.shot("steps")
    return "no finished step was struck through in the pane in 2 minutes"


def main() -> int:
    logs = Path("/tmp/verify-ml-setup")
    logs.mkdir(exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix=f"{time.strftime('%Y%m%d-%H%M%S')}-plan-form-", dir=logs))
    folder = Path(tempfile.mkdtemp(prefix="plan-form-")).resolve()
    (folder / "hello.py").write_text('print("hello")\n', encoding="utf-8")
    for command in (["init", "-q"], ["add", "-A"], ["-c", "user.name=verify", "-c", "user.email=verify@localhost", "commit", "-qm", "init"]):
        subprocess.run(["git", *command], cwd=folder, check=True, timeout=30)
    window = Window(folder, sys.argv[1:], evidence)
    try:
        problem = verdict(window)
    finally:
        window.close()
        shutil.rmtree(folder)
        configuration = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        # The session of this run, and the plan its transcript names.
        session = configuration / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(folder))
        said = "".join(path.read_text(encoding="utf-8") for path in session.glob("*.jsonl"))
        for name in set(re.findall(r'"planFilePath":\s*"[^"]*/plans/([\w-]+\.md)"', said)):
            (configuration / "plans" / name).unlink(missing_ok=True)
        shutil.rmtree(session, ignore_errors=True)
    print(f"FAIL: {problem}" if problem else "ok: the plan is approved in the chat, the pane holds the steps and strikes the finished ones")
    print(f"screens: {evidence}")
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main())
