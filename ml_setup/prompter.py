"""Questions to the person: in the terminal, or answered from a file (CI, scripted installs)."""

from __future__ import annotations

import logging
import sys

from .i18n import tr

log = logging.getLogger("ml_setup")

Option = tuple[str, str]


class Prompter:
    """Every question has a key, so an answers file can answer it, and a default, so Enter accepts it."""

    def choose(self, key: str, question: str, options: list[Option], default: str) -> str:
        raise NotImplementedError

    def choose_many(self, key: str, question: str, options: list[Option], defaults: list[str]) -> list[str]:
        raise NotImplementedError

    def ask_text(self, key: str, question: str, default: str = "", required: bool = True) -> str:
        raise NotImplementedError

    def confirm(self, key: str, question: str, default: bool) -> bool:
        return self.choose(key, question, [("yes", tr("Да")), ("no", tr("Нет"))], "yes" if default else "no") == "yes"

    def show(self, text: str) -> None:
        print(text)


class ConsolePrompter(Prompter):
    def __init__(self, stream_in=None, stream_out=None):
        self.input = stream_in or sys.stdin
        self.output = stream_out or sys.stdout

    def _line(self, prompt: str) -> str:
        self.output.write(prompt)
        self.output.flush()
        line = self.input.readline()
        if line == "":
            raise EOFError("no answer: the input ended")
        return line.strip()

    def choose(self, key: str, question: str, options: list[Option], default: str) -> str:
        self.output.write(f"\n{question}\n")
        for index, (value, label) in enumerate(options, 1):
            mark = tr(" (по умолчанию)") if value == default else ""
            self.output.write(f"  {index}. {label}{mark}\n")
        while True:
            answer = self._line(tr("Номер варианта [Enter — по умолчанию]: "))
            if not answer:
                return default
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return options[int(answer) - 1][0]
            self.output.write(tr("Нужен номер из списка.\n"))

    def choose_many(self, key: str, question: str, options: list[Option], defaults: list[str]) -> list[str]:
        self.output.write(f"\n{question}\n")
        for index, (value, label) in enumerate(options, 1):
            mark = "x" if value in defaults else " "
            self.output.write(f"  [{mark}] {index}. {label}\n")
        while True:
            answer = self._line(tr("Номера через пробел, 0 — ничего [Enter — отмеченные]: "))
            if not answer:
                return list(defaults)
            if answer == "0":
                return []
            parts = answer.replace(",", " ").split()
            if all(part.isdigit() and 1 <= int(part) <= len(options) for part in parts):
                return [options[int(part) - 1][0] for part in dict.fromkeys(parts)]
            self.output.write(tr("Нужны номера из списка.\n"))

    def ask_text(self, key: str, question: str, default: str = "", required: bool = True) -> str:
        suffix = f" [{default}]" if default else ""
        while True:
            answer = self._line(f"\n{question}{suffix}: ") or default
            if answer or not required:
                return answer
            self.output.write(tr("Ответ обязателен.\n"))


class AnswersPrompter(Prompter):
    """Answers from a mapping; a question it has no answer for takes its default, and the log says so."""

    def __init__(self, answers: dict):
        self.answers = answers

    def _lookup(self, key: str):
        if key in self.answers:
            return self.answers[key]
        general = key.split(":", 1)[0]
        return self.answers.get(general)

    def answer_for(self, key: str):
        """The file's answer to the question `key` (or to its kind, `failure` for `failure:mcp`), None if none."""
        return self._lookup(key)

    def choose(self, key: str, question: str, options: list[Option], default: str) -> str:
        value = self._lookup(key)
        allowed = [option for option, _label in options]
        if value is None:
            log.info("answers: %s -> default %s", key, default)
            return default
        if value not in allowed:
            raise ValueError(f"answer {key}={value!r} is not one of {allowed}")
        return value

    def choose_many(self, key: str, question: str, options: list[Option], defaults: list[str]) -> list[str]:
        value = self._lookup(key)
        if value is None:
            return list(defaults)
        allowed = {option for option, _label in options}
        if not isinstance(value, list) or not set(value) <= allowed:
            raise ValueError(f"answer {key}={value!r} must be a list from {sorted(allowed)}")
        return value

    def ask_text(self, key: str, question: str, default: str = "", required: bool = True) -> str:
        value = self._lookup(key)
        value = default if value is None else str(value)
        if required and not value:
            raise ValueError(f"answers file must give {key}")
        return value

    def show(self, text: str) -> None:
        log.info("%s", text)
        print(text)
