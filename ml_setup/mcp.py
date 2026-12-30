"""MCP servers for Claude Code and Codex, added and removed through their own CLIs (Codex HTTP servers are
written to its config.toml directly, see McpInstaller._add_codex_url)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tomllib
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from .browsers import OWN, browser_arguments
from .i18n import tr
from .detect import Environment
from .changes import Change, ChangeKind
from .layers import LayerError
from .ledger import Journal, Ledger
from .prompter import Prompter
from .runner import QUICK, CommandError, CommandRunner
from .steps import describe

log = logging.getLogger("ml_setup")
REPOSITORY = Path(__file__).resolve().parent.parent
CATALOG = REPOSITORY / "mcp" / "catalog.json"
BEARER = re.compile(r"Bearer \$\{([A-Za-z_]\w*)\}")  # the header Claude Code fills in from the environment
VARIABLE = re.compile(r"\$\{([A-Za-z_]\w*)(?::-([^}]*))?\}")


@dataclass(frozen=True)
class McpServer:
    name: str
    url: str | None = None
    command: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict, repr=False, compare=False)  # of a registered server; may hold a secret
    enabled: bool = field(default=True, compare=False)
    token_env: str = ""  # the variable the agent reads the token of `url` from

    def expanded(self) -> "McpServer":
        """With ${VAR} and ${VAR:-default} filled in, as Claude Code does before it starts a server."""
        def fill(text: str) -> str:
            return VARIABLE.sub(lambda found: os.environ.get(found[1], found[0] if found[2] is None else found[2]), str(text))
        return replace(self, url=fill(self.url) if self.url else None, command=tuple(map(fill, self.command)),
                       env={name: fill(value) for name, value in self.env.items()})

    def signature(self) -> str:
        return self.url or " ".join(self.command)

    def serves(self, wanted: "McpServer") -> bool:
        """Whether this registered server is the wanted one. A token the person gave it by themselves is theirs to keep."""
        return self.signature() == wanted.signature() and wanted.token_env in ("", self.token_env)


class McpCatalog:
    """The setup's servers and those of the layers (LayerStack.mcp_servers): a later one replaces its namesake."""

    def __init__(self, added: Iterable[dict] = ()):
        entries = [*json.loads(CATALOG.read_text(encoding="utf-8")), *added]
        self.entries: list[dict] = list({entry["name"]: entry for entry in entries}.values())

    def offered(self) -> dict[str, str]:
        """The servers the person can leave out, with what a layer says of its own."""
        return {entry["name"]: entry.get("label", "") for entry in self.entries if entry["choice"] == "offered"}

    def desired(self, environment: Environment, github: bool, hook_python: Path,
                github_binary: Path | None, wrapper_dir: Path, skipped: Collection[str] = ()) -> list[McpServer]:
        windows = environment.layout.is_windows
        servers = []
        for entry in self.entries:
            choice = entry["choice"]
            if choice == "github" and not github:
                continue
            if choice == "offered" and entry["name"] in skipped:
                continue
            if choice == "auto" and not all(environment.has(tool) or shutil.which(tool) for tool in entry.get("needs", [])):
                continue
            if "problem" in entry:  # of a layer; one that is not connected stops nothing
                raise LayerError(entry["problem"])
            if "url" in entry:
                servers.append(McpServer(entry["name"], url=entry["url"], token_env=entry.get("token_env", "")))
            elif "wrapper" in entry:
                if github_binary is None:
                    continue
                servers.append(McpServer(entry["name"], command=(str(hook_python), str(wrapper_dir / entry["wrapper"]), str(github_binary))))
            else:
                command = list(entry["command"])
                if entry.get("browser"):
                    found = browser_arguments(environment.layout)
                    command += OWN if found is None else found
                if windows and command[0] == "npx":
                    command = ["cmd", "/c", *command]
                if command[0] == "python":  # of a layer
                    command[0] = str(hook_python)
                servers.append(McpServer(entry["name"], command=tuple(command)))
        return servers


