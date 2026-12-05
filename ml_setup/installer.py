"""Bringing the machine in line with the profile, and taking the setup back out."""

from __future__ import annotations

import json
import logging
import re
import shlex
from pathlib import Path

from .detect import Environment
from .files import Backups, FileWriter, ManagedBlock, ReplaceQuestion
from .layers import LayerStack
from .ledger import Journal, Ledger, digest
from .mcp import REPOSITORY as MCP_REPOSITORY
from .mcp import McpCatalog, McpInstaller
from .oslayout import OsLayout
from .plugins import PluginInstaller
from .profile import Profile
from .prompter import Prompter
from .runner import DOWNLOAD, CommandRunner
from .settings import HookEntry, HookTable, JsonDocument, SettingKeys
from .skills import ExternalSkills
from .statem import PYTHON_VERSION, StatemInstaller
from .changes import Change, ChangeKind
from .steps import SetupStopped, Status, Step, StepResult, StepRunner, is_change
from .toolchain import Toolchain, ToolchainError

log = logging.getLogger("ml_setup")

AGENT_TITLES = {"claude": "Claude Code", "codex": "Codex"}
LOGIN_HINTS = {"claude": "claude auth login", "codex": "codex login", "gh": "gh auth login"}
LOGIN_TITLES = {**AGENT_TITLES, "gh": "GitHub CLI"}
# Run after the report of the main part: the sign-ins, and the GitHub MCP server that needs the GitHub one.
LATE_STEPS = ("logins", "github_mcp")


MCP_CHANGE = re.compile(r"^(\w+): MCP (\S+) ")


def compact(changes: list[str]) -> str:
    """Changes of one step in a table row: "label: path" entries with the same label share it, paths by name."""
    groups: dict[str, list[str]] = {}
    for change in changes:
        label, _, rest = change.rpartition(": ")
        if label and ("/" in rest or "\\" in rest):
            groups.setdefault(label, []).append(Path(rest).name)
        else:
            groups.setdefault(change, [])
    return "; ".join(f"{label}: {', '.join(names)}" if names else label for label, names in groups.items())


def mcp_summary(changes: list[Change]) -> str:
    """"claude: MCP context7 добавлен" ... -> "claude: +context7 +playwright; codex: ~gopls"."""
    agents: dict[str, list[str]] = {}
    for change in changes:
        match = MCP_CHANGE.match(change)
        if match:
            agent, name = match.groups()
            agents.setdefault(agent, []).append(change.kind.value + name)
    return "; ".join(f"{agent}: {' '.join(names)}" for agent, names in agents.items())


