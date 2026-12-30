"""ml-setup: one run sets up Claude Code and/or Codex with these rules, hooks, StateM, MCP servers and plugins.

    setup.sh [install] [--layer PATH]... [--answers FILE] [--dry-run] [--yes]
    setup.sh status
    setup.sh check
    setup.sh uninstall [--yes]
    setup.sh mode classic|native|fast [--agent claude|codex] [--dry-run]

`check` tries what the setup put in place (a new terminal, sign-ins, hooks, MCP servers, plugins) and says what is left;
it changes nothing. Exit code: 0 ready, 1 something is left.
`mode` switches the selected agent between classic, native and fast. With both installed it defaults to Claude Code.

A second `install` shows the current setup and asks only what to change; it also updates everything from the
repository. `--answers FILE` answers the questions from JSON (keys as in tests/ci-answers.json).
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from .agent_folders import AgentFolders
from .detect import Environment
from .i18n import Language, tr
from .installer import AGENT_TITLES, STEP_TITLES, Installer, package_digest
from .finale import Finale
from .layers import Layer, LayerError, LayerStack
from .ledger import Ledger
from .mcp import McpCatalog
from .oslayout import OsLayout
from .profile import AGENTS, LANGUAGES, MODES, Profile
from .readiness import CHECK_TITLE, Problem, Readiness, ReadinessCheck
from .report import EXIT_DECLINED, EXIT_DONE, EXIT_INTERRUPTED, EXIT_PARTIAL, EXIT_STOPPED, Report
from .prompter import AnswersPrompter, ConsolePrompter, Prompter
from .runner import CommandError, CommandRunner
from .steps import SetupStopped
from .toolchain import ToolchainError
from .wizard import Wizard

log = logging.getLogger("ml_setup")
REPOSITORY = Path(__file__).resolve().parent.parent
CORE_LAYER = REPOSITORY / "layers" / "core"


LOG_PATH: Path | None = None


def close_logging() -> None:
    """Close the log file: Windows keeps an open file locked, so the configuration folder could not be moved or
    removed while the setup's handler still holds setup.log."""
    for handler in log.handlers[:]:
        if isinstance(handler, logging.FileHandler):
            handler.close()
            log.removeHandler(handler)


def configure_logging(layout: OsLayout, verbose: bool, dry_run: bool, keep: bool = True) -> Path:
    """setup.log in the configuration folder; a --dry-run logs to a temporary file and leaves the machine as it is, and
    `check` (not `keep`) logs to the screen only, with --verbose."""
    if not keep:
        path = Path(os.devnull)
    elif dry_run:
        # A file of this run: a shared name in /tmp may belong to another user of the machine.
        handle, name = tempfile.mkstemp(prefix="ml-setup-dry-run-", suffix=".log")
        os.close(handle)
        path = Path(name)
    else:
        layout.config_dir.mkdir(parents=True, exist_ok=True)
        path = layout.config_dir / "setup.log"
    global LOG_PATH
    LOG_PATH = path if keep else None
    close_logging()
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.INFO if verbose else logging.WARNING)
    console.setFormatter(logging.Formatter("%(message)s"))
    log.handlers[:] = [handler, console]
    log.setLevel(logging.DEBUG)
    return path


