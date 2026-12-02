"""ml-setup: one run sets up Claude Code and/or Codex with these rules, hooks, StateM, MCP servers and plugins.

    setup.sh [install] [--layer PATH]... [--answers FILE] [--dry-run] [--yes]
    setup.sh status
    setup.sh uninstall [--yes]

A second `install` shows the current setup and asks only what to change; it also updates everything from the
repository. `--answers FILE` answers the questions from JSON (keys as in tests/ci-answers.json).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
from pathlib import Path

from .detect import Environment
from .installer import Installer
from .layers import Layer, LayerError, LayerStack
from .ledger import Ledger
from .mcp import McpCatalog
from .oslayout import OsLayout
from .profile import Profile
from .prompter import AnswersPrompter, ConsolePrompter, Prompter
from .runner import CommandError, CommandRunner
from .toolchain import ToolchainError
from .wizard import Wizard

log = logging.getLogger("ml_setup")
REPOSITORY = Path(__file__).resolve().parent.parent
CORE_LAYER = REPOSITORY / "layers" / "core"


def configure_logging(layout: OsLayout, verbose: bool, dry_run: bool) -> Path:
    """setup.log in the configuration folder; a --dry-run logs to a temporary file and leaves the machine as it is."""
    if dry_run:
        path = Path(tempfile.gettempdir()) / "ml-setup-dry-run.log"
    else:
        layout.config_dir.mkdir(parents=True, exist_ok=True)
        path = layout.config_dir / "setup.log"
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
        self.log_path = configure_logging(self.layout, options.verbose, getattr(options, "dry_run", False))
        self.runner = CommandRunner(dry_run=getattr(options, "dry_run", False))
        self.prompter = self._prompter()
        self.ledger = Ledger.load(self.layout.config_dir)
        self.previous = Profile.load(self.layout.config_dir)

    def _prompter(self) -> Prompter:
        answers = getattr(self.options, "answers", None)
        if answers:
            return AnswersPrompter(json.loads(Path(answers).read_text(encoding="utf-8")))
        return ConsolePrompter()

    def stack(self, profile: Profile) -> LayerStack:
        return LayerStack([Layer.load(CORE_LAYER), *[Layer.load(Path(path)) for path in profile.layers]])

    def install(self) -> int:
        environment = Environment.detect(self.layout, self.runner)
        wizard = Wizard(environment, self.prompter, McpCatalog(), self.previous)
        sections = wizard.sections()
        profile = wizard.build(sections, [Path(path) for path in self.options.layer])
        stack = self.stack(profile)
        wizard.layer_answers(profile, stack.layers[1:], sections)
        self.prompter.show(wizard.summary(profile))
        if not self.options.yes and not self.options.dry_run and not self.prompter.confirm("apply", "Применить?", True):
            self.prompter.show("Ничего не изменено.")
            return 1
        installer = Installer(environment, self.runner, self.prompter, self.ledger)
        try:
            installer.install(profile, stack)
        finally:
            # What was written must be on record even when a later step fails, or a rerun takes it for the person's.
            if not self.runner.dry_run:
                self.ledger.save(self.layout.config_dir)
        if self.runner.dry_run:
            self.report("План (--dry-run, ничего не изменено):", installer.changes + [f"команда: {line}" for line in self.runner.planned], installer.warnings)
            return 0
        profile.save(self.layout.config_dir)
        self.report("Готово.", installer.changes or ["все уже было настроено"], installer.warnings)
        self.prompter.show("Повторный запуск setup покажет текущий сетап и спросит, что поменять. Лог: " + str(self.log_path))
        return 0

    def status(self) -> int:
        if self.previous is None:
            self.prompter.show("Сетап на этой машине еще не ставился.")
            return 1
        environment = Environment.detect(self.layout, self.runner)
        wizard = Wizard(environment, self.prompter, McpCatalog(), self.previous)
        self.prompter.show(wizard.summary(self.previous))
        installer = Installer(environment, self.runner, self.prompter, self.ledger)
        drift = installer.drift()
        self.prompter.show(f"Файлов сетапа: {len(self.ledger.files)}; MCP: "
                           + ", ".join(f"{agent}: {len(names)}" for agent, names in self.ledger.mcp.items()))
        self.prompter.show("Ручные правки файлов сетапа:\n  " + "\n  ".join(drift) if drift else "Файлы сетапа не менялись.")
        return 0

    def uninstall(self) -> int:
        if not self.options.yes and not self.prompter.confirm(
                "uninstall", "Убрать сетап: правила, хуки, настройки, MCP и плагины, которые ставил визард? Твои файлы и правки останутся.", False):
            return 1
        environment = Environment.detect(self.layout, self.runner)
        installer = Installer(environment, self.runner, self.prompter, self.ledger)
        try:
            installer.uninstall()
        finally:
            self.ledger.save(self.layout.config_dir)
        (self.layout.config_dir / Profile.FILE).unlink(missing_ok=True)
        self.report("Сетап убран.", installer.changes, installer.warnings)
        return 0

    def report(self, title: str, changes: list[str], warnings: list[str]) -> None:
        lines = [title, *[f"  - {change}" for change in changes]]
        if warnings:
            lines += ["Обрати внимание:", *[f"  ! {warning}" for warning in warnings]]
        self.prompter.show("\n".join(lines))


def parse(arguments: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="setup", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="install", choices=("install", "status", "uninstall"))
    parser.add_argument("--layer", action="append", default=[], help="folder of an extra layer (layer.json)")
    parser.add_argument("--answers", help="JSON file with answers instead of questions")
    parser.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    parser.add_argument("--yes", action="store_true", help="do not ask for the final confirmation")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> int:
    options = parse(sys.argv[1:] if arguments is None else arguments)
    try:
        command = SetupCommand(options)
        return {"install": command.install, "status": command.status, "uninstall": command.uninstall}[options.command]()
    except (LayerError, ToolchainError, CommandError, ValueError, RuntimeError) as error:
        log.error("setup stopped: %s", error)
        print(f"Остановлено: {error}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nПрервано; уже сделанное останется, повторный запуск продолжит.", file=sys.stderr)
        return 130
