"""Running external commands with a log, so a failed setup step can be diagnosed afterwards."""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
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


@dataclass
class CommandRunner:
    """Runs commands; with `dry_run` it records what it would run and runs nothing that changes the machine."""

    dry_run: bool = False
    planned: list[str] = field(default_factory=list)
    heartbeat: float = 30.0
    # Programs a dry run planned to install: found from then on, as the real run finds them after installing.
    planned_tools: set[str] = field(default_factory=set)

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
            tail = tr("(вывод скрыт)") if secret_output else output.strip()[-800:]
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


def stop_tree(process: subprocess.Popen, shown: str) -> str:
    """Kills the command and every process it started (its process group; the process tree on Windows); returns what
    it printed until then."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False, timeout=30)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    process.kill()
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