class SetupCommand:
    def __init__(self, options: argparse.Namespace):
        self.options = options
        self.layout = OsLayout.current()
        self.log_path = configure_logging(self.layout, options.verbose, getattr(options, "dry_run", False),
                                          keep=options.command != "check")
        self.runner = CommandRunner(dry_run=getattr(options, "dry_run", False))
        self.prompter = self._prompter()
        self.ledger = Ledger.load(self.layout.config_dir)
        self.previous = Profile.load(self.layout.config_dir)
        self.folders = AgentFolders(self.layout, self.ledger)
        Language.use(self.previous.language if self.previous else Language.detect())

    def _prompter(self) -> Prompter:
        answers = getattr(self.options, "answers", None)
        if answers:
            return AnswersPrompter(json.loads(Path(answers).read_text(encoding="utf-8")))
        return ConsolePrompter()

    def stack(self, profile: Profile) -> LayerStack:
        return LayerStack([Layer.load(CORE_LAYER), *[Layer.load(Path(path)) for path in profile.layers]],
                          profile.language)

    def install(self) -> int:
        self.folders.require_same()
        started = package_digest()  # the wizard waits for the person: an update meanwhile is not what runs here
        environment = Environment.detect(self.layout, self.runner)
        # The first install that gets through, also when it continues a stopped one: /doctor follows it. An
        # install made by an older wizard (no last_run yet, files on record) is not a first one.
        completed_before = self.ledger.completed or self.ledger.last_run.get("status") in ("done", "partial") or (
            not self.ledger.last_run and bool(self.ledger.files))
        if completed_before and not self.ledger.completed and not self.runner.dry_run:
            self.ledger.completed = True  # kept from now on, whatever later runs end with
        unfinished_before = self.ledger.last_run.get("status") in ("stopped", "running")
        wizard = Wizard(environment, self.prompter, self.previous)
        wizard.language()
        if self.previous is not None and unfinished_before:
            # A key, or the title an older run kept (Russian): named in this run's language.
            stopped_at = self.ledger.last_run.get("step", "")
            where = tr(" на шаге «{step}»", step=tr(STEP_TITLES.get(stopped_at, stopped_at))) if stopped_at else ""
            self.prompter.show(tr("Прошлый запуск не дошел до конца{where}: сделанное сохранено, продолжаю. "
                                  "Ничего не меняй — Enter.", where=where))
        sections = wizard.sections()
        profile = wizard.build(sections, [Path(path) for path in self.options.layer])
        stack = self.stack(profile)
        package = package_digest(stack) if package_digest() == started else ""
        wizard.layer_answers(profile, stack.layers[1:], sections)
        # An address that is none stops it here, before anything changes.
        McpCatalog(stack.mcp_servers(stack.renderer(profile.template_vars(), profile.layer_answers))).desired(
            environment, False, Path(), None, Path(), profile.skipped_mcp)
        self.prompter.show(wizard.summary(profile))
        if not self.options.yes and not self.options.dry_run and not self.prompter.confirm("apply", tr("Применить?"), True):
            self.prompter.show(tr("Ничего не изменено."))
            return EXIT_DECLINED
        if not self.runner.dry_run:
            # A run killed before its end (a closed terminal) leaves this; the next run says it continues. No package
            # on record before the new answers are: `mode` would apply them to the files of the install before.
            self.ledger.last_run = {"status": "running", "step": ""}
            self.ledger.package = ""
            self.folders.record()
            self.ledger.save(self.layout.config_dir)
            # The answers are kept before anything changes: a run that stops halfway is continued, not asked again.
            profile.save(self.layout.config_dir)
        installer = Installer(environment, self.runner, self.prompter, self.ledger)
        installer.continues_unfinished_run = unfinished_before
        stopped = None
        def main_part_done(results) -> None:
            self.prompter.show(Report(results, self.log_path, dry_run=self.runner.dry_run).text(main_part=True))

        try:
            results = installer.install(profile, stack, ask=self._ask_on_failure(), between=main_part_done,
                                        package=package)
        except SetupStopped as stop:
            stopped, results = stop, stop.results
        finally:
            # What was written must be on record even when a later step fails, or a rerun takes it for the person's.
            if not self.runner.dry_run:
                self.ledger.save(self.layout.config_dir)
        report = Report(results, self.log_path, stopped, self.runner.dry_run, self.runner.planned, installer.warnings)
        if not self.runner.dry_run:
            status = {EXIT_DONE: "done", EXIT_PARTIAL: "partial"}.get(report.exit_code, "stopped")
            self.ledger.last_run = {"status": status, "step": stopped.step.key if stopped else ""}
            self.ledger.completed = self.ledger.completed or status in ("done", "partial")
            self.ledger.save(self.layout.config_dir)
        succeeded = not self.runner.dry_run and report.exit_code in (EXIT_DONE, EXIT_PARTIAL)
        readiness = self._readiness(installer, profile, stack) if succeeded else None
        doctor = not completed_before and profile.uses("claude") and succeeded
        # At the terminal a key under the report starts the agent in the home folder: Claude Code (with /doctor
        # after the first install), or Codex without it.
        harness = self._harness(environment, profile, doctor) if succeeded and self._terminal() else None
        if doctor:
            opens = bool(harness) and harness[0] == environment.tools.get("claude")
            installer.warnings.append(
                tr("После нажатия клавиши откроется Claude Code с /doctor" if opens else "Запусти Claude Code и набери /doctor")
                + tr(": разовая проверка установки и чистка лишнего (неиспользуемые MCP, плагины, скиллы, дубли в инструкциях)"))
        if succeeded:
            report = Report(results, self.log_path, warnings=installer.warnings, readiness=readiness)
        report.log_changes()
        self.prompter.show(report.text())
        if harness and Finale(stack.finale()).run():
            self._open_harness(harness)
        return report.exit_code

    def _readiness(self, installer: Installer, profile: Profile, stack: LayerStack) -> Readiness | None:
        """The last step. The install is done and on record by now: Ctrl+C here leaves only the check out."""
        self.prompter.show(f"→ {tr(CHECK_TITLE)}…")
        try:
            return ReadinessCheck(installer, profile, stack).run()
        except KeyboardInterrupt:
            installer.warnings.append(tr("Проверка готовности прервана. Повтори ее, когда удобно: {command}", command="setup.sh check"))
            return None

    def check(self) -> int:
        if self.previous is None:
            self.prompter.show(tr("Сетап на этой машине еще не ставился."))
            return 1
        self.folders.use_installed()
        installer = Installer(Environment.detect(self.layout, self.runner), self.runner, self.prompter, self.ledger)
        check = ReadinessCheck(installer, self.previous, self.stack(self.previous))
        self.prompter.show(f"→ {tr(CHECK_TITLE)}…")
        readiness = check.run()
        recorded = check.recorded()
        recorded.problems += [Problem(difference, self.folders.ways_out()) for difference in self.folders.differences()]
        readiness.areas.insert(0, recorded)
        self.prompter.show(readiness.text())
        return 1 if readiness.problems else 0

    @staticmethod
    def _harness(environment: Environment, profile, doctor: bool) -> list[str] | None:
        """The agent a key starts: Claude Code when chosen, installed and signed in, otherwise Codex so."""
        if profile.uses("claude") and environment.has("claude") and environment.claude.logged_in:
            return [environment.tools["claude"], *(["/doctor"] if doctor else [])]
        if profile.uses("codex") and environment.has("codex") and environment.codex.logged_in:
            return [environment.tools["codex"]]
        return None

    def _terminal(self) -> bool:
        return (isinstance(self.prompter, ConsolePrompter) and not self.options.yes and sys.stdin.isatty()
                and sys.stdout.isatty())

    def _open_harness(self, argv: list[str]) -> None:
        """The agent's session in this terminal, in the home folder; the wizard waits for it to end."""
        log.info("run: %s (interactive)", " ".join(argv))
        try:
            session = subprocess.Popen(argv, cwd=self.layout.home)
        except OSError as error:
            log.info("agent session: %s", error)
            self.prompter.show(tr("Агент не запустился; запусти сам: {command}",
                                  command=" ".join([Path(argv[0]).stem, *argv[1:]])))
            return
        # Ctrl+C in the session belongs to Claude Code (it stops a reply there); the wizard only waits.
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            session.wait()  # waits for a person: the session ends when they leave it
        finally:
            signal.signal(signal.SIGINT, previous)

    def _ask_on_failure(self) -> bool:
        """A person at the terminal decides what happens on a failure; an answers file or --yes takes the default."""
        return isinstance(self.prompter, ConsolePrompter) and not self.options.yes

    def status(self) -> int:
        if self.previous is None:
            self.prompter.show(tr("Сетап на этой машине еще не ставился."))
            return 1
        for difference in self.folders.differences():
            self.prompter.show(f"! {difference}")
        self.folders.use_installed()
        environment = Environment.detect(self.layout, self.runner)
        if self.ledger.pending_modes:
            for agent, target in self.ledger.pending_modes.items():
                self.prompter.show(tr("Переключение не завершено. Повтори команду mode {mode} --agent {agent}.",
                                      mode=target, agent=agent))
            return EXIT_STOPPED
        wizard = Wizard(environment, self.prompter, self.previous)
        self.prompter.show(wizard.summary(self.previous))
        installer = Installer(environment, self.runner, self.prompter, self.ledger)
        drift = installer.drift()
        self.prompter.show(tr("Файлов сетапа: {count}; MCP: ", count=len(self.ledger.files))
                           + ", ".join(f"{agent}: {len(names)}" for agent, names in self.ledger.mcp.items()))
        self.prompter.show(tr("Ручные правки сетапа:\n  ") + "\n  ".join(drift) if drift else tr("Сетап вручную не менялся."))
        return 0

    def uninstall(self) -> int:
        if not self.options.yes and not self.prompter.confirm(
                "uninstall", tr("Убрать сетап: правила, хуки, настройки, MCP и плагины, которые ставил визард? Твои файлы и правки останутся."), False):
            return 1
        elsewhere = self.folders.left_elsewhere()
        self.folders.use_installed()  # before the first command of an agent: it writes to its folder
        environment = Environment.detect(self.layout, self.runner)
        installer = Installer(environment, self.runner, self.prompter, self.ledger)
        try:
            installer.uninstall()
            installer.warnings += elsewhere
        finally:
            installer.journal.save()
        if self.runner.dry_run:
            self.report(tr("План удаления (--dry-run, ничего не изменено):"), installer.changes, installer.warnings)
            return 0
        (self.layout.config_dir / Profile.FILE).unlink(missing_ok=True)
        self.report(tr("Сетап убран."), installer.changes, installer.warnings)
        return 0

    def mode(self) -> int:
        if self.previous is None:
            self.prompter.show(tr("Сетап на этой машине еще не ставился."))
            return 1
        agent = self.options.agent or ("claude" if self.previous.uses("claude") else "codex")
        if not self.previous.uses(agent):
            self.prompter.show(tr("Агент {agent} не выбран при установке.", agent=AGENT_TITLES[agent]))
            return 1
        self.folders.require_same()
        profile, target = self.previous, self.options.target
        installer = Installer(Environment.detect(self.layout, self.runner), self.runner, AnswersPrompter({}), self.ledger)
        stack = self.stack(profile)
        # The mode's rules may need files of this package version (env_keys.py): an older install is updated first.
        if self.ledger.package != package_digest(stack):
            self.prompter.show(tr("Пакет обновлен после последней установки: сначала запусти setup.sh, потом mode."))
            return 1
        if agent == "codex":
            if target != "classic":
                installer.check_policy()
            profile.codex_mode = target
        else:
            profile.mode = target
        if target == "classic":
            installer.prepare_classic(profile)
        if not self.runner.dry_run:
            self.ledger.pending_modes[agent] = target
            installer.journal.save()
            profile.save(self.layout.config_dir)
        try:
            changes = installer.switch(profile, stack, agent)
            self.ledger.pending_modes.pop(agent, None)
        finally:
            installer.journal.save()
        if self.runner.dry_run:
            self.report(tr("План переключения (--dry-run, ничего не изменено):"), changes, installer.warnings)
            return 0
        if not changes:
            self.report(tr("Режим {mode} уже стоит, ничего не изменено.", mode=target), changes, installer.warnings)
            return 0
        self.report(tr("Режим {mode}:", mode=target), changes, installer.warnings)
        self.prompter.show(tr("Режим {mode} вступит в силу в новой сессии {agent}.", mode=target, agent=AGENT_TITLES[agent]))
        return 0

    def rules(self) -> int:
        """Print the selected agent's rules without installing them."""
        profile = replace(self.previous) if self.previous else Profile(agents=["claude"], name="", personal_email="",
                                                                               other_vendor_review=True)
        agent = self.options.agent or ("claude" if profile.uses("claude") else "codex")
        profile.language = self.options.language or profile.language
        values = profile.template_vars()
        if self.previous is None:  # no install here: the bench's sessions commit as git is configured
            values["git_identity_rule"] = "Git operations use the identity configured in git."
        stack = self.stack(profile)
        text = self.layout.runnable(stack.rules_text(stack.renderer(values, profile.layer_answers), agent, self.options.target))
        # UTF-8 whatever the console's code page: the install writes the rules in UTF-8, and so does this.
        sys.stdout.flush()
        sys.stdout.buffer.write(text.encode("utf-8"))
        sys.stdout.buffer.flush()
        return 0

    def report(self, title: str, changes: list[str], warnings: list[str]) -> None:
        lines = [title, *[f"  - {change}" for change in changes]]
        if warnings:
            lines += [tr("Обрати внимание:"), *[f"  ! {warning}" for warning in warnings]]
        self.prompter.show("\n".join(lines))