class McpInstaller:
    """Keeps the setup's servers of one agent in line with the desired list; other servers are the person's."""

    def __init__(self, agent: str, environment: Environment, runner: CommandRunner, ledger: Ledger, prompter: Prompter,
                 journal: Journal | None = None, backups=None):
        self.journal, self.backups = journal or Journal(ledger, None, runner.dry_run), backups
        self.agent, self.environment, self.runner, self.ledger, self.prompter = agent, environment, runner, ledger, prompter
        self.changes: list[str] = []
        self.warnings: list[str] = []

    def _cli(self) -> str:
        return self.environment.tools.get(self.agent, self.agent)

    @staticmethod
    def _server(name: str, data: dict, enabled: bool = True) -> McpServer:
        env, headers = data.get("env"), data.get("headers")
        token = BEARER.fullmatch(str(headers.get("Authorization"))) if isinstance(headers, dict) else None  # Claude Code
        return McpServer(name, data.get("url") or None, (data["command"], *(data.get("args") or [])) if data.get("command") else (),
                         env if isinstance(env, dict) else {}, enabled,
                         token[1] if token else str(data.get("bearer_token_env_var") or ""))

    def registered(self) -> dict[str, McpServer] | None:
        """The servers as the agent has them; None when the list could not be read."""
        if self.agent == "claude":
            path = self.environment.layout.claude_json
            try:
                servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
            except FileNotFoundError:
                return {}
            except (OSError, ValueError):
                return None
            return {name: self._server(name, value) for name, value in servers.items() if isinstance(value, dict)}
        result = self.runner.probe([self._cli(), "mcp", "list", "--json"])
        if result is None or result.returncode != 0:
            return None
        try:
            data = json.loads(result.stdout)
        except ValueError:
            return None
        names = {}
        for item in data if isinstance(data, list) else []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                transport = item.get("transport")
                names[item["name"]] = self._server(item["name"], transport if isinstance(transport, dict) else {},
                                                  item.get("enabled") is not False)
        return names

    def apply(self, desired: list[McpServer], keep: set[str] = frozenset()) -> None:
        """`keep`: servers of the setup another step looks after; they are not removed here."""
        owned = set(self.ledger.mcp.get(self.agent, []))
        adopted = self.ledger.mcp_adopted.setdefault(self.agent, [])
        listed = self.registered()
        existing = listed or {}
        wanted = {server.name for server in desired}
        dropped = owned - wanted - set(keep)
        postponed = self._drop(dropped - set(adopted), listed)
        adopted[:] = [name for name in adopted if name in wanted or name in keep]
        # Recorded as each command succeeds: a failed run must not leave added servers looking like the person's.
        kept = self.ledger.mcp[self.agent] = [name for name in owned if name in wanted or name in keep or name in postponed]
        for server in desired:
            current = existing.get(server.name)
            if current is not None and current.serves(server):
                if server.name not in owned and server.name not in adopted:
                    adopted.append(server.name)
                if server.name not in kept:
                    kept.append(server.name)
                continue
            if current is not None:
                # Only the program or URL is shown: the arguments of someone's own server may hold a secret.
                shown = (current.signature().split() or ["?"])[0]
                if (server.name not in owned or server.name in adopted) and not self.prompter.confirm(
                        f"mcp_conflict:{server.name}",
                        tr("У {agent} уже есть свой MCP-сервер {name} ({shown}). Заменить версией сетапа? При удалении сетапа твой вариант не вернется.", agent=self.agent, name=server.name, shown=shown), False):
                    self.changes.append(Change(ChangeKind.KEPT, tr("{agent}: MCP {name} оставлен твой", agent=self.agent, name=server.name)))
                    for names in (kept, adopted):
                        if server.name in names:
                            names.remove(server.name)
                    continue
                self._remove(server.name)
                if server.name in adopted:
                    adopted.remove(server.name)
            fresh = server.name not in kept
            if fresh:
                kept.append(server.name)
                self.journal.save()  # on record before it is added: a killed run's server is the setup's
            try:
                added = self._add(server)
            except BaseException:
                if fresh:
                    kept.remove(server.name)  # not added: it must not pass for the setup's on the next run
                raise
            if not added:
                # Already in config.toml although the CLI did not list it: found, not added by the setup.
                if server.name not in owned and server.name not in adopted:
                    adopted.append(server.name)
                if server.name not in kept:
                    kept.append(server.name)
                continue
            if server.name not in kept:
                kept.append(server.name)
            self.changes.append(Change(ChangeKind.UPDATED if current else ChangeKind.ADDED,
                                       (tr("{agent}: MCP {name} обновлен", agent=self.agent, name=server.name) if current
                                        else tr("{agent}: MCP {name} добавлен", agent=self.agent, name=server.name))))

    def remove_all(self) -> None:
        owned = set(self.ledger.mcp.get(self.agent, [])) - set(self.ledger.mcp_adopted.get(self.agent, []))
        postponed = self._drop(owned, self.registered())
        self.ledger.mcp.pop(self.agent, None)
        self.ledger.mcp_adopted.pop(self.agent, None)
        if postponed:
            self.ledger.mcp[self.agent] = sorted(postponed)

    def _drop(self, names: set[str], listed: Collection[str] | None) -> set[str]:
        """Removes the setup's servers `names`. A server left behind does no harm, so a failure stops nothing: the
        ones not removed are returned to stay on record for the next run, and a warning says why."""
        if listed is None:  # nobody knows whether they are still there
            if names:
                log.info("%s: the MCP list could not be read, not removed: %s", self.agent, ", ".join(sorted(names)))
                self.warnings.append(tr("{agent}: MCP {names} не удалены: список серверов не прочитан. Следующий запуск повторит",
                                        agent=self.agent, names=", ".join(sorted(names))))
            return names
        postponed = set()
        for name in sorted(names & set(listed)):
            try:
                self._remove(name)
            except CommandError as error:
                log.info("%s: MCP %s not removed: %s", self.agent, name, error)
                self.warnings.append(tr("{agent}: MCP {name} не удален: {reason}. Следующий запуск повторит, или удали сам: {command}",
                                        agent=self.agent, name=name, reason=describe(error),
                                        command=" ".join([self.agent, *self._remove_arguments(name)])))
                postponed.add(name)
                continue
            self.changes.append(Change(ChangeKind.REMOVED, tr("{agent}: MCP {name} удален", agent=self.agent, name=name)))
        return postponed

    def _add(self, server: McpServer) -> bool:
        """Adds the server; False when it turned out to be there already."""
        cli = self._cli()
        if self.agent == "claude":
            if server.url:
                argv = [cli, "mcp", "add", "--scope", "user", "--transport", "http", server.name, server.url,
                        *(["--header", f"Authorization: Bearer ${{{server.token_env}}}"] if server.token_env else [])]
            else:
                argv = [cli, "mcp", "add", "--scope", "user", server.name, "--", *server.command]
        elif server.url:
            return self._add_codex_url(server)
        else:
            argv = [cli, "mcp", "add", server.name, "--", *server.command]
        self.runner.run(argv, timeout=QUICK)
        return True

    def _add_codex_url(self, server: McpServer) -> bool:
        """`codex mcp add --url` starts a browser OAuth login when the server offers one (context7 does) and waits
        for it, with its output hidden by the setup. The setup writes the same table itself; logging in stays
        optional (`codex mcp login NAME`)."""
        path = self.environment.layout.codex_dir / "config.toml"
        if self.runner.dry_run:
            self.runner.planned.append(f"add [mcp_servers.{server.name}] to {path}")
            return True
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        try:
            tables = tomllib.loads(text).get("mcp_servers", {})
        except tomllib.TOMLDecodeError as error:
            raise ValueError(tr("{path} не разбирается как TOML ({error}): исправь его или убери и запусти setup снова", path=path, error=error)) from error
        there = tables.get(server.name) if isinstance(tables, dict) else None
        if isinstance(there, dict) and self._server(server.name, there).serves(server):
            log.info("codex: [mcp_servers.%s] is already in %s", server.name, path)
            return False
        if there is not None:  # `codex mcp list` did not name it; a second table would break the file
            raise ValueError(tr("в {path} уже есть [mcp_servers.{name}] с другими настройками, а codex mcp list его не показал: проверь codex mcp list и запусти setup снова", path=path, name=server.name))
        if text and not text.endswith("\n"):
            text += "\n"
        text += f"\n[mcp_servers.{server.name}]\nurl = {json.dumps(server.url)}\n"
        if server.token_env:
            text += f"bearer_token_env_var = {json.dumps(server.token_env)}\n"
        if path.is_file() and self.backups is not None:
            self.backups.save(path, self.environment.layout.home)
        self.journal.write_text(path, text)
        log.info("codex: wrote [mcp_servers.%s] to %s", server.name, path)
        return True

    def _remove(self, name: str) -> None:
        self.runner.run([self._cli(), *self._remove_arguments(name)], timeout=QUICK)

    def _remove_arguments(self, name: str) -> list[str]:
        return ["mcp", "remove", *(["--scope", "user"] if self.agent == "claude" else []), name]
