"""Whether the environment works as a person will use it: what a new terminal finds, programs, sign-ins, hooks, MCP
servers and plugins, each tried for real within a time limit. Changes nothing and calls no model."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from http.client import HTTPException
from pathlib import Path

from .browsers import without_browser
from .i18n import tr
from .installer import AGENT_TITLES, LOGIN_HINTS, LOGIN_TITLES, Installer, package_digest
from .layers import LayerStack
from .ledger import Journal
from .mcp import McpCatalog, McpInstaller, McpServer
from .plugins import MARKETPLACE, PluginInstaller
from .profile import Profile
from .runner import CommandError
from .settings import HookEntry, HookTable, JsonDocument
from .shell_path import ShellPath
from .statem import StatemInstaller
from .steps import cut, describe
from .toolchain import NODE_MINIMUM

log = logging.getLogger("ml_setup")

CHECK_TITLE = "Проверка готовности"
SETUP = "запусти setup"
FIRST_START = 120  # the first `npx` of a server downloads it
ANSWER = 20
BROWSER_END = 10  # then the browser is closed and its temporary profile removed; past it both are left to the system
# What an agent sends its hooks, in its most harmless form; hooks decide about real commands, so this one is `true`.
EVENTS = {
    "UserPromptSubmit": {"prompt": "hello"}, "SessionStart": {"source": "startup"}, "Stop": {"stop_hook_active": False},
    "PreToolUse": {"tool_name": "Bash", "tool_input": {"command": "true"}},
    "PostToolUse": {"tool_name": "Bash", "tool_input": {"command": "true"}, "tool_response": {}},
}
KEPT_VARIABLES = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "USER", "USERNAME")
GREETING = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "ml-setup", "version": "1"}}}
# To playwright: whether its browser starts shows only when a page is opened.
PAGE = ({"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "browser_navigate", "arguments": {"url": "about:blank"}}})


@dataclass(frozen=True)
class Problem:
    """What does not work, and the command or action that fixes it."""

    what: str
    fix: str


@dataclass
class Area:
    title: str
    detail: str = ""
    problems: list[Problem] = field(default_factory=list)


@dataclass
class Readiness:
    areas: list[Area]
    notes: list[str]

    @property
    def problems(self) -> list[Problem]:
        return [problem for area in self.areas for problem in area.problems]

    def verdict(self) -> str:
        if not self.problems:
            return tr("✔ Готово к работе")
        return tr("⚠ Осталось: {left}", left="; ".join(problem.what for problem in self.problems))

    def fixes(self) -> list[str]:
        return list(dict.fromkeys(problem.fix for problem in self.problems))

    def text(self) -> str:
        width = max(len(area.title) for area in self.areas)
        lines = [self.verdict(), ""]
        for area in self.areas:
            said = "; ".join(problem.what for problem in area.problems) or area.detail
            lines.append(f"  {'⚠' if area.problems else '✔'} {area.title:<{width}}  {said}".rstrip())
        if self.problems:
            lines += [tr("Сделай вручную:"), *[f"  - {fix}" for fix in self.fixes()]]
        if self.notes:
            lines += [tr("Обрати внимание:"), *[f"  ! {note}" for note in self.notes]]
        return "\n".join(lines)


class ReadinessCheck:
    """The checks for one profile. What the person chose to skip is not checked."""

    def __init__(self, installer: Installer, profile: Profile, stack: LayerStack):
        self.installer, self.profile, self.stack = installer, profile, stack
        self.environment, self.runner, self.ledger = installer.environment, installer.runner, installer.ledger
        self.layout = installer.layout
        self.notes: list[str] = []

    def run(self) -> Readiness:
        """The checks run side by side; every 30 seconds a line names the ones still running."""
        checks = [(tr("Программы"), self._programs), (tr("Новый терминал"), self._terminal), (tr("Входы"), self._logins),
                  (tr("Хуки"), self._hooks), (tr("MCP-серверы"), self._servers)]
        if self.profile.uses("claude") and "plugins" not in self.profile.skipped_steps:
            checks.append((tr("Плагины Claude"), self._plugins))
        if self.layout.is_linux:
            checks.append((tr("Песочница"), self._sandbox))
        areas = [Area(title) for title, _check in checks]
        # A pool per level: a check that waits for its own servers or hooks must not take their places.
        with ThreadPoolExecutor(len(checks)) as pool, ThreadPoolExecutor(8) as self._pool:
            try:
                running = {pool.submit(self._guarded, check, area): area for area, (_title, check) in zip(areas, checks)}
                left = set(running)
                while left:
                    done, left = wait(left, timeout=30)
                    for finished in done:
                        finished.result()
                    if left:
                        self.installer.prompter.show(tr("  еще проверяю: {titles}", titles=", ".join(running[item].title for item in left)))
            except BaseException:
                self._pool.shutdown(wait=False, cancel_futures=True)
                self.runner.stop_trials()
                raise
        return Readiness(areas, self.notes)

    @staticmethod
    def _guarded(check, area: Area) -> None:
        try:
            check(area)
        except Exception as error:  # noqa: BLE001 - a check that breaks is a line of the report, not the end of an install
            log.info("check %s failed: %s", area.title, error, exc_info=True)
            area.problems.append(Problem(f"{area.title}: {describe(error)}", tr(SETUP)))

    def recorded(self) -> Area:
        """What the record of the last install says; for `check` only: an install has just written it."""
        area = Area(tr("Установка"), tr("завершена"))
        found = area.problems
        if self.ledger.last_run.get("status") in ("stopped", "running"):
            found.append(Problem(tr("установка не дошла до конца"), tr(SETUP)))
        elif self.ledger.package != package_digest(self.stack):
            self.notes.append(tr("Пакет сетапа новее установленного: {fix}", fix=tr(SETUP)))
        for agent, target in self.ledger.pending_modes.items():
            found.append(Problem(tr("переключение режима {agent} не завершено", agent=AGENT_TITLES[agent]), f"setup.sh mode {target} --agent {agent}"))
        return area

    def _wanted_programs(self) -> list[str]:
        github = self.profile.github_mcp and "gh" not in self.profile.skipped_steps
        return ["git", "node", "uv", *self.profile.agents, *(["gh"] if github else [])]

    def _programs(self, area: Area) -> None:
        said = []
        for tool in self._wanted_programs():
            fix = tr("поставь GitHub CLI (https://cli.github.com) и запусти setup снова") if tool == "gh" else tr(SETUP)
            if not self.environment.has(tool):
                area.problems.append(Problem(tr("нет {tool}", tool=tool), fix))
                continue
            result = self.runner.probe([self.environment.tools[tool], "--version"])
            if result is None or result.returncode != 0:
                # Setup takes a program that is on PATH for a working one.
                area.problems.append(Problem(tr("{tool} не запускается", tool=tool),
                                             tr("удали или переустанови {path} и запусти setup", path=self.environment.tools[tool])))
                continue
            version = re.search(r"\d+\.\d+(?:\.\d+)?", result.stdout)
            if tool == "node" and version and tuple(map(int, version[0].split(".")[:2])) < NODE_MINIMUM:
                shown = ".".join(map(str, NODE_MINIMUM))
                area.problems.append(Problem(tr("Node.js {version} старше {shown}", version=version[0], shown=shown),
                                             tr("обнови Node.js до {shown} или новее (nvm install 22) и запусти setup", shown=shown)))
            else:
                said.append(f"{tool} {version[0]}" if version else tool)
        if not self.profile.skips_statem:
            if StatemInstaller.works(self.layout, self.runner):
                said.append("statem")
            else:
                area.problems.append(Problem(tr("{tool} не запускается", tool="statem"), tr(SETUP)))
        area.detail = ", ".join(said)

    def _terminal(self, area: Area) -> None:
        # The step's own logic with a journal that writes nothing and a copy of the record.
        ledger = copy.deepcopy(self.ledger)
        shell = ShellPath(self.environment, self.runner, ledger, Journal(ledger, None, dry_run=True))
        present = [tool for tool in self._wanted_programs() if self.environment.has(tool)]
        area.detail = shell.apply([*present, *(["npx"] if "node" in present else []),
                                   *(["statem"] if self.installer.has_statem else [])])
        if not shell.lost and area.detail != tr("новый терминал находит все"):
            self.notes.append(area.detail)
        lost: dict[str, list[str]] = {}  # bash is asked twice and may miss the same programs both times
        for programs, line in shell.lost:
            known = lost.setdefault(line, [])
            known += [program for program in programs if program not in known]
        for line, programs in lost.items():
            if self.layout.is_windows:
                fix = tr("выполни в PowerShell: {line}", line=line)
            else:
                fix = tr("добавь в профиль оболочки: {line}", line=line) if line else tr(SETUP)
            area.problems.append(Problem(tr("новый терминал не находит {programs}", programs=", ".join(programs)), fix))

    def _logins(self, area: Area) -> None:
        wanted = [*self.profile.agents, *(["gh"] if self.profile.github_mcp else [])]
        wanted = [tool for tool in wanted if self.environment.has(tool)]
        missing = [] if "logins" in self.profile.skipped_steps else [
            tool for tool in self.installer.pending_logins(self.profile) if tool in wanted]
        area.problems += [Problem(tr("вход в {title}", title=LOGIN_TITLES[tool]), LOGIN_HINTS[tool]) for tool in missing]
        area.detail = ", ".join(LOGIN_TITLES[tool] for tool in wanted if self.installer.logged_in(tool)) or tr(
            "пропущены тобой" if "logins" in self.profile.skipped_steps else "нет")

    def _hooks(self, area: Area) -> None:
        count, trials = 0, {}
        broken: dict[tuple[str, str], list[str]] = {}  # (script, reason) -> events: one script serves several
        python = self.runner.probe([str(self.installer.hook_python), "-c", ""])
        runs = python is not None and python.returncode == 0
        registered = [((hook.agent, hook.script), layer.name == "core") for layer, hook in self.stack.hooks(self.profile.agents)]
        core = {key for key, own in registered if own} - {key for key, own in registered if not own}
        with tempfile.TemporaryDirectory() as temporary:
            self._hook_settings(Path(temporary))
            for agent, path, recorded in (("claude", self.layout.claude_dir / "settings.json", self.ledger.claude_hooks),
                                          ("codex", self.layout.codex_dir / "hooks.json", self.ledger.codex_hooks)):
                if not self.profile.uses(agent):
                    continue
                entries = [HookEntry.from_dict(item) for item in recorded]
                count += len(entries)
                scripts = path.parent / "hooks"
                missing = HookTable(JsonDocument(path)).missing(entries)
                for entry in entries:
                    script = Path(self.installer.script_paths([entry])[0])
                    if entry in missing or not script.is_file():
                        broken.setdefault((script.name, tr("пропал")), []).append(entry.event)
                    elif runs and script.is_relative_to(scripts) and (agent, script.relative_to(scripts).as_posix()) in core:  # a layer's hook is somebody else's code: it is only looked for
                        trials.setdefault((str(script), entry.event), self._pool.submit(self._try_hook, script, entry, Path(temporary)))
            for (script, event), trial in trials.items():
                reason = trial.result()
                if reason:
                    broken.setdefault((Path(script).name, reason), []).append(event)
        if count and not runs:
            area.problems.append(Problem(tr("Python для хуков не запускается"), tr("удали {path} и запусти setup", path=self.layout.venv)))
        for (script, reason), events in broken.items():
            area.problems.append(Problem(tr("хук {script} ({events}): {reason}", script=script, events=", ".join(dict.fromkeys(events)),
                                            reason=reason), tr(SETUP)))
        area.detail = tr("на месте {count}, запущено {tried}", count=count, tried=len(trials))

    def _hook_settings(self, home: Path) -> None:
        """The person's settings of the hooks for the empty home; the ledger, which names the real folder, stays out."""
        copy = home / ".config" / "ml-setup"
        copy.mkdir(parents=True)
        if (self.layout.config_dir / "hooks.json").is_file():
            shutil.copy(self.layout.config_dir / "hooks.json", copy)

    def _try_hook(self, script: Path, entry: HookEntry, home: Path) -> str:
        """The hook gets the person's configuration and an empty home, so its records stay out of the real one; -B: no bytecode either."""
        event = {"session_id": "ml-setup-check", "cwd": str(home), "transcript_path": str(home / "session.jsonl"),
                 "hook_event_name": entry.event, **EVENTS.get(entry.event, {})}
        config = home / ".config"
        variables = {**{name: os.environ[name] for name in KEPT_VARIABLES if name in os.environ}, "HOME": str(home), "USERPROFILE": str(home),
                     "LOCALAPPDATA": str(home), "APPDATA" if self.layout.is_windows else "XDG_CONFIG_HOME": str(config)}
        trial = self.runner.trial([str(self.installer.hook_python), "-B", "-X", "utf8", "-I", "-S", str(script)], json.dumps(event),
                                  timeout=entry.timeout, env=variables, cwd=home)
        inside = re.search(r"\w+ failed open: [^\"\n]*", trial.error + trial.output)  # a hook lets the agent work on when it breaks
        return cut(inside[0]) if inside else "" if trial.code == 0 else trial.reason(entry.timeout)

    def _servers(self, area: Area) -> None:
        servers: dict[tuple[str, str, str], tuple[McpServer, bool]] = {}  # two agents may give one command other variables
        github = self.profile.github_mcp and self.environment.has("gh") and self.environment.gh_logged_in
        # The core's own catalogue stays apart (_as_installed): an address or a command of a layer may hold an answer of
        # the person's.
        catalog = McpCatalog(self.stack.mcp_servers(self.stack.renderer(self.profile.template_vars(), self.profile.layer_answers)))
        always = [entry["name"] for entry in catalog.entries if entry["choice"] != "auto" and (github or entry["choice"] != "github")
                  and entry["name"] not in self.profile.skipped_mcp]
        missing: dict[tuple[str, str], None] = {}  # (server, the variable its token is read from)
        for agent in self.profile.agents:
            if not self.environment.has(agent):
                continue  # named among the programs already; its servers and plugins come with it
            recorded = self.ledger.mcp.get(agent, [])
            registered = McpInstaller(agent, self.environment, self.runner, self.ledger, self.installer.prompter).registered()
            if registered is None:
                area.problems.append(Problem(tr("список MCP у {agent} не читается", agent=AGENT_TITLES[agent]), tr(SETUP)))
                continue
            for name in sorted({*recorded, *always}):
                if name not in registered:
                    area.problems.append(Problem(tr("MCP {name} не подключен к {agent}", name=name, agent=AGENT_TITLES[agent]), tr(SETUP)))
                elif name in recorded and not registered[name].enabled:
                    area.problems.append(Problem(tr("MCP {name} выключен в {agent}", name=name, agent=AGENT_TITLES[agent]),
                                                 tr("включи его в {agent}: {name}", name=name, agent=AGENT_TITLES[agent])))
                elif name in recorded:  # otherwise the person kept a server of their own under this name
                    server = registered[name].expanded() if agent == "claude" else registered[name]
                    if server.token_env and not os.environ.get(server.token_env):
                        missing[(name, server.token_env)] = None
                        continue
                    servers.setdefault((name, server.signature(), server.token_env, json.dumps(server.env, sort_keys=True)),
                                       (server, self._as_installed(registered[name], agent)))
        trials = {key: self._pool.submit(self._greet, *server) for key, server in servers.items()}
        area.problems += [Problem(tr("MCP {name}: не задана переменная {variable} с токеном", name=name, variable=variable),
                                  tr("задай {variable} там, откуда запускаешь агента, и повтори проверку", variable=variable))
                          for name, variable in missing]
        offered = catalog.offered()
        browser = {entry["name"] for entry in catalog.entries if entry.get("browser")}
        for key, trial in trials.items():
            reason = trial.result()
            if reason:
                area.problems.append(Problem(f"MCP {key[0]}: {reason}",
                                             (tr("проверь сеть и повтори проверку; не поможет — поставь Chrome или Chromium и запусти setup")
                                              if key[0] in browser else tr("проверь сеть и повтори проверку; не поможет — запусти setup"))
                                             + (tr(" или сними {name} в разделе «MCP-серверы»", name=key[0]) if key[0] in offered else "")))
        area.detail = ", ".join(sorted({key[0] for key in servers})) or tr("нет")

    def _as_installed(self, server: McpServer, agent: str) -> bool:
        """Whether the server is just what the setup registers. What any other prints may hold a secret of the person's."""
        if server.env or server.name in self.ledger.mcp_adopted.get(agent, []):
            return False
        binary = Path(server.command[-1]) if server.command else None  # of the GitHub server: the install chose it
        if any(entry.get("browser") and entry["name"] == server.name for entry in McpCatalog().entries):
            server = replace(server, command=without_browser(server.command))
        installed = McpCatalog().desired(self.environment, True, self.installer.hook_python, binary, self.layout.data_dir / "mcp")
        return any(server.name == own.name and server.signature() == replace(own, command=without_browser(own.command)).signature()
                   for own in installed)

    def _greet(self, server: McpServer, quote: bool) -> str:
        """Why the server does not answer the protocol's first message, or playwright as the setup registers it opens no
        page; empty when all is well."""
        browser = quote and any(entry.get("browser") and entry["name"] == server.name for entry in McpCatalog().entries)
        messages = [GREETING, *(PAGE if browser else [])]
        message, last, replies = "\n".join(map(json.dumps, messages)), messages[-1]["id"], []

        def answered(line: str) -> bool:
            try:
                reply = json.loads(line)
            except ValueError:
                return False
            if not (isinstance(reply, dict) and reply.get("id") == last and "result" in reply):
                return False
            replies.append(reply["result"])
            return True

        if server.url:
            try:
                status, greeted = self.runner.post(server.url, message, timeout=ANSWER, until=answered)
            except (OSError, ValueError, HTTPException) as error:  # the text may name the address, which may hold a key
                return cut(str(getattr(error, "reason", "") or error)) if quote else type(error).__name__
            # 401: it is there and wants a sign-in; one with a token may say 403, the token is not sent from here.
            if greeted or status == 401 or (status == 403 and server.token_env):
                return ""
            return tr("ответ не по протоколу MCP") if status < 300 else f"HTTP {status}"

        try:
            # Playwright writes what it saw into its folder. Under the home folder: of a package.json in /tmp, where anybody can
            # put one, npx would take the registry.
            with tempfile.TemporaryDirectory(dir=next(filter(Path.is_dir, (self.layout.data_dir, self.layout.home))), prefix="check.",
                                             ignore_cleanup_errors=True) as folder:
                trial = self.runner.trial([*server.command, *(["--headless", "--isolated"] if browser else [])], message + "\n",
                                          timeout=FIRST_START, env={**os.environ, **server.env},
                                          cwd=Path(folder) if browser else self.layout.home, until=answered,
                                          grace=BROWSER_END if browser else 0)
        except CommandError as error:
            return describe(error)
        except Exception as error:  # noqa: BLE001 - its text may hold the command; the other servers are still told about
            return type(error).__name__
        if browser and replies and replies[0].get("isError"):
            said = " ".join(str(part.get("text", "")) for part in replies[0].get("content", []) if isinstance(part, dict))
            return self._no_page(said)
        return "" if trial.answered else trial.reason(FIRST_START, quote=quote)

    @staticmethod
    def _no_page(said: str) -> str:
        """Why playwright opened no page: the few words that matter are deep in the log of the browser it quotes."""
        library = re.search(r"error while loading shared libraries: ([^\s:]+)", said)
        loader = re.search(r"spawn (\S+) ENOENT", said)  # of a file that is there: its loader is not, as on Alpine
        missing = library[1] if library else "glibc" if loader and Path(loader[1]).is_file() else ""
        if missing:
            return tr("браузер не запускается, в системе нет библиотеки {library}", library=missing)
        if "Chromium sandboxing failed" in said:  # as root, or where the system forbids it
            return tr("браузер не запускается, система не дает работать его песочнице")
        return cut(" ".join(said.removeprefix("### Error").split()))

    def _plugins(self, area: Area) -> None:
        if not self.environment.has("claude"):
            area.detail = tr("нет")
            return
        plugins = PluginInstaller(self.environment, self.runner, self.ledger, native=self.profile.mode != "classic").desired()
        # Plugins of language servers go by the record: a server put in after the install is a matter of the next one.
        plugins = [plugin for plugin in plugins if plugin.endswith(f"@{MARKETPLACE}")] + [
            plugin for plugin in self.ledger.plugins if not plugin.endswith(f"@{MARKETPLACE}")]
        result = self.runner.probe([self.environment.tools.get("claude", "claude"), "plugin", "list", "--json"])
        try:
            # A project's copy of a plugin is the project's business.
            listed = ({item["id"]: item for item in json.loads(result.stdout) if item.get("scope") not in ("project", "local")}
                      if result and result.returncode == 0 else None)
        except (ValueError, KeyError, TypeError, AttributeError):
            listed = None
        if listed is None:
            area.problems.append(Problem(tr("список плагинов Claude не читается"), tr(SETUP)))
            return
        for plugin in plugins:
            if plugin not in listed:
                # The same plugin from another marketplace was the person's before the setup: it was kept, the working one first.
                same = [other for other in listed if other.split("@", 1)[0] == plugin.split("@", 1)[0]]
                same.sort(key=lambda other: listed[other].get("enabled") is False or bool(listed[other].get("errors")))
                plugin = (same or [plugin])[0]
            item = listed.get(plugin)
            if item is None:
                area.problems.append(Problem(tr("нет плагина {plugin}", plugin=plugin), f"claude plugin install {plugin}"))
            elif item.get("errors"):
                area.problems.append(Problem(tr("плагин {plugin}: {reason}", plugin=plugin, reason=cut(str(item["errors"]))), tr(SETUP)))
            elif item.get("enabled") is False:
                area.problems.append(Problem(tr("плагин {plugin} выключен", plugin=plugin), f"claude plugin enable {plugin}"))
        area.detail = ", ".join(plugin.split("@", 1)[0] for plugin in plugins)

    def _sandbox(self, area: Area) -> None:
        missing = [tool for tool in ("bwrap", "socat") if not self.environment.has(tool)]
        if missing:
            area.detail = tr("нет {tools}; это не мешает", tools=", ".join(missing))
            return
        refusal = self.installer.toolchain.sandbox_refusal()
        if refusal:
            self.notes.append(refusal)
        area.detail = tr("не работает, это не мешает") if refusal else tr("запускается")
