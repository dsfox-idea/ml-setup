"""Setup steps: each one says what it did, and a failure becomes a question instead of a crash.

A required step that fails can be retried or stops the setup; an optional one can also be skipped. Without a
person at the terminal (an answers file or --yes) an optional step that fails is skipped and a required one stops
the setup. Whatever the outcome, the steps done so far stay done and on record, and the report says so.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from .prompter import Prompter
from .runner import CommandError
from .toolchain import ToolchainError

log = logging.getLogger("ml_setup")

# Failures a step can meet on a real machine: a command failing or hanging, a program that would not install, a
# file the setup cannot read or write, a settings file that does not parse. Anything else is a bug of the setup.
STEP_FAILURES = (CommandError, ToolchainError, OSError, ValueError)
MAX_ATTEMPTS = 5


class Status(Enum):
    DONE = "done"
    UNCHANGED = "unchanged"
    SKIPPED_BY_CHOICE = "skipped_by_choice"
    SKIPPED_AFTER_FAILURE = "skipped_after_failure"
    FAILED = "failed"
    NOT_RUN = "not_run"


@dataclass
class StepResult:
    status: Status
    summary: str = ""
    changes: list[str] = field(default_factory=list)
    hint: str = ""

    @classmethod
    def from_changes(cls, changes: list[str], unchanged: str, summary: str = "", hint: str = "") -> "StepResult":
        """Done with `summary` (or the changes themselves) when something changed, `unchanged` otherwise."""
        if not changes:
            return cls(Status.UNCHANGED, unchanged, hint=hint)
        return cls(Status.DONE, summary or "; ".join(changes), list(changes), hint)


@dataclass
class Step:
    key: str
    title: str
    action: Callable[[], StepResult]
    optional: bool = False
    # What the person can do by hand when the step did not work out.
    hint: str = "проверь сеть и запусти setup снова: сделанное сохранится, сетап продолжит"
    # What the report counts this step's changes as: files, MCP servers, plugins.
    kind: str = "files"

    def run(self) -> StepResult:
        return self.action()


class SetupStopped(Exception):
    """The setup stopped at `step`; `results` holds every step, the ones after it as not run."""

    def __init__(self, step: Step, results: list[tuple[Step, StepResult]], interrupted: bool = False):
        super().__init__(step.title)
        self.step, self.results, self.interrupted = step, results, interrupted


def describe(error: BaseException) -> str:
    """One readable line for the report: the command and the end of its output, or the OS error and its path."""
    if isinstance(error, OSError):
        where = f": {error.filename}" if error.filename else ""
        return f"{error.strerror or error}{where}"
    lines = [line.strip() for line in str(error).splitlines() if line.strip()]
    text = " / ".join(lines[:1] + lines[1:][-2:])
    return text if len(text) <= 300 else text[:299] + "…"


class StepRunner:
    """Runs steps in order: a line before each, a question on each failure, the results of all of them."""

    def __init__(self, prompter: Prompter, ask: bool, skipped: set[str] | None = None):
        self.prompter, self.ask, self.skipped = prompter, ask, set(skipped or ())

    def run_all(self, steps: list[Step]) -> list[tuple[Step, StepResult]]:
        results: list[tuple[Step, StepResult]] = []
        for index, step in enumerate(steps):
            if step.optional and step.key in self.skipped:
                results.append((step, StepResult(Status.SKIPPED_BY_CHOICE, "пропущен тобой")))
                continue
            try:
                result = self._run(step)
            except KeyboardInterrupt:
                log.info("step %s interrupted", step.key)
                results.append((step, StepResult(Status.FAILED, "прерван (Ctrl+C)", hint=step.hint)))
                results += [(rest, StepResult(Status.NOT_RUN)) for rest in steps[index + 1:]]
                raise SetupStopped(step, results, interrupted=True) from None
            results.append((step, result))
            if result.status is Status.FAILED:
                results += [(rest, StepResult(Status.NOT_RUN)) for rest in steps[index + 1:]]
                raise SetupStopped(step, results)
        return results

    def _run(self, step: Step) -> StepResult:
        attempt = 0
        while True:
            attempt += 1
            self.prompter.show(f"→ {step.title}…")
            try:
                return step.run()
            except STEP_FAILURES as error:
                reason = describe(error)
                # The terminal gets the short reason in the question or the report; the log keeps the traceback.
                log.info("step %s failed (attempt %d): %s", step.key, attempt, error)
                log.debug("traceback of step %s", step.key, exc_info=True)
                choice = self._decide(step, reason, attempt)
            if choice == "skip":
                return StepResult(Status.SKIPPED_AFTER_FAILURE, f"не удался, пропущен: {reason}", hint=step.hint)
            if choice == "stop":
                return StepResult(Status.FAILED, reason, hint=step.hint)

    def _decide(self, step: Step, reason: str, attempt: int) -> str:
        fallback = "skip" if step.optional else "stop"
        options = [("retry", "Повторить")] if attempt < MAX_ATTEMPTS else []
        if step.optional:
            options.append(("skip", "Пропустить этот шаг (он необязательный)"))
        options.append(("stop", "Остановить сетап (сделанное сохранится, повторный запуск продолжит)"))
        if not self.ask:
            self.prompter.show(f"  ✖ {step.title}: {reason}")
            return fallback
        choice = self.prompter.choose(f"failure:{step.key}", f"Шаг «{step.title}» не удался: {reason}\nЧто делать?",
                                      options, "retry" if attempt < MAX_ATTEMPTS else fallback)
        return choice if choice in {value for value, _label in options} else fallback
