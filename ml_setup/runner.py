"""Running external commands with a log, so a failed setup step can be diagnosed afterwards."""

from __future__ import annotations

import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .i18n import tr

log = logging.getLogger("ml_setup")


# How long a command may run before the setup calls it hung: quick CLI calls, downloads, program installs.
QUICK = 120
DOWNLOAD = 300
INSTALL = 900


class CommandError(RuntimeError):
    """A command that failed: the full message for the log, the reason and the command line for the report."""

    def __init__(self, message: str, command: str = "", reason: str = ""):
        super().__init__(message)
        self.command, self.reason = command, reason


STACK = re.compile(r"^ +at .*\n?", re.MULTILINE)  # of a Node.js program: it stands after the reason and hides it
LONGEST_LINE = 1_000_000  # characters of one line, and of the errors kept


@dataclass(frozen=True)
class Trial:
    """A program started to see whether it works: its exit code (None: still running when it was stopped)."""

    code: int | None
    error: str = ""
    answered: bool = False
    output: str = ""  # the last lines it printed

    def reason(self, timeout: float, quote: bool = True) -> str:
        if self.code is None:
            return tr("не ответил за {timeout} с", timeout=int(timeout))
        last = next((line.strip() for line in reversed(self.error.splitlines()) if line.strip()), "") if quote else ""
        return tr("код {returncode}: {tail}", returncode=self.code, tail=last[-200:]) if last else tr("код {returncode}", returncode=self.code)


