"""Running external commands with a log, so a failed setup step can be diagnosed afterwards."""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("ml_setup")


class CommandError(RuntimeError):
    pass


@dataclass
class CommandRunner:
    """Runs commands; with `dry_run` it records what it would run and runs nothing that changes the machine."""

    dry_run: bool = False
    planned: list[str] = field(default_factory=list)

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

    def run(self, argv: list[str], *, cwd: Path | None = None, interactive: bool = False, timeout: int = 1800,
            secret_output: bool = False, env: dict[str, str] | None = None) -> str:
        """A command that changes the machine. `interactive` hands the terminal to it (logins, installers)."""
        shown = " ".join(argv)
        if self.dry_run:
            self.planned.append(shown)
            log.info("dry-run: would run %s", shown)
            return ""
        log.info("run: %s", shown)
        try:
            if interactive:
                result = subprocess.run(argv, cwd=cwd, timeout=timeout, check=False, env=env)
                output = ""
            else:
                result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout,
                                        check=False, env=env)
                output = result.stdout + result.stderr
        except (OSError, subprocess.SubprocessError) as error:
            raise CommandError(f"{shown}: {error}") from error
        if not secret_output:
            log.debug("output of %s:\n%s", shown, output[-4000:])
        if result.returncode != 0:
            tail = "(output hidden)" if secret_output else output.strip()[-800:]
            raise CommandError(f"{shown} exited with {result.returncode}: {tail}")
        return output
