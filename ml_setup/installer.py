"""Bringing the machine in line with the profile, and taking the setup back out."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import logging
import re
import shlex
from pathlib import Path

from .agent_folders import holds
from .browsers import DOWNLOAD as BROWSER_DOWNLOAD
from .browsers import LIBRARIES, browser_arguments, downloaded, lacks_libraries
from .i18n import tr
from .detect import Environment
from .files import Backups, FileWriter, ManagedBlock, ReplaceQuestion
from .layers import LayerError, LayerStack, Renderer
from .ledger import Journal, Ledger, digest
from .mcp import REPOSITORY as MCP_REPOSITORY
from .mcp import McpCatalog, McpInstaller
from .oslayout import OsLayout, quoted
from .plugins import MARKETPLACE, NATIVE_PLUGINS, PLAN_PANE, PluginInstaller
from .profile import MODES, Profile
from .prompter import Prompter
from .runner import DOWNLOAD, CommandError, CommandRunner
from .settings import HookEntry, HookTable, JsonDocument, SettingKeys, runs_script, script_of
from .shell_path import ShellPath
from .skill_listing import SkillListing
from .skills import ExternalSkills
from .statem import PYTHON_VERSION, StatemInstaller
from .changes import Change, ChangeKind
from .steps import SetupStopped, Status, Step, StepResult, StepRunner, cut, describe, is_change
from .toolchain import Toolchain, ToolchainError

log = logging.getLogger("ml_setup")

AGENT_TITLES = {"claude": "Claude Code", "codex": "Codex"}
LOGIN_HINTS = {"claude": "claude auth login", "codex": "codex login", "gh": "gh auth login"}
LOGIN_TITLES = {**AGENT_TITLES, "gh": "GitHub CLI"}
# Run after the report of the main part: the sign-ins, and the GitHub MCP server that needs the GitHub one.
LATE_STEPS = ("logins", "github_mcp")
NATIVE = MCP_REPOSITORY / "native"
MAIN_PUSH = re.compile(r"\b(?:main|master)\b")  # the ask patterns of a push to the main branch
PACKAGE_PARTS = ("layers", "native", "plugins", "mcp", "ml_setup")
NOT_PACKAGE = {"__pycache__", ".git", ".DS_Store"}  # change without a change of the layer (.git: a layer that is a repository)


def package_digest(stack: LayerStack | None = None) -> str:
    """One hash of everything an install reads: this package and every layer of the setup, also one kept outside it.
    Any change asks for an install before a switch. Without `stack`: this package alone."""
    layers = stack.layers if stack else []
    roots = sorted({MCP_REPOSITORY / part for part in PACKAGE_PARTS} | {layer.root.resolve() for layer in layers})
    hasher = hashlib.sha256()
    for root in roots:
        for path in sorted(root.rglob("*")):
            if NOT_PACKAGE.isdisjoint(path.relative_to(root).parts) and path.is_file():
                hasher.update(path.as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return hasher.hexdigest()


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
    return "; ".join([*(f"{agent}: {' '.join(names)}" for agent, names in agents.items()),
                      *(change for change in changes if not MCP_CHANGE.match(change))])


# The steps' titles by key, in the code's language: a stopped run keeps the key and is named in the language of
# the run that continues it.
STEP_TITLES = {
    "programs": "Программы",
    "gh": "GitHub CLI",
    "hook_python": "Python для хуков",
    "files": "Файлы, хуки и скиллы",
    "rules": "Правила",
    "settings": "Настройки агентов",
    "skills": "Редкие скиллы",
    "statem": "StateM",
    "mcp": "MCP-серверы",
    "plugins": "Плагины Claude",
    "shell_path": "Команды в новом терминале",
    "layer_commands": "Команды слоев",
    "logins": "Входы",
    "github_mcp": "GitHub MCP",
}

class Installer:
    def __init__(self, environment: Environment, runner: CommandRunner, prompter: Prompter, ledger: Ledger):
        self.environment, self.runner, self.prompter, self.ledger = environment, runner, prompter, ledger
        self.layout: OsLayout = environment.layout
        self.toolchain = Toolchain(environment, runner, prompter)
        self.backups = Backups(self.layout.config_dir / "backups", dry_run=runner.dry_run)
        self.journal = Journal(ledger, self.layout.config_dir, runner.dry_run)
        self.toolchain.journal = self.journal
        self.writer = FileWriter(ledger, prompter, self.backups, self.layout.home, runner.dry_run, self.journal)
        self.question = ReplaceQuestion(prompter)
        self.changes: list[str] = []
        self.warnings: list[str] = []
        self._command_failures: list[str] = []  # the warnings of the last attempt at the layer commands
        self._mcp_failures: list[str] = []  # the same for the MCP step
        self._layer_servers: list[dict] = []  # MCP servers of the layers (LayerStack.mcp_servers)
        self._skill_failures: list[str] = []  # and for the skills of other repositories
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

    def _step(self, key: str, action, **options) -> Step:
        def run() -> StepResult:
            try:
                return action()
            finally:
                # On disk after every step: a run killed later (a closed terminal) still knows what it did.
                self.journal.save()

        return Step(key, tr(STEP_TITLES[key]), run, begin=self._mark, progress=self._progress, **options)

    def _short(self, text: str) -> str:
        """The text with the home folder as ~; a Change keeps its kind."""
        short = text.replace(str(self.layout.home), "~")
        return text.reworded(short) if isinstance(text, Change) else short

    def _result(self, changes: list[str], unchanged: str, summary: str = "") -> StepResult:
        changes = [self._short(change) for change in changes]
        return StepResult.from_changes(changes, unchanged, summary or compact(changes))

    def logged_in(self, tool: str) -> bool:
        return self.environment.gh_logged_in if tool == "gh" else getattr(self.environment, tool).logged_in

    # ---- install -------------------------------------------------------------------------------------------------

    def steps(self, profile: Profile, stack: LayerStack) -> list[Step]:
        """The setup in order. Programs first: the rest calls them; logins last: nothing before them needs one."""
        steps = [self._step("programs", lambda: self._step_programs(profile), kind="programs",
                      hint=tr("поставь недостающую программу сам (или открой новый терминал) и запусти setup снова"))]
        if profile.github_mcp:
            steps.append(self._step("gh", self._step_gh, optional=True, kind="programs",
                              hint=tr("поставь GitHub CLI (https://cli.github.com) и запусти setup снова")))
        steps += [
            self._step("hook_python", self._step_hook_python, kind="programs"),
            # Before the files: some of them are for StateM only.
            self._step("statem", self._step_statem, optional=not profile.needs_statem, kind="programs", **({} if profile.needs_statem else
                       {"hint": tr("StateM нужен только режиму classic: проверь сеть и запусти setup снова или сними этот шаг")})),
            self._step("files", lambda: self._step_files(profile, stack)),
            self._step("rules", lambda: self._step_rules(profile, stack)),
            self._step("settings", lambda: self._step_settings(profile, stack),
                 hint=tr("исправь или убери файл из сообщения и запусти setup снова")),
            *([self._step("skills", lambda: self._step_skills(profile, stack))] if profile.uses("claude") else []),
            self._step("mcp", lambda: self._step_mcp(profile), kind="mcp"),
            self._step("plugins", lambda: self._step_plugins(profile), optional=profile.uses("claude"),
                       kind="plugins"),
            self._step("shell_path", lambda: self._step_shell_path(profile)),
            *([self._step("layer_commands", lambda: self._step_layer_commands(profile, stack), optional=True,
                          hint=tr("запусти setup снова: команды слоя повторяются при каждой установке"))]
              if stack.commands(profile.agents) else []),
            self._step("logins", lambda: self._step_logins(profile), optional=True, kind="logins",
                       hint=tr("войди позже: ") + ", ".join(LOGIN_HINTS[tool] for tool in self.pending_logins(profile))),
            self._step("github_mcp", lambda: self._step_github_mcp(profile), optional=True, kind="mcp"),
        ]
        return steps

    def install(self, profile: Profile, stack: LayerStack, ask: bool = False,
                between=None, package: str | None = None) -> list[tuple[Step, StepResult]]:
        """Runs every step; raises SetupStopped when one fails and is not skipped. `ask`: a person answers failure
        questions; without one an optional step that fails is skipped, a required one stops the setup, and no
        sign-in starts unasked. `between(results)` runs after the main part, before the sign-ins (the report of
        the main part). `package`: package_digest from when the layers were read, "" when it had changed by then."""
        self._package = package_digest(stack) if package is None else package
        self._renderer = stack.renderer(profile.template_vars(), profile.layer_answers)
        self._layer_servers = stack.mcp_servers(self._renderer)
        self._ask = ask
        if not self.runner.dry_run:
            self.ledger.package = ""  # until this install has gone through: a stopped one leaves no package behind
        steps = self.steps(profile, stack)
        main = [step for step in steps if step.key not in LATE_STEPS]
        late = [step for step in steps if step.key in LATE_STEPS]
        runner = StepRunner(self.prompter, ask, set(profile.skipped_steps))
        try:
            results = runner.run_all(main)
        except SetupStopped as stop:
            stop.results += [(step, StepResult(Status.NOT_RUN)) for step in late]
            raise
        if between is not None and "logins" not in profile.skipped_steps and self.pending_logins(profile):
            between(results)
        try:
            results = results + runner.run_all(late)
        except SetupStopped as stop:
            stop.results = results + stop.results
            raise
        if not self.runner.dry_run:
            # The steps read their files at different times, and a sign-in waits for the person: a package updated
            # meanwhile is not the one these files came from.
            if package_digest(stack) == self._package:
                self.ledger.package = self._package
            else:
                self.warnings.append(tr("Пакет сетапа обновился во время установки, файлы могли остаться от прежней версии: "
                                        "запусти setup снова. До этого mode режим не переключит"))
            self.ledger.pending_modes.clear()
        return results

    def _installing(self, action) -> list[str]:
        """Runs `action`; every program that appeared meanwhile is a change, also when `action` fails later."""
        before = set(self.environment.tools)
        try:
            action()
        finally:
            self.changes += [Change(ChangeKind.ADDED, tr("поставлен {tool}", tool=tool)) for tool in sorted(set(self.environment.tools) - before)]
        return self._progress()

    def _step_programs(self, profile: Profile) -> StepResult:
        def ensure() -> None:
            self.toolchain.ensure("git")
            node_before = self.toolchain.node_version()
            node_warning = self.toolchain.ensure_node()
            node_after = self.toolchain.node_version()
            if node_before is not None and node_after is not None and node_after != node_before:
                self.changes.append(Change(ChangeKind.UPDATED, tr("Node.js обновлен до {major}.{minor}", major=node_after[0], minor=node_after[1])))
            if node_warning and node_warning not in self.warnings:
                self.warnings.append(node_warning)
            for agent in profile.agents:
                self.toolchain.ensure(agent)
            sandbox = self.toolchain.ensure_sandbox() if self.layout.is_linux else None
            if sandbox and sandbox not in self.warnings:
                self.warnings.append(sandbox)
            if not self.environment.has("uv"):
                raise ToolchainError(tr("uv не найден: запускай визард через setup.sh / setup.ps1, они его ставят"))

        changes = self._installing(ensure)
        return self._result(changes, tr("все уже стояли"))

    def _step_gh(self) -> StepResult:
        return self._result(self._installing(lambda: self.toolchain.ensure("gh")), tr("уже стоит"))

    def _step_hook_python(self) -> StepResult:
        return self._result(self._changes_during(self._hook_venv), tr("уже есть"), tr("создан"))

    def _step_files(self, profile: Profile, stack: LayerStack) -> StepResult:
        def write() -> None:
            contents = stack.files(self.layout, self._renderer, profile.agents, self._statem_there(profile))
            if profile.uses("codex") and profile.codex_mode != "classic":
                contents[self._policy_path()] = self._policy(profile.codex_mode)
            external = ExternalSkills(self.layout, self.runner, self.ledger, self._tool("git"), journal=self.journal)
            contents.update(external.contents(profile.agents))
            self.warnings = [warning for warning in self.warnings if warning not in self._skill_failures]
            self._skill_failures = [tr("Скилл {name} не скачан, следующий запуск setup повторит: {reason}", name=name, reason=describe(error))
                                    for name, error in external.unreachable.items()]
            self.warnings += self._skill_failures
            wrapper = self.layout.data_dir / "mcp" / "github_mcp.py"
            contents[wrapper] = (MCP_REPOSITORY / "mcp" / "github_mcp.py").read_bytes()
            # The hooks answer in the setup's language: they read it here, as they cannot import the wizard.
            hook_config = {**stack.hook_config(self._renderer), "language": profile.language}
            if hook_config:
                contents[self.layout.config_dir / "hooks.json"] = (json.dumps(hook_config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            for path, data in sorted(contents.items()):
                self.writer.write(path, data, executable=path.suffix == ".py" and path.parent.name == "hooks")
            statem_wrappers = {self.layout.bin_dir / "statem", self.layout.bin_dir / "statem.cmd"}
            self.writer.remove_unowned(set(contents) | statem_wrappers | external.installed())
            self._file_count = len(contents)

        self._file_count = 0
        changes = self._changes_during(write)
        return self._result(changes, tr("{file_count} на месте, без изменений", file_count=self._file_count),
                            tr("изменено {changed}, без изменений {unchanged}", changed=sum(map(is_change, changes)),
                               unchanged=max(self._file_count - sum(map(is_change, changes)), 0)))

    def _claude_rules(self, profile: Profile, stack: LayerStack) -> str:
        return self.layout.runnable(stack.rules_text(self._renderer, "claude", profile.mode))

    def _step_rules(self, profile: Profile, stack: LayerStack) -> StepResult:
        rules = {"claude": self._claude_rules(profile, stack),
                 "codex": self.layout.runnable(stack.rules_text(self._renderer, "codex", profile.codex_mode))}
        return self._result(self._changes_during(lambda: self._blocks(profile, rules)), tr("уже актуальны"))

    def _step_settings(self, profile: Profile, stack: LayerStack) -> StepResult:
        def apply() -> None:
            if profile.uses("claude"):
                self._claude_settings(profile, stack)
            else:
                self._remove_claude_settings()
            self._codex_hooks(profile, stack)

        return self._result(self._changes_during(apply), tr("уже актуальны"))

    def _step_skills(self, profile: Profile, stack: LayerStack) -> StepResult:
        """Skills not called for SkillListing.DAYS days are listed by name only; called again, they get their
        description back. The person's own skillOverrides and the setup's own skills stay as they are."""
        listing = SkillListing(self.layout.claude_dir, self.layout.claude_json)
        if profile.compact_skills and not listing.available():
            return StepResult(Status.UNCHANGED, tr("счетчики вызовов Claude Code не читаются, скиллы не тронуты"))
        rare = listing.rare() if profile.compact_skills else []
        skills = self.layout.claude_dir / "skills"
        kept = frozenset(destination.parent.name for layer in stack.layers
                         for _source, destination in layer.expand_files(self.layout, profile.agents, stack.language, self._statem_there(profile))
                         if destination.name == "SKILL.md" and destination.parent.parent == skills)
        # A layer's own skillOverrides come with the settings step, also in a dry run that does not write them.
        kept |= frozenset((stack.settings("claude").get("skillOverrides") or {}))
        # Read last, right before the merge: a hand edit made meanwhile is not written over.
        document = JsonDocument(self.layout.claude_dir / "settings.json")
        record = self.ledger.settings.setdefault("claude_skills", {})
        keys = SettingKeys(document, record)
        current = document.data.get("skillOverrides")
        # The setup's own: it set the value and the value is still there (a person's `off` over it is theirs).
        ours = {path.split(".", 1)[1] for path, entry in record.get("set", {}).items()
                if isinstance(current, dict) and current.get(path.split(".", 1)[1]) == entry.get("value")}
        before = {path.split(".", 1)[1] for path in record.get("set", {})}
        desired = SkillListing.overrides(rare, current, ours, kept)
        held = json.loads(json.dumps(record.get("set", {})))
        keys.apply(desired)
        after = {path.split(".", 1)[1] for path in record["set"]}
        # Until settings.json is written the setup keeps owning what it gives back: a run stopped in between finds
        # its name-only still on record and removes it the next time.
        released = {path: entry for path, entry in held.items() if path not in record["set"]}
        record["set"].update(released)
        changes = self._changes_during(
            lambda: self._save_json(document, tr("настройки Claude Code"), ChangeKind.UPDATED))
        for path in released:
            record["set"].pop(path, None)
        summary = tr("свернуто до имени: {collapsed}, возвращено описание: {restored}",
                     collapsed=len(after - before), restored=len(before - after))
        return self._result(changes, tr("без изменений ({count} свернуто)", count=len(after)),
                            summary if changes else "")

    def _step_statem(self) -> StepResult:
        return self._result(self._changes_during(self._install_statem), tr("уже стоит"))

    @property
    def has_statem(self) -> bool:
        return StatemInstaller.wrapper(self.layout).is_file()

    def _statem_there(self, profile: Profile) -> bool:
        """Whether StateM is on the machine after its step; a dry run counts on the step it only plans."""
        return self.has_statem or (self.runner.dry_run and not profile.skips_statem)

    def _write_statem_files(self, profile: Profile, stack: LayerStack) -> None:
        """The files for StateM only, and its parts of shared ones, which an install without it left out. What the person
        edited stays, also a file they kept, which is on no record: a mode switch changes the mode only."""
        everything, others = (stack.files(self.layout, self._renderer, profile.agents, statem) for statem in (True, False))
        for path in sorted(path for path, data in everything.items() if data != others.get(path)):
            if not path.exists() or str(path) in self.ledger.pending or self.ledger.owns_unchanged(path):
                self.writer.write(path, everything[path])

    def _install_statem(self) -> None:
        statem = StatemInstaller(self.layout, self.runner, self.ledger, self._tool("uv"), self._tool("git"), self.journal)
        try:
            statem.apply(self.writer)
        finally:
            self.changes += statem.changes

    def prepare_classic(self, profile: Profile) -> None:
        """What a switch to classic cannot do without, before anything of the old mode changes: the StateM of this
        version, and a new terminal that finds it. Where both are there, nothing is downloaded or changed."""
        if not StatemInstaller.works(self.layout, self.runner):
            self.prompter.show(tr("Ставлю {tool}…", tool="StateM"))
        try:
            self._install_statem()
        except (CommandError, OSError) as error:
            raise ToolchainError(tr("режим не переключен: classic работает через StateM, а он не поставлен: {error}", error=describe(error))) from error
        self._step_shell_path(profile)

    def _github_names(self) -> set[str]:
        return {entry["name"] for entry in McpCatalog().entries if entry["choice"] == "github"}

    def _step_mcp(self, profile: Profile) -> StepResult:
        # GitHub MCP is its own step after the logins, which also removes it; here it is only kept.
        github = self._github_names()

        def connect() -> None:
            self._apply_mcp(profile, github=False, without=github, keep=github)
            self._playwright_browser(profile)
        changes = self._changes_during(connect)
        return self._result(changes, tr("уже подключены"), mcp_summary(changes))

    def _playwright_browser(self, profile: Profile) -> None:
        """A browser for the playwright server on a machine without one. Asked of Playwright on every run: its next version
        wants another build, and one that is there is not downloaded again. The rest of the setup goes on without it. After the
        servers: a playwright of the person's own needs no browser of ours."""
        entry = next((entry for entry in McpCatalog(self._layer_servers).entries if entry.get("browser")), None)
        if (entry is None or browser_arguments(self.layout) is not None
                or not any(entry["name"] in self.ledger.mcp.get(agent, []) for agent in ("claude", "codex") if profile.uses(agent))):
            return
        self.prompter.show(tr("Браузера на основе Chromium нет, скачиваю его для playwright…"))
        before, packages = downloaded(self.layout), self.toolchain.packages
        ways = [(BROWSER_DOWNLOAD, False)]
        if (self.layout.is_linux and packages.manager == "apt-get" and packages.allowed
                and (not before or lacks_libraries(self.layout, self.runner))):
            # Playwright knows the libraries of Debian and Ubuntu only, puts them in before the browser and asks for the
            # administrator itself: a run cut short there leaves no browser, so the next one does it all again.
            ways.insert(0, (LIBRARIES, True))
        if not self.runner.dry_run:
            self.layout.data_dir.mkdir(parents=True, exist_ok=True)
        for command, interactive in ways:  # without the administrator the browser comes alone: the libraries may be there
            try:
                # Not in the folder the setup was started from: npx takes the registry of the nearest package.json above.
                self.runner.run([self.environment.tools.get("npx") or "npx", *command[1:]], cwd=self.layout.data_dir, interactive=interactive)
                break
            except (CommandError, OSError) as error:
                failed = error
        else:
            warning = tr("Браузер для playwright не готов, страницы не откроются: {error}. Поставь Chrome и запусти setup снова, "
                         "или сними playwright в разделе «MCP-серверы»", error=describe(failed))
            self._mcp_failures.append(warning)  # a retry of the step takes it back
            self.warnings.append(warning)
        if downloaded(self.layout) != before:
            self.changes.append(Change(ChangeKind.ADDED, tr("скачан Chromium для playwright")))

    def _step_github_mcp(self, profile: Profile) -> StepResult:
        github = self._github_names()
        if not profile.github_mcp:
            changes = self._changes_during(lambda: self._apply_mcp(profile, github=False, only=github))
            return self._result(changes, tr("не выбран"), mcp_summary(changes))
        if not self.environment.has("gh"):
            return StepResult(Status.SKIPPED_BY_CHOICE, tr("нет GitHub CLI"),
                              hint=tr("поставь GitHub CLI (https://cli.github.com) и запусти setup снова: GitHub MCP подключится"))
        # A dry run with a person plans the sign-in the real run would offer them at the end.
        if not self.environment.gh_logged_in and not (self.runner.dry_run and self._ask):
            return StepResult(Status.SKIPPED_BY_CHOICE, tr("ждет входа в GitHub"),
                              hint=tr("войди в GitHub ({gh}) и запусти setup снова: GitHub MCP подключится", gh=LOGIN_HINTS['gh']))
        changes = self._changes_during(lambda: self._apply_mcp(profile, github=True, only=github))
        return self._result(changes, tr("уже подключен"), mcp_summary(changes))

    def _step_plugins(self, profile: Profile) -> StepResult:
        plugins = PluginInstaller(self.environment, self.runner, self.ledger, self.journal, native=profile.mode != "classic")
        if not profile.uses("claude") and not ((self.ledger.plugins or self.ledger.marketplaces) and self.environment.has("claude")):
            return StepResult(Status.UNCHANGED, tr("Claude Code не выбран"))
        try:
            if profile.uses("claude"):
                plugins.apply()
            else:
                plugins.remove_all()
                self._remove_claude_settings()  # the settings step kept the values of the plugins removed only now
        finally:
            self.changes += plugins.changes
            self.warnings += [warning for warning in plugins.warnings if warning not in self.warnings]
        return self._result(self._progress(), tr("уже стоят"))

    def _step_shell_path(self, profile: Profile) -> StepResult:
        shell = ShellPath(self.environment, self.runner, self.ledger, self.journal)
        try:
            unchanged = shell.apply(["git", "node", "npx", "uv", *(["statem"] if self._statem_there(profile) else []), *profile.agents,
                                     *(["gh"] if profile.github_mcp else [])])
        finally:
            self.changes += shell.changes
            self.warnings += [warning for warning in shell.warnings if warning not in self.warnings]
        return self._result(self._progress(), unchanged)

    def _step_layer_commands(self, profile: Profile, stack: LayerStack) -> StepResult:
        """Each layer's commands in order; all run even when one fails, and the failures fail the step."""
        before, setup = package_digest(stack), package_digest()
        try:
            return self._run_layer_commands(profile, stack)
        finally:
            # A command may write into its layer's folder: that is this install at work, not an update.
            if before == self._package and package_digest() == setup:
                self._package = package_digest(stack)

    def _run_layer_commands(self, profile: Profile, stack: LayerStack) -> StepResult:
        done, failures = [], []
        # A retry runs every command again: what the attempt before said no longer holds.
        self.warnings = [warning for warning in self.warnings if warning not in self._command_failures]
        self._command_failures = []
        special = {"layer", "agents"}
        for layer, command in stack.commands(profile.agents):
            renderer = Renderer({**self._renderer.values, "layer": layer.root.as_posix(),
                                 "agents": ",".join(profile.agents)}, self._renderer.lists - special)
            try:
                argv = [renderer.render(word, f"{layer.name} command {command.title}") for word in command.run]
                if argv[0] == "python":
                    argv[0] = str(self.hook_python)
                self.runner.run(argv, timeout=command.timeout, ok=command.ok)
                done.append(command.title)
            except (CommandError, LayerError) as error:
                log.info("layer command %s failed: %s", command.title, error)
                failures.append(command.title)
                # The step's line keeps about 300 characters: each command's reason is a note of its own.
                reason = cut(" ".join((getattr(error, "reason", "") or str(error)).split()))
                failure = tr("Команда слоя «{title}» не удалась: {reason}", title=command.title, reason=reason)
                self.prompter.show(f"  ! {failure}")  # before the question what to do with the step
                self._command_failures.append(failure)
                self.warnings.append(failure)
        if failures:
            raise CommandError(tr("не удались: {failures}", failures=", ".join(failures)))
        return StepResult(Status.DONE, ", ".join(done))

    def pending_logins(self, profile: Profile) -> list[str]:
        pending = [agent for agent in profile.agents if not self.logged_in(agent)]
        if profile.github_mcp and self.environment.has("gh") and not self.logged_in("gh"):
            pending.append("gh")
        return pending

    def _step_logins(self, profile: Profile) -> StepResult:
        pending = self.pending_logins(profile)
        if not pending:
            return StepResult(Status.UNCHANGED, tr("все входы уже выполнены"))
        # Every sign-in is offered in turn; one that fails does not cancel the others. The failures then fail the
        # step (retry, skip or stop), and a retry offers only the sign-ins still missing.
        outcomes, later, failures = [], [], []
        for tool in pending:
            title = LOGIN_TITLES[tool]
            try:
                if self.prompter.choose(f"login:{tool}", tr("{title}: вход не выполнен. Войти сейчас? Откроется браузер; Ctrl+C — пропустить вход", title=title), [("login", tr("Войти сейчас")), ("later", tr("Позже"))],
                                        "login" if self._ask else "later") == "login":
                    self._login(tool, title)
            except KeyboardInterrupt:
                log.info("login %s: skipped with Ctrl+C at the question", tool)
                self.prompter.show(tr("\n{title}: вход пропущен.", title=title))
            except ToolchainError as error:
                failures.append(f"{tool}: {error}")
            done = self.logged_in(tool)
            outcomes.append(f"{tool} {'✔' if done else '↷'}")
            if not done:
                later.append(LOGIN_HINTS[tool])
        if failures:
            raise ToolchainError("; ".join(failures))
        status = Status.DONE if not later else Status.SKIPPED_BY_CHOICE
        return StepResult(status, "  ".join(outcomes), hint=tr("войди позже: ") + ", ".join(later) if later else "")

    def _login(self, tool: str, title: str) -> None:
        """A sign-in cancelled with Ctrl+C is skipped; one that failed fails the step (retry, skip or stop)."""
        try:
            self.toolchain.login(tool)
        except KeyboardInterrupt:
            log.warning("login %s: cancelled", tool)
            self.prompter.show(tr("\n{title}: вход пропущен, продолжаю.", title=title))

    def _hook_venv(self) -> None:
        if not self.hook_python.exists():
            if not self.layout.venv.exists():
                self.ledger.created(self.layout.venv)
                self.journal.save()  # on record before it exists: a killed run's venv is the setup's
            self.runner.run([self._tool("uv"), "venv", "--quiet", "--python", PYTHON_VERSION, str(self.layout.venv)], timeout=DOWNLOAD)
            self.changes.append(Change(ChangeKind.ADDED, tr("создан Python для хуков: {venv}", venv=self.layout.venv)))

    # ---- rules blocks --------------------------------------------------------------------------------------------

    def _blocks(self, profile: Profile, rules: dict[str, str]) -> None:
        targets = {"claude": self.layout.claude_dir / "CLAUDE.md", "codex": self.layout.codex_dir / "AGENTS.md"}
        for agent, path in targets.items():
            if profile.uses(agent):
                self._put_block(agent, path, rules[agent])
            elif str(path) in self.ledger.blocks:
                self._take_block(path, Change(ChangeKind.REMOVED, tr("правила сетапа убраны из {path}", path=path)))

    def _put_block(self, agent: str, path: Path, rules: str) -> None:
        block = ManagedBlock(path)
        state = self.ledger.blocks.get(str(path))
        current = block.content()
        # An edited block is asked about first, also when the person's text is about to move to .bak.
        if (state is not None and current is not None and state.get("digest") is not None
                and digest(current.encode()) != state["digest"] and current != rules.strip()):
            if not self.question.allows(f"rules:{agent}", tr("Блок правил сетапа в {path} (ты его правил)", path=path), current, rules.strip()):
                self.changes.append(Change(ChangeKind.KEPT, tr("блок правил оставлен с твоими правками: {path}", path=path)))
                return
        recorded = Path(state["backup"]) if state and state.get("backup") else None
        # A move to .bak that a killed run did not finish: the .bak is written and on record, the file not yet.
        unfinished = state is not None and recorded is not None and recorded.exists() and state.get("digest") is None
        if state is not None and current is None and path.is_file() and not unfinished:
            # The person removed the setup's block from a file the setup shares with them: asked, as before.
            if not self.question.allows(f"rules:{agent}", tr("Блок правил сетапа в {path} удален тобой; вернуть его", path=path), "", rules.strip()):
                self.changes.append(Change(ChangeKind.KEPT, tr("блок правил не возвращен: {path}", path=path)))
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
                self.changes.append(Change(ChangeKind.ADDED, tr("твои правила сохранены: {backup}", backup=backup)))
        text = ManagedBlock.with_tool_blocks(ManagedBlock.alone(rules), tools) if backup else block.merged(rules)
        # On record before the file is written (a created file stays the setup's). Only a move to .bak is marked
        # unfinished (digest None): an update killed midway must not be rebuilt from the .bak.
        self.ledger.blocks[str(path)] = {**state, "digest": None if backup else state.get("digest")}
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            self._write_text(path, text, Change(ChangeKind.UPDATED, tr("правила обновлены: {path}", path=path)))
        if backup is None and recorded is not None and recorded.exists() and self.continues_unfinished_run:
            backup = recorded  # the run that moved it did not get to its report: say it again
        if backup:
            if self.runner.dry_run:
                self.warnings.append(tr("Твой {name} будет сохранен в {backup}, а файл получит правила сетапа; вернуть его можно будет через "
                                        "setup uninstall", name=path.name, backup=self._short(str(backup))))
            else:
                self.warnings.append(tr("Твой прежний {name} сохранен в {backup}: правила сетапа заменили его. Вернуть: setup uninstall. "
                                        "Вручную: {command} (тогда следующий запуск setup снова заменит файл)",
                                        name=path.name, backup=self._short(str(backup)), command=self._restore_command(backup, path)))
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
            self.changes.append(Change(ChangeKind.RESTORED, tr("твой прежний {name} возвращен из {backup}", name=path.name, backup=backup)))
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
            self.warnings.append(tr("В {path} после сетапа появился другой текст, поэтому прежний файл не возвращен поверх него: он лежит в {backup}", path=path, backup=backup))
        if remaining is not None:
            if state.get("created") and not remaining.strip():
                self.changes.append(Change(ChangeKind.REMOVED, tr("удален файл, созданный сетапом: {path}", path=path)))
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
        # native and fast: the agent's own plan mode, task list and permissions replace the core hooks, except those
        # that name the mode; a layer's hooks (a search guard, a publish gate) have nothing in their place and stay.
        mode = profile.mode_of(agent)
        python = self.layout.codex_hook_python() if agent == "codex" else quoted(self.hook_python.as_posix())
        powershell = agent == "codex" and self.layout.is_windows  # Claude Code on Windows runs its hooks in Git Bash

        def command(script: str) -> str:
            return f"{python} -X utf8 -I -S {quoted((directory / script).as_posix(), powershell)}"

        return [HookEntry(hook.event, hook.matcher, command(hook.script), hook.timeout)
                for layer, hook in stack.hooks(profile.agents) if hook.agent == agent
                and mode in (hook.modes or (("classic",) if layer.name == "core" else MODES))]

    @staticmethod
    def script_paths(entries: list[HookEntry]) -> list[str]:
        """The script each hook runs: a hook installed by hand with another Python runs the same script."""
        return [script_of(entry.command) for entry in entries]

    def _replace_hooks(self, table: HookTable, agent: str, previous: list[dict], entries: list[HookEntry],
                       superseded: list[str] = (), kept: list[str] = ()) -> None:
        """`kept`: the scripts of hooks the setup does not register now whose hooks of the person stay replaced.
        The setup's hooks already in place are left where they are: another order of the table is no change."""
        before = [HookEntry.from_dict(item) for item in previous]
        settled = table.in_place([entry for entry in entries if entry in before])
        kept_commands = {(entry.event, entry.command) for entry in settled}  # `remove` goes by the command
        table.remove([entry for entry in before if (entry.event, entry.command) not in kept_commands])
        replaced = self.ledger.replaced_hooks.setdefault(agent, [])
        scripts = self.script_paths(entries) + list(kept) + [f"/{name}" for name in superseded]
        # A hook of the person's that no layer replaces any more (its layer was turned off) comes back.
        still = [item for item in replaced if runs_script(item["hook"], scripts, self.layout.home)]
        table.restore([item for item in replaced if item not in still])
        replaced[:] = still
        for item in table.remove_scripts(scripts, self.layout.home, keep=settled):
            if item not in replaced:
                replaced.append(item)
        table.add([entry for entry in entries if entry not in settled])

    def _claude_settings(self, profile: Profile, stack: LayerStack, keep_edits: bool = False) -> None:
        """Hooks and setting keys of Claude Code. `keep_edits`: a key the person changed by hand keeps their value
        (a mode switch changes the mode only)."""
        native = profile.mode != "classic"
        document = JsonDocument(self.layout.claude_dir / "settings.json")
        record = self.ledger.settings.setdefault("claude", {})
        before = copy.deepcopy((self.ledger.claude_hooks, self.ledger.replaced_hooks.get("claude", []), record))
        entries = self._hook_entries(profile, stack, "claude")
        # native registers no core hook of classic, and the person's hooks those replaced stay out too: they run the setup's
        # own scripts or ones a layer superseded (an old copy that breaks against today's modules). Uninstall brings
        # them back.
        classic = self._hook_entries(dataclasses.replace(profile, mode="classic"), stack, "claude") if native else []
        self._replace_hooks(HookTable(document), "claude", self.ledger.claude_hooks, entries, stack.superseded(),
                            self.script_paths(classic))
        desired = stack.settings("claude")
        if native:
            extra = json.loads((NATIVE / "settings.json").read_text(encoding="utf-8"))
            repos = self._direct_push_repos()
            if profile.mode == "fast":
                # Commits go to the main branch: the hook main_push.py says which of them may.
                extra["permissions"]["ask"] = [line for line in extra["permissions"]["ask"] if not MAIN_PUSH.search(line)]
                extra["autoMode"]["soft_deny"].remove(extra["directPush"]["rule"])
                extra["autoMode"]["hard_deny"] = ["$defaults", extra["directPush"]["fast"]]
            elif repos:
                # The ask patterns cannot name a repository; the auto mode rule can, so only it gets the exception.
                push = extra["directPush"]
                extra["autoMode"]["soft_deny"] = [
                    f"{line}. {push['exception'].format(repos=', '.join(repos))}" if line == push["rule"] else line
                    for line in extra["autoMode"]["soft_deny"]]
            auto_mode = document.data.get("autoMode") if isinstance(document.data.get("autoMode"), dict) else {}
            for key, lines in extra["autoMode"].items():
                own = auto_mode.get(key)
                if isinstance(own, list) and own and "$defaults" not in own \
                        and "$defaults" not in record.get("added", {}).get(f"autoMode.{key}", []):
                    # The person's own non-empty list without Anthropic's defaults is their choice: only the
                    # setup's lines join it. An empty list means the defaults, like no list.
                    extra["autoMode"][key] = [line for line in lines if line != "$defaults"]
            for section in ("permissions", "autoMode"):
                target = desired.setdefault(section, {})
                for key, lines in extra[section].items():
                    target[key] = [*target.get(key, []), *[line for line in lines if line not in target.get(key, [])]]
        if profile.permission_mode == "auto":
            desired.setdefault("permissions", {})["defaultMode"] = "auto"
        from_layers = desired.get("enabledPlugins", {})
        present = document.data.get("enabledPlugins")
        present = dict(present) if isinstance(present, dict) else {}
        plugins = {**from_layers, **present}
        # A mode switch leaves a plan pane that is on: the record cannot tell the person's change from a killed write.
        # One the person keeps off is not the setup's: on record it would come back off after they turn it on.
        panes = [plugin for plugin, on in plugins.items() if plugin.startswith(f"{PLAN_PANE}@")
                 and plugin not in self.ledger.plugins and not (keep_edits and present.get(plugin))
                 and (on or plugin in from_layers or f"enabledPlugins.{plugin}" in record.get("set", {}))]
        # Turned off, not removed: classic puts back the state the person had, and uninstall the plan panes.
        off = panes + [plugin for plugin in self.ledger.plugins
                       if native and plugin.endswith(f"@{MARKETPLACE}") and plugin not in NATIVE_PLUGINS]
        if off:  # an empty table would be one key that replaces the person's whole enabledPlugins
            desired["enabledPlugins"] = {**from_layers, **dict.fromkeys(off, False)}
        keys = SettingKeys(document, record)
        # The plugins speak the setup's language, unless the person picked one in /config: that key is theirs from then on.
        speaking = {plugin for plugin in self.ledger.plugins if plugin.endswith(f"@{MARKETPLACE}")}
        if "plugins" not in profile.skipped_steps:
            speaking.update(PluginInstaller.own(native))
        for plugin in sorted(speaking):
            path = f"pluginConfigs.{plugin}.options.language"
            if keys.is_persons(path):
                record["set"].pop(path, None)
            else:
                desired.setdefault("pluginConfigs", {}).setdefault(plugin, {}).setdefault("options", {})["language"] = profile.language
        keys.apply(desired, keep_edits=keep_edits)
        for plugin in panes:
            note = tr("плагин {plugin} выключен: он показывает план в своей панели вместо формы утверждения Claude Code. "
                      "В уже открытых окнах он работает до /reload-plugins или перезапуска", plugin=plugin)
            if plugins[plugin] and note not in self.warnings:
                self.warnings.append(note)
        after = ([entry.as_dict() for entry in entries], self.ledger.replaced_hooks.get("claude", []), copy.deepcopy(record))
        # Until the file is written the record covers the old state and the new one: a run killed in between leaves
        # nothing on disk that the next run or uninstall does not know about.
        self.ledger.claude_hooks = before[0] + [hook for hook in after[0] if hook not in before[0]]
        self.ledger.replaced_hooks["claude"] = before[1] + [hook for hook in after[1] if hook not in before[1]]
        record.clear()
        record.update(SettingKeys.union(before[2], after[2]))
        self._save_json(document, tr("настройки Claude Code"), ChangeKind.UPDATED)
        self.ledger.claude_hooks, self.ledger.replaced_hooks["claude"] = after[0], after[1]
        record.clear()
        record.update(after[2])

    def _direct_push_repos(self) -> list[str]:
        """`direct_push_repos` of the person's hooks.json (the review gate reads the same list): repositories that keep
        pushing to their default branch. The setup ships no such list."""
        try:
            data = json.loads((self.layout.config_dir / "hooks.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        value = data.get("direct_push_repos") if isinstance(data, dict) else None
        if not isinstance(value, list):
            return []
        return sorted({item.strip().lower() for item in value if isinstance(item, str) and item.strip()})

    def _policy_path(self) -> Path:
        return self.layout.codex_dir / "rules/ml-setup.rules"

    @staticmethod
    def _policy(mode: str) -> bytes:
        return (NATIVE / ("codex-fast.rules" if mode == "fast" else "codex.rules")).read_bytes()

    def check_policy(self) -> None:
        path = self._policy_path()
        if path.exists() and path.read_bytes() not in (self._policy("native"), self._policy("fast")):
            raise ValueError(tr("В {path} есть свои правила. Перенеси их в отдельный файл .rules и повтори команду.", path=path))

    def switch(self, profile: Profile, stack: LayerStack, agent: str = "claude") -> list[str]:
        """Change only the selected agent's mode, retaining unrelated settings."""
        self._renderer = stack.renderer(profile.template_vars(), profile.layer_answers)

        def apply() -> None:
            if profile.mode_of(agent) == "classic":
                self._write_statem_files(profile, stack)
            if agent == "codex":
                rules = stack.rules_text(self._renderer, agent, profile.codex_mode)
                if profile.codex_mode != "classic":
                    self.writer.write(self._policy_path(), self._policy(profile.codex_mode))
                else:
                    self.writer.remove_unowned(set(), only=self._policy_path())
                self._put_block(agent, self.layout.codex_dir / "AGENTS.md", self.layout.runnable(rules))
                self._codex_hooks(profile, stack)
                return
            self._put_block("claude", self.layout.claude_dir / "CLAUDE.md", self._claude_rules(profile, stack))
            if profile.mode == "classic" and "plugins" not in profile.skipped_steps:
                # A native install has none of the classic plugins yet; the language plugins stay as installed.
                plugins = PluginInstaller(self.environment, self.runner, self.ledger, self.journal, detect_languages=False)
                try:
                    plugins.apply()
                except CommandError as error:  # an optional step of the install: classic's hooks matter more
                    self.warnings.append(tr("плагины не поставлены ({error}); повтори mode classic или запусти setup.sh", error=error))
                finally:
                    self.changes += plugins.changes
                    self.warnings += plugins.warnings
            self._claude_settings(profile, stack, keep_edits=True)

        return self._changes_during(apply)

    def _remove_claude_settings(self) -> None:
        path = self.layout.claude_dir / "settings.json"
        if not path.is_file() or not (self.ledger.claude_hooks or self.ledger.settings.get("claude")
                                      or self.ledger.settings.get("claude_skills", {}).get("set")):
            return
        document = JsonDocument(path)
        table = HookTable(document)
        table.remove([HookEntry.from_dict(item) for item in self.ledger.claude_hooks])
        table.restore(self.ledger.replaced_hooks.pop("claude", []))
        # A plugin of the setup's that is still installed keeps its value: the one before would turn it on.
        record = self.ledger.settings.setdefault("claude", {})
        SettingKeys(document, record).remove_all(keep=tuple(
            f"enabledPlugins.{plugin}" for plugin in self.ledger.plugins if plugin not in self.ledger.plugins_adopted))
        SettingKeys(document, self.ledger.settings.setdefault("claude_skills", {})).remove_all()
        self.ledger.claude_hooks = []
        if not record["set"]:
            self.ledger.settings.pop("claude", None)
        self.ledger.settings.pop("claude_skills", None)
        self._save_json(document, tr("настройки сетапа убраны из Claude Code"), ChangeKind.REMOVED)

    def _codex_hooks(self, profile: Profile, stack: LayerStack) -> None:
        entries = self._hook_entries(profile, stack, "codex") if profile.uses("codex") else []
        if not entries and not self.ledger.codex_hooks:
            return
        document = JsonDocument(self.layout.codex_dir / "hooks.json")
        table = HookTable(document)
        previous = self.ledger.codex_hooks
        replaced = list(self.ledger.replaced_hooks.get("codex", []))
        if entries:
            self._replace_hooks(table, "codex", previous, entries, stack.superseded())
        else:
            table.remove([HookEntry.from_dict(item) for item in previous])
            table.restore(replaced)
            self.ledger.replaced_hooks.pop("codex", None)
        # Until the atomic write succeeds, recovery must handle either version of hooks.json.
        desired = [entry.as_dict() for entry in entries]
        remaining = self.ledger.replaced_hooks.get("codex", [])
        self.ledger.codex_hooks = previous + [item for item in desired if item not in previous]
        if replaced:
            self.ledger.replaced_hooks["codex"] = replaced + [item for item in remaining if item not in replaced]
        changed = self._save_json(document, tr("хуки Codex"), ChangeKind.UPDATED)
        self.ledger.codex_hooks = desired
        if entries:
            self.ledger.replaced_hooks["codex"] = remaining
        else:
            self.ledger.replaced_hooks.pop("codex", None)
        if changed and entries:
            self.warnings.append(tr("Codex спросит подтверждение для новых хуков при первом запуске: это его защита, так и задумано"))
            if profile.codex_mode == "fast":
                self.warnings.append(tr("Пока хук main_push.py не подтвержден в Codex (/hooks), push в основную ветку ничто не проверяет"))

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
        servers = McpCatalog(self._layer_servers).desired(
            self.environment, github, self.hook_python, github_binary, self.layout.data_dir / "mcp", profile.skipped_mcp)
        if only is None:
            # A retry removes again what the attempt before could not: what that said no longer holds.
            self.warnings = [warning for warning in self.warnings if warning not in self._mcp_failures]
            self._mcp_failures = []
        else:
            recorded = {name for names in self.ledger.mcp.values() for name in names}
            keep = recorded.union(server.name for server in servers) - only
            servers = [server for server in servers if server.name in only]
        servers = [server for server in servers if server.name not in without]
        for agent in ("claude", "codex"):
            installer = McpInstaller(agent, self.environment, self.runner, self.ledger, self.prompter, self.journal, self.backups)
            try:
                if profile.uses(agent):
                    installer.apply(servers, keep)
                elif only is None and self.ledger.mcp.get(agent) and self.environment.has(agent):
                    installer.remove_all()
            finally:
                # Recorded as they happen: a server added before a later failure is still in the report.
                self.changes += installer.changes
                self._mcp_failures += installer.warnings
                self.warnings += installer.warnings

    # ---- uninstall -----------------------------------------------------------------------------------------------

    def uninstall(self) -> None:
        written = {*self.ledger.files, *self.ledger.shell_profiles, *self.ledger.pending, *self.ledger.blocks,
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
        self.ledger.package = ""
        self.journal.save()  # before anything is removed: `mode` must not switch what a killed run left
        for agent in ("claude", "codex"):
            if self.ledger.mcp.get(agent) and self.environment.has(agent):
                servers = McpInstaller(agent, self.environment, self.runner, self.ledger, self.prompter)
                servers.remove_all()
                self.warnings += servers.warnings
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
            self._save_json(document, tr("хуки сетапа убраны из Codex"), ChangeKind.REMOVED)
        for name in list(self.ledger.blocks):
            self._take_block(Path(name), Change(ChangeKind.REMOVED, tr("правила сетапа убраны из {name}", name=name)))
        self.writer.remove_unowned(set())
        self.changes += self.writer.changes
        shell = ShellPath(self.environment, self.runner, self.ledger, self.journal)
        shell.remove()
        self.changes += shell.changes
        self.warnings += shell.warnings
        for name in reversed(self.ledger.created_paths):
            path = Path(name)
            if self.toolchain.node_official.replaced(path):
                continue
            self.changes.append(Change(ChangeKind.REMOVED, tr("удалено созданное сетапом: {path}", path=path)))
            self.journal.remove(path)
        self.ledger.created_paths = []
        # What could not be removed is looked for in the same folder by the next run.
        self.ledger.agent_folders = {agent: folder for agent, folder in self.ledger.agent_folders.items() if holds(self.ledger, agent)}

    # ---- status --------------------------------------------------------------------------------------------------

    def drift(self) -> list[str]:
        """Setup files, rules blocks, hooks and settings keys edited or deleted since the last run."""
        found = []
        for name, recorded in sorted(self.ledger.files.items()):
            path = Path(name)
            if not path.is_file():
                found.append(tr("удален: {path}", path=path))
            elif digest(path.read_bytes()) != recorded:
                found.append(tr("изменен вручную: {path}", path=path))
        for name, state in sorted(self.ledger.blocks.items()):
            content = ManagedBlock(Path(name)).content()
            if content is None:
                found.append(tr("блок правил удален: {name}", name=name))
            elif state.get("digest") is not None and digest(content.encode()) != state["digest"]:
                found.append(tr("блок правил изменен вручную: {name}", name=name))
        # The settings step's keys and the skills step's overrides live in one file.
        records = [self.ledger.settings.get(name) or {} for name in ("claude", "claude_skills")]
        claude_keys = {kind: {path: entry for record in records for path, entry in (record.get(kind) or {}).items()}
                       for kind in ("set", "added")}
        claude_keys = claude_keys if any(claude_keys.values()) else None
        for path, hooks, keys in ((self.layout.claude_dir / "settings.json", self.ledger.claude_hooks, claude_keys),
                                  (self.layout.codex_dir / "hooks.json", self.ledger.codex_hooks, None)):
            if not (hooks or keys):
                continue
            try:
                document = JsonDocument(path)
                missing = HookTable(document).missing([HookEntry.from_dict(item) for item in hooks])
                changed = SettingKeys(document, json.loads(json.dumps(keys))).drift() if keys else []
            except (ValueError, OSError, AttributeError, TypeError):
                found.append(tr("не читается: {path}", path=path))
                continue
            for entry in missing:
                found.append(tr("хук удален или изменен вручную: {event} {script} в {path}", event=entry.event,
                                 script=self.script_paths([entry])[0], path=path))
            for key in changed:
                found.append(tr("настройка изменена вручную: {key} в {path}", key=key, path=path))
        return found