@dataclass
class CommandRunner:
    """Runs commands; with `dry_run` it records what it would run and runs nothing that changes the machine."""

    dry_run: bool = False
    planned: list[str] = field(default_factory=list)
    heartbeat: float = 30.0
    # Programs a dry run planned to install: found from then on, as the real run finds them after installing.
    planned_tools: set[str] = field(default_factory=set)
    _trials: set = field(default_factory=set, init=False, repr=False)
    _trials_stopped: bool = field(default=False, init=False, repr=False)

    def which(self, name: str) -> str | None:
        if self.dry_run and name in self.planned_tools:
            return name
        return shutil.which(name)

    def probe(self, argv: list[str], timeout: int = 30, shell_env: dict[str, str] | None = None) -> subprocess.CompletedProcess | None:
        """A read-only command (version, status): runs even in dry-run; None when the program is missing.
        `shell_env`: the person's own shell, started with this environment only."""
        try:
            if shell_env is not None:
                return self._probe_shell(argv, timeout, shell_env)
            # No terminal input: a program that would ask a question must fail instead of waiting unseen.
            return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
                                  stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as error:
            log.debug("probe %s failed: %s", argv, error)
            return None

    @staticmethod
    def _probe_shell(argv: list[str], timeout: int, env: dict[str, str]) -> subprocess.CompletedProcess:
        """In its own session: an interactive shell takes the terminal, which would stop the wizard. Its output goes to
        a file: an agent its profile leaves running (ssh-agent) would hold a pipe open."""
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                       start_new_session=True)
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                stop_tree(process, argv[0])
                raise
            output.seek(0)
            return subprocess.CompletedProcess(argv, returncode, output.read().decode(errors="replace"), "")

    def trial(self, argv: list[str], text: str, *, timeout: float, env: dict[str, str] | None = None, cwd: Path | None = None,
              until: Callable[[str], bool] | None = None, grace: float = 0) -> Trial:
        """Starts the program with `text` as its input and stops it with its children: when it ends, when a line of its
        output satisfies `until` (a server runs on after its answer), or past `timeout`. After its answer it has `grace`
        seconds to end by itself when its input does, and to clear away what it made."""
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        with tempfile.TemporaryFile() as errors:
            try:
                process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                                           text=True, encoding="utf-8", errors="replace", **group)
            except OSError as error:
                raise CommandError(f"{argv[0]}: {error}", argv[0], str(error)) from error
            self._trials.add(process)
            if self._trials_stopped:  # Ctrl+C came while it was starting
                kill_tree(process)
            # Bounded, lines too: a program that prints without end is held back and does not fill the memory.
            lines: queue.Queue[str | None] = queue.Queue(maxsize=100)
            over = threading.Event()

            def read() -> None:
                for line in iter(lambda: process.stdout.readline(LONGEST_LINE), ""):
                    put(line)
                put(None)

            def put(line: str | None) -> None:
                while not over.is_set():
                    try:
                        return lines.put(line, timeout=0.2)
                    except queue.Full:
                        pass

            # A thread of its own: a child that left the group may hold the pipe open after the program is stopped.
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            deadline, answered, code = time.monotonic() + timeout, False, None
            printed: deque[str] = deque(maxlen=20)
            try:
                try:
                    process.stdin.write(text)
                    process.stdin.flush()
                    if until is None:
                        process.stdin.close()
                except OSError:
                    pass  # it ended without reading: its exit code says why
                while not answered and time.monotonic() < deadline:  # one that never stops printing has its limit too
                    line = lines.get(timeout=max(0.01, deadline - time.monotonic()))
                    if line is None:
                        break
                    printed.append(line)
                    answered = until is not None and until(line)
                if not answered:
                    code = process.wait(timeout=max(0.01, deadline - time.monotonic()))
                elif grace:
                    process.stdin.close()
                    process.wait(timeout=grace)
            except (queue.Empty, subprocess.TimeoutExpired, OSError):
                pass
            finally:
                over.set()
                kill_tree(process)
                self._trials.discard(process)
                try:
                    process.wait(timeout=5)
                    process.stdin.close()
                except (OSError, subprocess.TimeoutExpired) as error:  # killed, and the system has not let go of it yet
                    log.info("%s: %s after the kill", argv[0], type(error).__name__)
                reader.join(1)
                if not reader.is_alive():
                    process.stdout.close()
            errors.seek(max(0, errors.seek(0, os.SEEK_END) - LONGEST_LINE))
            return Trial(code, errors.read().decode("utf-8", errors="replace"), answered, "".join(printed))

    def stop_trials(self) -> None:
        """Ctrl+C during the checks: nothing they started stays behind, or starts after it."""
        self._trials_stopped = True
        for process in list(self._trials):
            kill_tree(process)

    @staticmethod
    def post(url: str, text: str, *, timeout: float, until: Callable[[str], bool]) -> tuple[int, bool]:
        """The HTTP status of an MCP server's answer and whether a line of it satisfies `until`; the answer is JSON or a
        stream of events that stays open. The request names this program and nothing about the person."""
        deadline = time.monotonic() + timeout
        request = urllib.request.Request(url, text.encode(), {"Content-Type": "application/json", "User-Agent": "ml-setup",
                                                              "Accept": "application/json, text/event-stream"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                answered, left = False, 100
                while not answered and left and time.monotonic() < deadline and (line := response.readline(LONGEST_LINE)):
                    answered, left = until(line.decode("utf-8", errors="replace").removeprefix("data:")), left - 1
                return response.status, answered
        except urllib.error.HTTPError as error:
            error.close()
            return error.code, False

    def run(self, argv: list[str], *, cwd: Path | None = None, interactive: bool = False, timeout: float = INSTALL,
            secret_output: bool = False, env: dict[str, str] | None = None, ok: tuple[int, ...] = (0,)) -> str:
        """A command that changes the machine. `interactive` hands the terminal to it (logins, installers with a
        password prompt) and has no time limit: the person sees it and can stop it with Ctrl+C. An exit code outside
        `ok` is a failure."""
        shown = " ".join(argv)
        if self.dry_run:
            self.planned.append(shown)
            log.info("dry-run: would run %s", shown)
            return ""
        log.info("run: %s", shown)
        try:
            if interactive:
                # waits for a person: a sign-in or an installer asking for a password, stopped with Ctrl+C
                returncode, output = subprocess.run(argv, cwd=cwd, check=False, env=env).returncode, ""
            else:
                returncode, output = self._quiet(argv, cwd, env, timeout, shown, secret_output)
        except (OSError, subprocess.SubprocessError) as error:
            # Windows does not say which program it did not find.
            unnamed = isinstance(error, OSError) and error.filename is None
            raise CommandError(f"{shown}: {error}", shown, f"{argv[0]}: {error}" if unnamed else str(error)) from error
        if not secret_output:
            log.debug("output of %s:\n%s", shown, output[-4000:])
        if returncode not in ok:
            tail = tr("(вывод скрыт)") if secret_output else STACK.sub("", output).strip()[-800:]
            raise CommandError(tr("{shown} завершилась с кодом {returncode}: {tail}", shown=shown, returncode=returncode, tail=tail), shown,
                               tr("код {returncode}: {tail}", returncode=returncode, tail=tail) if tail else tr("код {returncode}", returncode=returncode))
        return output

    def _quiet(self, argv: list[str], cwd: Path | None, env: dict[str, str] | None, timeout: float,
               shown: str, secret_output: bool = False) -> tuple[int, str]:
        """No terminal input: a program that would ask a question fails instead of waiting unseen. Every
        `heartbeat` seconds a line says the command still runs; past `timeout` it is killed."""
        started = time.monotonic()
        # Its own process group: a command past its limit, or one left by Ctrl+C, is stopped with its children
        # (git-remote-https under git, curl under brew, node under cmd /c), so a retry does not run beside it.
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="replace", **group)
        with process:
            try:
                while True:
                    elapsed = time.monotonic() - started
                    try:
                        output, _ = process.communicate(timeout=max(0.01, min(self.heartbeat, timeout - elapsed)))
                        return process.returncode, output or ""
                    except subprocess.TimeoutExpired:
                        elapsed = time.monotonic() - started
                        if elapsed >= timeout:
                            output = stop_tree(process, shown)
                            if secret_output:
                                output = tr("(вывод скрыт)")
                            log.debug("output of %s before it was stopped:\n%s", shown, output[-4000:])
                            reason = tr("не ответила за {timeout} с, остановлена", timeout=int(timeout))
                            # Last: the report shows the last lines of a reason.
                            tail = output.strip()[-800:]
                            reason = f"{tail}\n{reason}" if tail else reason
                            raise CommandError(f"{shown}: {reason}", shown, reason) from None
                        print(tr("  еще идет: {command}, {elapsed} с", command=shorten(shown), elapsed=int(elapsed)), file=sys.stderr, flush=True)
            except KeyboardInterrupt:
                stop_tree(process, shown)
                raise


def kill_tree(process: subprocess.Popen) -> None:
    """Kills the command and every process it started (its process group; the process tree on Windows)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False, timeout=30)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    process.kill()


def stop_tree(process: subprocess.Popen, shown: str) -> str:
    """Kills the command with its children; returns what it printed until then."""
    kill_tree(process)
    try:
        output, _ = process.communicate(timeout=5)
        return output or ""
    except subprocess.TimeoutExpired as expired:
        # A program that left the group still holds the pipe: what came through it so far (bytes; None on Windows).
        log.warning("%s: output pipe still open after kill", shown)
        output = expired.output or b""
        return output.decode(errors="replace") if isinstance(output, bytes) else output


def shorten(command: str, limit: int = 80) -> str:
    return command if len(command) <= limit else command[:limit - 1] + "…"
