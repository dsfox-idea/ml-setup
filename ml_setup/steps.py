"""Setup steps: each one says what it did, and a failure becomes a question instead of a crash.

A required step that fails can be retried or stops the setup; an optional one can also be skipped. Without a
person at the terminal (an answers file or --yes) an optional step that fails is skipped and a required one stops
the setup. Whatever the outcome, the steps done so far stay done and on record, and the report says so.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable

from .i18n import tr
from .changes import Change, ChangeKind
from .prompter import Prompter
from .runner import CommandError, shorten
from .toolchain import ToolchainError

log = logging.getLogger("ml_setup")

# Failures a step can meet on a real machine: a command failing or hanging, a program that would not install, a
# file the setup cannot read or write, a settings file that does not parse. Anything else is a bug of the setup.
STEP_FAILURES = (CommandError, ToolchainError, OSError, ValueError)
MAX_ATTEMPTS = 5


def is_change(entry: Change) -> bool:
    if not isinstance(entry, Change):
        raise TypeError(f"a change list holds Change(kind, text) entries (ml_setup.changes), not {type(entry).__name__}: {entry!r}")
    return entry.changed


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
        """Done with `summary` (or the changes themselves) when something changed, `unchanged` otherwise; notes
        (the person's own thing left as it is) are shown but do not make a step done."""
        if not any(is_change(change) for change in changes):
            return cls(Status.UNCHANGED, (summary if changes else "") or unchanged, list(changes), hint)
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
    # Marks the start of the step, once before its first attempt; `progress` then gives every change made since,
    # so a failed or retried step still reports what it did.
    begin: Callable[[], None] | None = None
    progress: Callable[[], list[str]] | None = None

    def run(self) -> StepResult:
        return self.action()


class SetupStopped(Exception):
    """The setup stopped at `step`; `results` holds every step, the ones after it as not run."""

    def __init__(self, step: Step, results: list[tuple[Step, StepResult]], interrupted: bool = False):
        super().__init__(step.title)
        self.step, self.results, self.interrupted = step, results, interrupted


def cut(text: str, limit: int = 300) -> str:
    """A long text keeps its start (the exit code) and its end (the last output lines, a timeout)."""
    head = limit // 4
    return text if len(text) <= limit else f"{text[:head]} … {text[-(limit - head - 3):]}"


def describe(error: BaseException) -> str:
    """One readable line for the report: the reason first (the end of a command's output, the OS error and its
    path), then the command; the home folder as ~."""
    if isinstance(error, CommandError) and error.reason:
        # ~ before the cut, which could split the path of the home folder.
        lines = [line.strip() for line in error.reason.replace(str(Path.home()), "~").splitlines() if line.strip()]
        words = error.command.split()
        if len(words) > 2 and words[1] == "-c":  # bash -c "curl ... | sudo bash": the command inside says more
            program = " ".join(words[2:]).removeprefix("set -o pipefail; ")
        else:
            program = " ".join(Path(word).name if index == 0 else word for index, word in enumerate(words[:3]))
        program = f" ({shorten(program, 60)})"
        text = cut(" / ".join(lines[-3:]), 300 - len(program)) + program
    elif isinstance(error, OSError):
        text = f"{error.strerror or error}" + (f": {error.filename}" if error.filename else "")
    else:
        lines = [line.strip() for line in str(error).splitlines() if line.strip()]
        text = " / ".join(lines[:1] + lines[1:][-2:])
    return cut(text.replace(str(Path.home()), "~"))


class StepRunner:
    """Runs steps in order: a line before each, a question on each failure, the results of all of them."""

    def __init__(self, prompter: Prompter, ask: bool, skipped: set[str] | None = None):
        self.prompter, self.ask, self.skipped = prompter, ask, set(skipped or ())

    def run_all(self, steps: list[Step]) -> list[tuple[Step, StepResult]]:
        results: list[tuple[Step, StepResult]] = []
        for index, step in enumerate(steps):
            if step.optional and step.key in self.skipped:
                results.append((step, StepResult(Status.SKIPPED_BY_CHOICE, tr("пропущен тобой"))))
                continue
            try:
                result = self._run(step)
            except KeyboardInterrupt:
                log.info("step %s interrupted", step.key)
                done = step.progress() if step.progress else []
                results.append((step, StepResult(Status.FAILED, tr("прерван (Ctrl+C)"), done, hint=step.hint)))
                results += [(rest, StepResult(Status.NOT_RUN)) for rest in steps[index + 1:]]
                raise SetupStopped(step, results, interrupted=True) from None
            results.append((step, result))
            if result.status is Status.FAILED:
                results += [(rest, StepResult(Status.NOT_RUN)) for rest in steps[index + 1:]]
                raise SetupStopped(step, results)
        return results

    def _run(self, step: Step) -> StepResult:
        if step.begin:
            step.begin()
        result = self._attempts(step)
        if step.progress and result.status in (Status.FAILED, Status.SKIPPED_AFTER_FAILURE):
            result.changes = step.progress()
        return result

    def _attempts(self, step: Step) -> StepResult:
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
                return StepResult(Status.SKIPPED_AFTER_FAILURE, tr("не удался, пропущен: {reason}", reason=reason), hint=step.hint)
            if choice == "stop":
                return StepResult(Status.FAILED, reason, hint=step.hint)

    def _decide(self, step: Step, reason: str, attempt: int) -> str:
        fallback = "skip" if step.optional else "stop"
        options = [("retry", tr("Повторить"))] if attempt < MAX_ATTEMPTS else []
        if step.optional:
            options.append(("skip", tr("Пропустить этот шаг (он необязательный)")))
        options.append(("stop", tr("Остановить сетап (сделанное сохранится, повторный запуск продолжит)")))
        answer_for = getattr(self.prompter, "answer_for", None)
        if not self.ask and not (answer_for and answer_for(f"failure:{step.key}") is not None):
            self.prompter.show(f"  ✖ {step.title}: {reason}")
            return fallback
        try:
            choice = self.prompter.choose(f"failure:{step.key}", tr("Шаг «{title}» не удался: {reason}\nЧто делать?", title=step.title, reason=reason),
                                          options, "retry" if attempt < MAX_ATTEMPTS else fallback)
        except ValueError as error:
            # An answers file with an answer this question does not offer (retry after the last attempt, skip
            # for a required step): the default for a run without a person.
            log.info("failure answer for %s not usable: %s", step.key, error)
            return fallback
        return choice if choice in {value for value, _label in options} else fallback
