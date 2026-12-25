"""The report at the end of a run: a verdict, every step with its outcome, what changed, what to do by hand."""

from __future__ import annotations

import logging
from pathlib import Path

from .i18n import plural, tr
from .changes import ChangeKind
from .readiness import CHECK_TITLE, Readiness
from .steps import SetupStopped, Status, Step, StepResult, is_change

log = logging.getLogger("ml_setup")

ICONS = {
    Status.DONE: "✔", Status.UNCHANGED: "✔", Status.SKIPPED_BY_CHOICE: "↷", Status.SKIPPED_AFTER_FAILURE: "↷",
    Status.FAILED: "✖", Status.NOT_RUN: "·",
}
KINDS = {"programs": ("программа", "программы", "программ"), "files": ("файл", "файла", "файлов"),
         "mcp": ("MCP", "MCP", "MCP"), "plugins": ("плагин", "плагина", "плагинов")}

# A dry run tells what the real run will do: its step lines count the changes by kind, in the future tense.
FUTURE = {ChangeKind.ADDED: "добавит", ChangeKind.UPDATED: "обновит", ChangeKind.REMOVED: "уберет",
          ChangeKind.RESTORED: "вернет", ChangeKind.KEPT: "оставит как есть"}

SUMMARY_WIDTH = 100
EXIT_DONE, EXIT_DECLINED, EXIT_STOPPED, EXIT_PARTIAL, EXIT_INTERRUPTED = 0, 1, 2, 3, 130


class Report:
    def __init__(self, results: list[tuple[Step, StepResult]], log_path: Path, stopped: SetupStopped | None = None,
                 dry_run: bool = False, planned: list[str] | None = None, warnings: list[str] | None = None,
                 readiness: Readiness | None = None):
        self.results, self.log_path, self.stopped = results, log_path, stopped
        self.dry_run, self.planned, self.warnings = dry_run, planned or [], warnings or []
        self.readiness = readiness  # what the check after the install found; None: it did not run

    def _count(self, *statuses: Status) -> int:
        return sum(1 for _step, result in self.results if result.status in statuses)

    @property
    def exit_code(self) -> int:
        if self.stopped is not None:
            return EXIT_INTERRUPTED if self.stopped.interrupted else EXIT_STOPPED
        return EXIT_PARTIAL if self._count(Status.SKIPPED_AFTER_FAILURE) else EXIT_DONE

    def verdict(self) -> str:
        total = len(self.results)
        passed = self._count(Status.DONE, Status.UNCHANGED)
        if self.dry_run:
            return tr("План (--dry-run, ничего не изменено):")
        if self.stopped is not None:
            how = tr("прерван") if self.stopped.interrupted else tr("остановлен")
            return tr("✖ Сетап {how} на шаге «{title}»: сделанное сохранено, повторный запуск продолжит", how=how, title=self.stopped.step.title)
        failed = [step.title for step, result in self.results if result.status is Status.SKIPPED_AFTER_FAILURE]
        if failed:
            return tr("⚠ Сетап установлен частично: {passed} из {total} шагов; не удалось: {failed}", passed=passed, total=total,
                      failed=", ".join(failed))
        skipped = self._count(Status.SKIPPED_BY_CHOICE)
        return tr("✔ Сетап установлен: {passed} из {total} шагов", passed=passed, total=total) + (tr(", пропущено: {skipped}", skipped=skipped) if skipped else "")

    def changed(self) -> str:
        counts = {kind: 0 for kind in KINDS}
        for step, result in self.results:
            if step.kind in counts:
                counts[step.kind] += sum(1 for change in result.changes if is_change(change))
        parts = [f"{count} {plural(count, KINDS[kind])}" for kind, count in counts.items() if count]
        if self.dry_run:
            return tr("Изменится: ") + (", ".join(parts) if parts else tr("ничего, все уже настроено"))
        return tr("Изменено: ") + (", ".join(parts) + tr(" (список — в логе)") if parts else tr("ничего, все уже было настроено"))

    @staticmethod
    def future(result: StepResult) -> str:
        counts: dict[ChangeKind, int] = {}
        for change in result.changes:
            counts[change.kind] = counts.get(change.kind, 0) + 1
        return ", ".join(f"{tr(FUTURE[kind])} {count}" for kind, count in counts.items())

    def hints(self) -> list[str]:
        found: list[str] = []
        for step, result in self.results:
            if result.hint and result.status not in (Status.DONE, Status.UNCHANGED) and result.hint not in found:
                # The check names the sign-ins that are left itself.
                if step.kind != "logins" or self.readiness is None:
                    found.append(result.hint)
        return found + [fix for fix in (self.readiness.fixes() if self.readiness else []) if fix not in found]

    def text(self, main_part: bool = False) -> str:
        """The whole report; `main_part`: a short one for the part before the sign-ins, which then follow."""
        width = max([len(step.title) for step, _result in self.results] + [len(tr(CHECK_TITLE))])
        if main_part:
            passed = self._count(Status.DONE, Status.UNCHANGED)
            return (tr("\nОсновная часть готова: {passed} из {total} шагов. {changed}\nДальше — входы в аккаунты; полный итог — "
                       "после них.", passed=passed, total=len(self.results), changed=self.changed()))
        lines = [self.verdict(), *([self.readiness.verdict()] if self.readiness else []), ""]
        for step, result in self.results:
            summary = result.summary or (tr("не запускался") if result.status is Status.NOT_RUN else "")
            if self.dry_run and result.changes and step.kind != "mcp":  # MCP lines are marks (+name), no tense
                summary = self.future(result)
            if len(summary) > SUMMARY_WIDTH and result.status not in (Status.FAILED, Status.SKIPPED_AFTER_FAILURE):
                summary = summary[:SUMMARY_WIDTH - 1].rstrip() + "…"
            lines.append(f"  {ICONS[result.status]} {step.title:<{width}}  {summary}".rstrip())
        if self.readiness:
            left = len(self.readiness.problems)
            lines.append(f"  {'⚠' if left else '✔'} {tr(CHECK_TITLE):<{width}}  " + (tr("осталось: {left}", left=left) if left else tr("все работает")))
        elif self.dry_run:
            lines.append(f"  {ICONS[Status.NOT_RUN]} {tr(CHECK_TITLE):<{width}}  " + tr("после установки: пробный прогон проверять не может"))
        lines += ["", self.changed()]
        hints = self.hints()
        if hints:
            # A step's default hint is kept in the code's language; the ones built for this run are translated.
            lines += [tr("Сделай вручную:"), *[f"  - {tr(hint)}" for hint in hints]]
        warnings = list(dict.fromkeys([*self.warnings, *(self.readiness.notes if self.readiness else [])]))
        if warnings:
            lines += [tr("Обрати внимание:"), *[f"  ! {warning}" for warning in warnings]]
        if self.dry_run and self.planned:
            lines += [tr("Команды, которые выполнит сетап:"), *[f"  $ {command}" for command in self.planned]]
        lines.append(tr("Лог: {log_path}", log_path=self.log_path))
        return "\n".join(lines)

    def log_changes(self) -> None:
        for step, result in self.results:
            for change in result.changes:
                log.info("change [%s]: %s", step.key, change)
            if result.status in (Status.FAILED, Status.SKIPPED_AFTER_FAILURE):
                log.info("failed [%s]: %s", step.key, result.summary)