class Installer:
    def __init__(self, environment: Environment, runner: CommandRunner, prompter: Prompter, ledger: Ledger):
        self.environment, self.runner, self.prompter, self.ledger = environment, runner, prompter, ledger
        self.layout: OsLayout = environment.layout
        self.toolchain = Toolchain(environment, runner, prompter)
        self.backups = Backups(self.layout.config_dir / "backups", dry_run=runner.dry_run)
        self.journal = Journal(ledger, self.layout.config_dir, runner.dry_run)
        self.writer = FileWriter(ledger, prompter, self.backups, self.layout.home, runner.dry_run, self.journal)
        self.question = ReplaceQuestion(prompter)
        self.changes: list[str] = []
        self.warnings: list[str] = []
        # The last run did not get to its report (stopped, or killed): its notes are repeated.
        self.continues_unfinished_run = False

    @property
    def hook_python(self) -> Path:
        return self.layout.venv_python(self.layout.venv)

    def _tool(self, name: str) -> str:
        """The program's path; in --dry-run a missing program is only planned, so its name stands in."""
        return self.environment.tools.get(name, name)

    # ---- install -------------------------------------------------------------------------------------------------

    def _mark(self) -> None:
        """The start of a step: its changes are what the change lists gain from here on."""
        self._started = (len(self.changes), len(self.writer.changes))

    def _progress(self) -> list[str]:
        own, written = getattr(self, "_started", (0, 0))
        return [self._short(change) for change in self.changes[own:] + self.writer.changes[written:]]

    def _changes_during(self, action) -> list[str]:
        """Runs `action`; the changes of the step so far, earlier failed attempts included."""
        action()
        return self._progress()

    def _step(self, key: str, title: str, action, **options) -> Step:
        def run() -> StepResult:
            try:
                return action()
            finally:
                # On disk after every step: a run killed later (a closed terminal) still knows what it did.
                self.journal.save()

        return Step(key, title, run, begin=self._mark, progress=self._progress, **options)

    def _short(self, text: str) -> str:
        """The text with the home folder as ~; a Change keeps its kind."""
        short = text.replace(str(self.layout.home), "~")
        return text.reworded(short) if isinstance(text, Change) else short

    def _result(self, changes: list[str], unchanged: str, summary: str = "") -> StepResult:
        changes = [self._short(change) for change in changes]
        return StepResult.from_changes(changes, unchanged, summary or compact(changes))

    def _logged_in(self, tool: str) -> bool:
        return self.environment.gh_logged_in if tool == "gh" else getattr(self.environment, tool).logged_in

    # ---- install -------------------------------------------------------------------------------------------------

    def steps(self, profile: Profile, stack: LayerStack) -> list[Step]:
        """The setup in order. Programs first: the rest calls them; logins last: nothing before them needs one."""
        steps = [self._step("programs", "Программы", lambda: self._step_programs(profile), kind="programs",
                      hint="поставь недостающую программу сам (или открой новый терминал) и запусти setup снова")]
        if profile.github_mcp:
            steps.append(self._step("gh", "GitHub CLI", self._step_gh, optional=True, kind="programs",
                              hint="поставь GitHub CLI (https://cli.github.com) и запусти setup снова"))
        steps += [
            self._step("hook_python", "Python для хуков", self._step_hook_python, kind="programs"),
            self._step("files", "Файлы, хуки и скиллы", lambda: self._step_files(profile, stack)),
            self._step("rules", "Правила", lambda: self._step_rules(profile, stack)),
            self._step("settings", "Настройки агентов", lambda: self._step_settings(profile, stack),
                 hint="исправь или убери файл из сообщения и запусти setup снова"),
            self._step("statem", "StateM", self._step_statem, kind="programs"),
            self._step("mcp", "MCP-серверы", lambda: self._step_mcp(profile), kind="mcp"),
            self._step("plugins", "Плагины Claude", lambda: self._step_plugins(profile), optional=profile.uses("claude"),
                       kind="plugins"),
            self._step("logins", "Входы", lambda: self._step_logins(profile), optional=True, kind="logins",
                       hint="войди позже: " + ", ".join(LOGIN_HINTS[tool] for tool in self._pending_logins(profile))),
            self._step("github_mcp", "GitHub MCP", lambda: self._step_github_mcp(profile), kind="mcp"),
        ]
        return steps

    def install(self, profile: Profile, stack: LayerStack, ask: bool = False,
                between=None) -> list[tuple[Step, StepResult]]:
        """Runs every step; raises SetupStopped when one fails and is not skipped. `ask`: a person answers failure
        questions; without one an optional step that fails is skipped, a required one stops the setup, and no
        sign-in starts unasked. `between(results)` runs after the main part, before the sign-ins (the report of
        the main part)."""
        self._renderer = stack.renderer(profile.template_vars(), profile.layer_answers)
        self._ask = ask
        steps = self.steps(profile, stack)
        main = [step for step in steps if step.key not in LATE_STEPS]
        late = [step for step in steps if step.key in LATE_STEPS]
        runner = StepRunner(self.prompter, ask, set(profile.skipped_steps))
        try:
            results = runner.run_all(main)
        except SetupStopped as stop:
            stop.results += [(step, StepResult(Status.NOT_RUN)) for step in late]
            raise
        if between is not None and "logins" not in profile.skipped_steps and self._pending_logins(profile):
            between(results)
        try:
            return results + runner.run_all(late)
        except SetupStopped as stop:
            stop.results = results + stop.results
            raise

    def _installing(self, action) -> list[str]:
        """Runs `action`; every program that appeared meanwhile is a change, also when `action` fails later."""
        before = set(self.environment.tools)
        try:
            action()
        finally:
            self.changes += [Change(ChangeKind.ADDED, f"поставлен {tool}") for tool in sorted(set(self.environment.tools) - before)]
        return self._progress()

    def _step_programs(self, profile: Profile) -> StepResult:
        def ensure() -> None:
            self.toolchain.ensure("git")
            node_before = self.toolchain.node_version()
            node_warning = self.toolchain.ensure_node()
            node_after = self.toolchain.node_version()
            if node_before is not None and node_after is not None and node_after != node_before:
                self.changes.append(Change(ChangeKind.UPDATED, f"Node.js обновлен до {node_after[0]}.{node_after[1]}"))
            if node_warning and node_warning not in self.warnings:
                self.warnings.append(node_warning)
            for agent in profile.agents:
                self.toolchain.ensure(agent)
            if not self.environment.has("uv"):
                raise ToolchainError("uv не найден: запускай визард через setup.sh / setup.ps1, они его ставят")

        changes = self._installing(ensure)
        return self._result(changes, "все уже стояли")

    def _step_gh(self) -> StepResult:
        return self._result(self._installing(lambda: self.toolchain.ensure("gh")), "уже стоит")

    def _step_hook_python(self) -> StepResult:
        return self._result(self._changes_during(self._hook_venv), "уже есть", "создан")

    def _step_files(self, profile: Profile, stack: LayerStack) -> StepResult:
        def write() -> None:
            contents = stack.files(self.layout, self._renderer, profile.agents)
            contents.update(ExternalSkills(self.layout, self.runner, self.ledger, self._tool("git"), journal=self.journal).contents(profile.agents))
            wrapper = self.layout.data_dir / "mcp" / "github_mcp.py"
            contents[wrapper] = (MCP_REPOSITORY / "mcp" / "github_mcp.py").read_bytes()
            hook_config = stack.hook_config(self._renderer)
            if hook_config:
                contents[self.layout.config_dir / "hooks.json"] = (json.dumps(hook_config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            for path, data in sorted(contents.items()):
                self.writer.write(path, data, executable=path.suffix == ".py" and path.parent.name == "hooks")
            statem_wrappers = {self.layout.bin_dir / "statem", self.layout.bin_dir / "statem.cmd"}
            self.writer.remove_unowned(set(contents) | statem_wrappers)
            self._file_count = len(contents)

        self._file_count = 0
        changes = self._changes_during(write)
        return self._result(changes, f"{self._file_count} на месте, без изменений",
                            f"изменено {sum(map(is_change, changes))}, без изменений "
                            f"{max(self._file_count - sum(map(is_change, changes)), 0)}")

    def _step_rules(self, profile: Profile, stack: LayerStack) -> StepResult:
        rules = {agent: stack.rules_text(self._renderer, agent) for agent in ("claude", "codex")}
        return self._result(self._changes_during(lambda: self._blocks(profile, rules)), "уже актуальны")

    def _step_settings(self, profile: Profile, stack: LayerStack) -> StepResult:
        def apply() -> None:
            if profile.uses("claude"):
                self._claude_settings(profile, stack)
            else:
                self._remove_claude_settings()
            self._codex_hooks(profile, stack)

        return self._result(self._changes_during(apply), "уже актуальны")

    def _step_statem(self) -> StepResult:
        statem = StatemInstaller(self.layout, self.runner, self.ledger, self._tool("uv"), self._tool("git"), self.journal)

        def apply() -> None:
            try:
                statem.apply(self.writer)
            finally:
                self.changes += statem.changes

        return self._result(self._changes_during(apply), "уже стоит")

    def _github_names(self) -> set[str]:
        return {entry["name"] for entry in McpCatalog().entries if entry["choice"] == "github"}

    def _step_mcp(self, profile: Profile) -> StepResult:
        # GitHub MCP is its own step after the logins; here it is only kept, never removed.
        github = self._github_names()
        changes = self._changes_during(lambda: self._apply_mcp(profile, github=False, without=github,
                                                               keep=github if profile.github_mcp else set()))
        return self._result(changes, "уже подключены", mcp_summary(changes))

    def _step_github_mcp(self, profile: Profile) -> StepResult:
        github = self._github_names()
        if not profile.github_mcp:
            changes = self._changes_during(lambda: self._apply_mcp(profile, github=False, only=github))
            return self._result(changes, "не выбран", mcp_summary(changes))
        if not self.environment.has("gh"):
            return StepResult(Status.SKIPPED_BY_CHOICE, "нет GitHub CLI",
                              hint="поставь GitHub CLI (https://cli.github.com) и запусти setup снова: GitHub MCP подключится")
        # A dry run with a person plans the sign-in the real run would offer them at the end.
        if not self.environment.gh_logged_in and not (self.runner.dry_run and self._ask):
            return StepResult(Status.SKIPPED_BY_CHOICE, "ждет входа в GitHub",
                              hint=f"войди в GitHub ({LOGIN_HINTS['gh']}) и запусти setup снова: GitHub MCP подключится")
        changes = self._changes_during(lambda: self._apply_mcp(profile, github=True, only=github))
        return self._result(changes, "уже подключен", mcp_summary(changes))

    def _step_plugins(self, profile: Profile) -> StepResult:
        plugins = PluginInstaller(self.environment, self.runner, self.ledger, self.journal)
        if not profile.uses("claude") and not ((self.ledger.plugins or self.ledger.marketplaces) and self.environment.has("claude")):
            return StepResult(Status.UNCHANGED, "Claude Code не выбран")
        try:
            plugins.apply() if profile.uses("claude") else plugins.remove_all()
        finally:
            self.changes += plugins.changes
            self.warnings += [warning for warning in plugins.warnings if warning not in self.warnings]
        return self._result(self._progress(), "уже стоят")

    def _pending_logins(self, profile: Profile) -> list[str]:
        pending = [agent for agent in profile.agents if not self._logged_in(agent)]
        if profile.github_mcp and self.environment.has("gh") and not self._logged_in("gh"):
            pending.append("gh")
        return pending

    def _step_logins(self, profile: Profile) -> StepResult:
        pending = self._pending_logins(profile)
        if not pending:
            return StepResult(Status.UNCHANGED, "все входы уже выполнены")
        # Every sign-in is offered in turn; one that fails does not cancel the others. The failures then fail the
        # step (retry, skip or stop), and a retry offers only the sign-ins still missing.
        outcomes, later, failures = [], [], []
        for tool in pending:
            title = LOGIN_TITLES[tool]
            try:
                if self.prompter.choose(f"login:{tool}", f"{title}: вход не выполнен. Войти сейчас? Откроется браузер; "
                                        "Ctrl+C — пропустить вход", [("login", "Войти сейчас"), ("later", "Позже")],
                                        "login" if self._ask else "later") == "login":
                    self._login(tool, title)
            except KeyboardInterrupt:
                log.info("login %s: skipped with Ctrl+C at the question", tool)
                self.prompter.show(f"\n{title}: вход пропущен.")
            except ToolchainError as error:
                failures.append(f"{tool}: {error}")
            done = self._logged_in(tool)
            outcomes.append(f"{tool} {'✔' if done else '↷'}")
            if not done:
                later.append(LOGIN_HINTS[tool])
        if failures:
            raise ToolchainError("; ".join(failures))
        status = Status.DONE if not later else Status.SKIPPED_BY_CHOICE
        return StepResult(status, "  ".join(outcomes), hint="войди позже: " + ", ".join(later) if later else "")

    def _login(self, tool: str, title: str) -> None:
        """A sign-in cancelled with Ctrl+C is skipped; one that failed fails the step (retry, skip or stop)."""
        try:
            self.toolchain.login(tool)
        except KeyboardInterrupt:
            log.warning("login %s: cancelled", tool)
            self.prompter.show(f"\n{title}: вход пропущен, продолжаю.")

    def _hook_venv(self) -> None:
        if not self.hook_python.exists():
            if not self.layout.venv.exists():
                self.ledger.created(self.layout.venv)
                self.journal.save()  # on record before it exists: a killed run's venv is the setup's
            self.runner.run([self._tool("uv"), "venv", "--quiet", "--python", PYTHON_VERSION, str(self.layout.venv)], timeout=DOWNLOAD)
            self.changes.append(Change(ChangeKind.ADDED, f"создан Python для хуков: {self.layout.venv}"))

    # ---- rules blocks --------------------------------------------------------------------------------------------

    def _blocks(self, profile: Profile, rules: dict[str, str]) -> None:
        targets = {"claude": self.layout.claude_dir / "CLAUDE.md", "codex": self.layout.codex_dir / "AGENTS.md"}
        for agent, path in targets.items():
            if profile.uses(agent):
                self._put_block(agent, path, rules[agent])
            elif str(path) in self.ledger.blocks:
                self._take_block(path, Change(ChangeKind.REMOVED, f"правила сетапа убраны из {path}"))

    def _put_block(self, agent: str, path: Path, rules: str) -> None:
        block = ManagedBlock(path)
        state = self.ledger.blocks.get(str(path))
        current = block.content()
        # An edited block is asked about first, also when the person's text is about to move to .bak.
        if (state is not None and current is not None and state.get("digest") is not None
                and digest(current.encode()) != state["digest"] and current != rules.strip()):
            if not self.question.allows(f"rules:{agent}", f"Блок правил сетапа в {path} (ты его правил)", current, rules.strip()):
                self.changes.append(Change(ChangeKind.KEPT, f"блок правил оставлен с твоими правками: {path}"))
                return
        recorded = Path(state["backup"]) if state and state.get("backup") else None
        # A move to .bak that a killed run did not finish: the .bak is written and on record, the file not yet.
        unfinished = state is not None and recorded is not None and recorded.exists() and state.get("digest") is None
        if state is not None and current is None and path.is_file() and not unfinished:
            # The person removed the setup's block from a file the setup shares with them: asked, as before.
            if not self.question.allows(f"rules:{agent}", f"Блок правил сетапа в {path} удален тобой; вернуть его", "", rules.strip()):
                self.changes.append(Change(ChangeKind.KEPT, f"блок правил не возвращен: {path}"))
                keep = str(recorded) if recorded is not None and recorded.exists() else None
                self.ledger.blocks[str(path)] = {**state, "backup": keep}
                return
            # Agreed: the file is taken as on a first install (the person's text to .bak, the setup's rules in it),
            # unless the setup's .bak of it is still there.
            if recorded is None or not recorded.exists():
                state = {key: value for key, value in state.items() if key != "backup"}
        backup, tools = None, []
        if unfinished:
            backup = recorded
            tools = ManagedBlock.tool_blocks(recorded.read_text(encoding="utf-8", errors="replace"))
        elif state is None or "backup" not in state or (recorded is not None and not recorded.exists() and current is None):
            # The person's own text goes to .bak once, and the file becomes the setup's rules: two sets of
            # instructions in one file contradict each other. Also on a machine where an older setup put its block on
            # top of the person's rules, when the ledger was lost, and when the person moved the .bak back by hand.
            own = self._own_text(block, rules, (state or {}).get("wrapped") or "")
            # Blocks of other tools stay in the file; a .bak is for the person's own text.
            tools = ManagedBlock.tool_blocks(own)
            backup = self._free_backup_name(path) if ManagedBlock.without_tool_blocks(own).strip() else None
            if state is None:
                state = {"created": not path.exists(), "wrapped": rules.strip() if block.wraps_existing(rules) else None}
            state = {**state, "backup": str(backup) if backup else None}
            if backup:
                state["wrapped"] = None
                state["created"] = False
                # On record before the .bak and the file are written: a run killed in between still knows them.
                self.ledger.blocks[str(path)] = {**state, "digest": None}
                self.journal.save()
                # Whole or not at all: a .bak cut short would be taken for a finished move on the next run.
                mode = path.stat().st_mode & 0o7777 if path.exists() else None  # rules only the owner reads stay so
                if current is None:
                    self.journal.write_bytes(backup, path.read_bytes(), mode)  # the whole file: byte for byte, line endings too
                else:
                    self.journal.write_bytes(backup, own.encode("utf-8"), mode)
                self.changes.append(Change(ChangeKind.ADDED, f"твои правила сохранены: {backup}"))
        text = ManagedBlock.with_tool_blocks(ManagedBlock.alone(rules), tools) if backup else block.merged(rules)
        # On record before the file is written (a created file stays the setup's). Only a move to .bak is marked
        # unfinished (digest None): an update killed midway must not be rebuilt from the .bak.
        self.ledger.blocks[str(path)] = {**state, "digest": None if backup else state.get("digest")}
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            self._write_text(path, text, Change(ChangeKind.UPDATED, f"правила обновлены: {path}"))
        if backup is None and recorded is not None and recorded.exists() and self.continues_unfinished_run:
            backup = recorded  # the run that moved it did not get to its report: say it again
        if backup:
            if self.runner.dry_run:
                self.warnings.append(f"Твой {path.name} будет сохранен в {self._short(str(backup))}, а файл получит правила "
                                     "сетапа; вернуть его можно будет через setup uninstall")
            else:
                self.warnings.append(f"Твой прежний {path.name} сохранен в {self._short(str(backup))}: правила сетапа заменили "
                                     f"его. Вернуть: setup uninstall. Вручную: {self._restore_command(backup, path)} "
                                     "(тогда следующий запуск setup снова заменит файл)")
        self.ledger.blocks[str(path)] = {**state, "digest": digest(rules.strip().encode())}

    def _restore_command(self, backup: Path, path: Path) -> str:
        """A command that works when pasted: full paths, quoted for the shell the person uses."""
        if self.layout.is_windows:
            quoted = [str(item).replace("'", "''") for item in (backup, path)]
            return f"Move-Item -Force '{quoted[0]}' '{quoted[1]}'"
        return f"mv {shlex.quote(str(backup))} {shlex.quote(str(path))}"

    @staticmethod
    def _own_text(block: ManagedBlock, rules: str, wrapped: str = "") -> str:
        """What goes to .bak: the person's text outside the setup's block (with the hand-installed rules an older
        install had wrapped, in their place); the whole file when it has no block yet (hand-installed setup rules
        count only when the person added nothing after them). "" when there is nothing of the person's."""
        if not block.path.is_file():
            return ""
        whole = block.path.read_text(encoding="utf-8")
        outside = block.without_block()
        if outside is not None:
            if not outside.strip():
                return ""
            return block.without_block(wrapped) if wrapped else outside
        if block.wraps_existing(rules):
            return whole if whole[len(rules.strip()):].strip() else ""
        return whole if whole.strip() else ""

    @staticmethod
    def _free_backup_name(path: Path) -> Path:
        """A new `CLAUDE.md.bak` next to the file (`.bak.2`, ... when one is already there: it is not the setup's)."""
        candidate, number = path.with_name(path.name + ".bak"), 1
        while candidate.exists():
            number += 1
            candidate = path.with_name(f"{path.name}.bak.{number}")
        return candidate

    def _take_block(self, path: Path, change: Change) -> None:
        state = self.ledger.blocks.get(str(path), {})
        backup = Path(state["backup"]) if state.get("backup") else None
        remaining = ManagedBlock(path).without_block(state.get("wrapped") or "")
        if (state.get("digest") is None and remaining is None and backup is not None and backup.is_file()
                and path.is_file() and path.read_bytes() == backup.read_bytes()):
            # A move to .bak a killed run did not finish: the file is still the person's, the .bak only a copy.
            self.journal.remove(backup)
            self.ledger.blocks.pop(str(path), None)
            return
        # Nothing of the person's would be overwritten: the file holds only the setup's block, is empty, or is gone.
        nothing_else = (not ManagedBlock.without_tool_blocks(remaining).strip()) if remaining is not None else (
            not path.is_file() or not path.read_text(encoding="utf-8").strip())
        if backup is not None and backup.is_file() and nothing_else:
            # The file holds only the setup's rules and other tools' blocks: the person's own file comes back from
            # .bak, with those blocks as the tools keep them now. The .bak is brought up to date first and then
            # becomes the file in one step, so a killed run leaves either the .bak or the restored file.
            self.changes.append(Change(ChangeKind.RESTORED, f"твой прежний {path.name} возвращен из {backup}"))
            try:
                saved = backup.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                saved = ""  # not text the setup can edit: it comes back as it was
            tools = ManagedBlock.tool_blocks(remaining or "")
            if saved and (tools or ManagedBlock.tool_blocks(saved)):
                current = ManagedBlock.with_tool_blocks(saved, tools, only=True)
                if current != saved:
                    self.journal.write_text(backup, current)
            self.journal.move(backup, path)
            self.ledger.blocks.pop(str(path), None)
            return
        if backup is not None and backup.is_file():
            self.warnings.append(f"В {path} после сетапа появился другой текст, поэтому прежний файл не возвращен "
                                 f"поверх него: он лежит в {backup}")
        if remaining is not None:
            if state.get("created") and not remaining.strip():
                self.changes.append(Change(ChangeKind.REMOVED, f"удален файл, созданный сетапом: {path}"))
                self.journal.remove(path)
            else:
                self._write_text(path, remaining, change)
        self.ledger.blocks.pop(str(path), None)

    def _write_text(self, path: Path, text: str, change: Change) -> None:
        self.changes.append(change)
        if change.kind is not ChangeKind.REMOVED:
            # What the write adds is on record before the file changes; what a removal takes off the record leaves
            # it only after (the ledger is saved at the end), so a killed uninstall still knows what to remove.
            self.journal.save()
        if path.is_file():
            self.backups.save(path, self.layout.home)
        self.journal.write_text(path, text)

    # ---- settings and hooks --------------------------------------------------------------------------------------

    def _hook_entries(self, profile: Profile, stack: LayerStack, agent: str) -> list[HookEntry]:
        directory = (self.layout.claude_dir if agent == "claude" else self.layout.codex_dir) / "hooks"
        python = self.hook_python.as_posix()
        return [HookEntry(hook.event, hook.matcher, f'"{python}" -I -S "{(directory / hook.script).as_posix()}"', hook.timeout)
                for _layer, hook in stack.hooks(profile.agents) if hook.agent == agent]

    @staticmethod
    def _script_paths(entries: list[HookEntry]) -> list[str]:
        """The script each hook runs: a hook installed by hand with another Python runs the same script."""
        return [entry.command.rsplit('"', 2)[-2] for entry in entries]

    def _replace_hooks(self, table: HookTable, agent: str, previous: list[dict], entries: list[HookEntry],
                       superseded: list[str] = ()) -> None:
        table.remove([HookEntry.from_dict(item) for item in previous])
        replaced = self.ledger.replaced_hooks.setdefault(agent, [])
        scripts = self._script_paths(entries) + [f"/{name}" for name in superseded]
        # A hook of the person's that no layer replaces any more (its layer was turned off) comes back.
        still = [item for item in replaced
                 if any(str(item["hook"].get("command", "")).replace("\\", "/").rstrip().rstrip("\"'").endswith(script)
                        for script in scripts)]
        table.restore([item for item in replaced if item not in still])
        replaced[:] = still
        for item in table.remove_scripts(scripts):
            if item not in replaced:
                replaced.append(item)
        table.add(entries)

    def _claude_settings(self, profile: Profile, stack: LayerStack) -> None:
        document = JsonDocument(self.layout.claude_dir / "settings.json")
        entries = self._hook_entries(profile, stack, "claude")
        self._replace_hooks(HookTable(document), "claude", self.ledger.claude_hooks, entries, stack.superseded())
        self.ledger.claude_hooks = [entry.as_dict() for entry in entries]
        desired = stack.settings("claude")
        if profile.permission_mode == "auto":
            desired.setdefault("permissions", {})["defaultMode"] = "auto"
        SettingKeys(document, self.ledger.settings.setdefault("claude", {})).apply(desired)
        self._save_json(document, "настройки Claude Code", ChangeKind.UPDATED)

    def _remove_claude_settings(self) -> None:
        path = self.layout.claude_dir / "settings.json"
        if not path.is_file() or not (self.ledger.claude_hooks or self.ledger.settings.get("claude")):
            return
        document = JsonDocument(path)
        table = HookTable(document)
        table.remove([HookEntry.from_dict(item) for item in self.ledger.claude_hooks])
        table.restore(self.ledger.replaced_hooks.pop("claude", []))
        SettingKeys(document, self.ledger.settings.setdefault("claude", {})).remove_all()
        self.ledger.claude_hooks = []
        self.ledger.settings.pop("claude", None)
        self._save_json(document, "настройки сетапа убраны из Claude Code", ChangeKind.REMOVED)

    def _codex_hooks(self, profile: Profile, stack: LayerStack) -> None:
        entries = self._hook_entries(profile, stack, "codex") if profile.uses("codex") else []
        if not entries and not self.ledger.codex_hooks:
            return
        document = JsonDocument(self.layout.codex_dir / "hooks.json")
        table = HookTable(document)
        if entries:
            self._replace_hooks(table, "codex", self.ledger.codex_hooks, entries, stack.superseded())
        else:
            table.remove([HookEntry.from_dict(item) for item in self.ledger.codex_hooks])
            table.restore(self.ledger.replaced_hooks.pop("codex", []))
        self.ledger.codex_hooks = [entry.as_dict() for entry in entries]
        if self._save_json(document, "хуки Codex", ChangeKind.UPDATED) and entries:
            self.warnings.append("Codex спросит подтверждение для новых хуков при первом запуске: это его защита, так и задумано")

    def _save_json(self, document: JsonDocument, label: str, kind: ChangeKind) -> bool:
        if not document.changed:
            return False
        self._write_text(document.path, document.text(), Change(kind, f"{label}: {document.path}"))
        return True

    # ---- MCP -----------------------------------------------------------------------------------------------------

    def _apply_mcp(self, profile: Profile, github: bool, keep: set[str] = frozenset(), only: set[str] | None = None,
                   without: set[str] = frozenset()) -> None:
        """Brings the setup's servers in line. `only`: look after these names and keep the rest of the setup's
        servers as they are; `without`: leave these out of the list; `keep`: never remove these here."""
        github_binary = self.toolchain.github_mcp_server(self.journal) if github else None
        servers = McpCatalog().desired(self.environment, profile.optional_mcp, github, self.hook_python,
                                       github_binary, self.layout.data_dir / "mcp")
        if only is not None:
            keep = {server.name for server in servers if server.name not in only}
            servers = [server for server in servers if server.name in only]
        servers = [server for server in servers if server.name not in without]
        for agent in ("claude", "codex"):
            installer = McpInstaller(agent, self.environment, self.runner, self.ledger, self.prompter, self.journal, self.backups)
            try:
                if profile.uses(agent):
                    installer.apply(servers, keep)
                elif self.ledger.mcp.get(agent) and self.environment.has(agent):
                    installer.remove_all()
            finally:
                # Recorded as they happen: a server added before a later failure is still in the report.
                self.changes += installer.changes

    # ---- uninstall -----------------------------------------------------------------------------------------------

    def uninstall(self) -> None:
        written = {*self.ledger.files, *self.ledger.pending, *self.ledger.blocks,
                   *(state.get("backup") or "" for state in self.ledger.blocks.values()),
                   str(self.layout.claude_dir / "settings.json"), str(self.layout.codex_dir / "hooks.json"),
                   str(self.layout.codex_dir / "config.toml")} - {""}
        self._uninstall()
        for name in sorted(written):
            # A write a killed run left half done: the whole file never replaced the target (or the file a link
            # in its place points to).
            for target in {Path(name), Path(name).resolve()}:
                self.journal.remove(target.with_name(target.name + ".part"))

    def _uninstall(self) -> None:
        for agent in ("claude", "codex"):
            if self.ledger.mcp.get(agent) and self.environment.has(agent):
                McpInstaller(agent, self.environment, self.runner, self.ledger, self.prompter).remove_all()
        if (self.ledger.plugins or self.ledger.marketplaces) and self.environment.has("claude"):
            plugins = PluginInstaller(self.environment, self.runner, self.ledger)
            plugins.remove_all()
            self.warnings += plugins.warnings
        self._remove_claude_settings()
        if self.ledger.codex_hooks:
            document = JsonDocument(self.layout.codex_dir / "hooks.json")
            table = HookTable(document)
            table.remove([HookEntry.from_dict(item) for item in self.ledger.codex_hooks])
            table.restore(self.ledger.replaced_hooks.pop("codex", []))
            self.ledger.codex_hooks = []
            self._save_json(document, "хуки сетапа убраны из Codex", ChangeKind.REMOVED)
        for name in list(self.ledger.blocks):
            self._take_block(Path(name), Change(ChangeKind.REMOVED, f"правила сетапа убраны из {name}"))
        self.writer.remove_unowned(set())
        self.changes += self.writer.changes
        for name in reversed(self.ledger.created_paths):
            path = Path(name)
            self.changes.append(Change(ChangeKind.REMOVED, f"удалено созданное сетапом: {path}"))
            self.journal.remove(path)
        self.ledger.created_paths = []

    # ---- status --------------------------------------------------------------------------------------------------

    def drift(self) -> list[str]:
        """Setup files, rules blocks, hooks and settings keys edited or deleted since the last run."""
        found = []
        for name, recorded in sorted(self.ledger.files.items()):
            path = Path(name)
            if not path.is_file():
                found.append(f"удален: {path}")
            elif digest(path.read_bytes()) != recorded:
                found.append(f"изменен вручную: {path}")
        for name, state in sorted(self.ledger.blocks.items()):
            content = ManagedBlock(Path(name)).content()
            if content is None:
                found.append(f"блок правил удален: {name}")
            elif state.get("digest") is not None and digest(content.encode()) != state["digest"]:
                found.append(f"блок правил изменен вручную: {name}")
        for path, hooks, keys in ((self.layout.claude_dir / "settings.json", self.ledger.claude_hooks,
                                   self.ledger.settings.get("claude")),
                                  (self.layout.codex_dir / "hooks.json", self.ledger.codex_hooks, None)):
            if not (hooks or keys):
                continue
            try:
                document = JsonDocument(path)
                missing = HookTable(document).missing([HookEntry.from_dict(item) for item in hooks])
                changed = SettingKeys(document, json.loads(json.dumps(keys))).drift() if keys else []
            except (ValueError, OSError, AttributeError, TypeError):
                found.append(f"не читается: {path}")
                continue
            for entry in missing:
                found.append(f"хук удален или изменен вручную: {entry.event} {self._script_paths([entry])[0]} в {path}")
            for key in changed:
                found.append(f"настройка изменена вручную: {key} в {path}")
        return found
