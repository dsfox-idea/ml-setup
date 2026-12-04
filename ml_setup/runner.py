"""Running external commands with a log, so a failed setup step can be diagnosed afterwards."""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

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

    @staticmethod
    def which(name: str) -> str | None:
        return shutil.which(name)

    def probe(self, argv: list[str], timeout: int = 30) -> subprocess.CompletedProcess | None:
        """A read-only command (version, status): runs even in dry-run; None when the program is missing."""
        try:
            # No terminal input: a program that would ask a question must fail instead of waiting unseen.
            return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
                                  stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as error:
            log.debug("probe %s failed: %s", argv, error)
            return None

    def run(self, argv: list[str], *, cwd: Path | None = None, interactive: bool = False, timeout: float = INSTALL,
            secret_output: bool = False, env: dict[str, str] | None = None) -> str:
        """A command that changes the machine. `interactive` hands the terminal to it (logins, installers with a
        password prompt) and has no time limit: the person sees it and can stop it with Ctrl+C."""
        shown = " ".join(argv)
        if self.dry_run:
            self.planned.append(shown)
            log.info("dry-run: would run %s", shown)
            return ""
        log.info("run: %s", shown)
        try:
            if interactive:
                returncode, output = subprocess.run(argv, cwd=cwd, check=False, env=env).returncode, ""
            else:
                returncode, output = self._quiet(argv, cwd, env, timeout, shown)
        except (OSError, subprocess.SubprocessError) as error:
            raise CommandError(f"{shown}: {error}", shown, str(error)) from error
        if not secret_output:
            log.debug("output of %s:\n%s", shown, output[-4000:])
        if returncode != 0:
            tail = "(вывод скрыт)" if secret_output else output.strip()[-800:]
            raise CommandError(f"{shown} завершилась с кодом {returncode}: {tail}", shown,
                               f"код {returncode}: {tail}" if tail else f"код {returncode}")
        return output

    def _quiet(self, argv: list[str], cwd: Path | None, env: dict[str, str] | None, timeout: float,
               shown: str) -> tuple[int, str]:
        """No terminal input: a program that would ask a question fails instead of waiting unseen. Every
        `heartbeat` seconds a line says the command still runs; past `timeout` it is killed."""
        started = time.monotonic()
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="replace")
        with process:
            while True:
                elapsed = time.monotonic() - started
                try:
                    output, _ = process.communicate(timeout=max(0.01, min(self.heartbeat, timeout - elapsed)))
                    return process.returncode, output or ""
                except subprocess.TimeoutExpired:
                    elapsed = time.monotonic() - started
                    if elapsed >= timeout:
                        process.kill()
                        try:
                            process.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            log.warning("%s: output pipe still open after kill", shown)
                        reason = f"не ответила за {int(timeout)} с, остановлена"
                        raise CommandError(f"{shown}: {reason}", shown, reason) from None
                    print(f"  еще идет: {shorten(shown)}, {int(elapsed)} с", file=sys.stderr, flush=True)


def shorten(command: str, limit: int = 80) -> str:
    return command if len(command) <= limit else command[:limit - 1] + "…"