def parse(arguments: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="setup", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="install", choices=("install", "status", "check", "uninstall", "mode", "rules"))
    parser.add_argument("target", nargs="?", choices=MODES, help="mode or rules: classic, native or fast")
    parser.add_argument("--agent", choices=AGENTS, help="mode or rules: select an agent")
    parser.add_argument("--language", choices=LANGUAGES, help="rules: the language of the printed rules")
    parser.add_argument("--layer", action="append", default=[], help="folder of an extra layer (layer.json)")
    parser.add_argument("--answers", help="JSON file with answers instead of questions")
    parser.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    parser.add_argument("--yes", action="store_true", help="do not ask for the final confirmation")
    parser.add_argument("--verbose", action="store_true")
    options = parser.parse_args(arguments)
    if options.agent and options.command not in ("mode", "rules"):
        parser.error("--agent requires mode or rules")
    if options.command == "check" and options.dry_run:
        parser.error("check starts the servers and hooks to try them; it changes nothing and has no dry run")
    return options


def main(arguments: list[str] | None = None) -> int:
    options = parse(sys.argv[1:] if arguments is None else arguments)
    if (options.command in ("mode", "rules")) != (options.target is not None):
        if options.command == "rules":
            print(tr("Укажи режим: setup.sh rules classic|native|fast"), file=sys.stderr)
        elif options.command == "mode":
            print(tr("Укажи режим: setup.sh mode classic|native|fast"), file=sys.stderr)
        else:
            print(tr("Режим указывают только команды mode и rules: setup.sh mode|rules classic|native|fast"), file=sys.stderr)
        return EXIT_STOPPED
    Language.use(Language.detect())  # until the saved profile or the question says otherwise
    try:
        command = SetupCommand(options)
        return {"install": command.install, "status": command.status, "check": command.check, "uninstall": command.uninstall,
                "mode": command.mode, "rules": command.rules}[options.command]()
    except (LayerError, ToolchainError, CommandError, ValueError, RuntimeError) as error:
        log.error("setup stopped: %s", error)
        print(tr("Остановлено: {error}", error=error), file=sys.stderr)
        return EXIT_STOPPED
    except KeyboardInterrupt:
        print(tr("\nПрервано; уже сделанное останется, повторный запуск продолжит."), file=sys.stderr)
        return EXIT_INTERRUPTED
    except EOFError:
        print(tr("\nОстановлено: вопрос без ответа, ввод закрыт. Запусти setup в терминале или с --answers ФАЙЛ."),
              file=sys.stderr)
        return EXIT_STOPPED
    except Exception as error:  # noqa: BLE001 - a bug of the setup must still end with a readable message
        log.debug("setup crashed", exc_info=True)  # the traceback goes to the log file only
        saved = "" if options.dry_run else tr(" Сделанное сохранено.")
        print(tr("Внутренняя ошибка сетапа: {kind}: {error}.{saved} Лог: {log}", kind=type(error).__name__, error=error,
                 saved=saved, log=LOG_PATH or tr("нет")), file=sys.stderr)
        return EXIT_STOPPED
    finally:
        close_logging()
