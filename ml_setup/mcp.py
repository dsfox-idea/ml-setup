"""MCP servers for Claude Code and Codex, added and removed through their own CLIs (Codex HTTP servers are
written to its config.toml directly, see McpInstaller._add_codex_url)."""

from __future__ import annotations

import json
import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .i18n import tr
from .detect import Environment
from .changes import Change, ChangeKind
from .ledger import Journal, Ledger
from .prompter import Prompter
from .runner import QUICK, CommandRunner

log = logging.getLogger("ml_setup")
REPOSITORY = Path(__file__).resolve().parent.parent
CATALOG = REPOSITORY / "mcp" / "catalog.json"


@dataclass(frozen=True)
class McpServer:
    name: str
    url: str | None = None
    command: tuple[str, ...] = ()

    def signature(self) -> str:
        return self.url or " ".join(self.command)


class McpCatalog:
    def __init__(self, path: Path = CATALOG):
        self.entries: list[dict] = json.loads(path.read_text(encoding="utf-8"))

    def desired(self, environment: Environment, github: bool, hook_python: Path,
                github_binary: Path | None, wrapper_dir: Path) -> list[McpServer]:
        windows = environment.layout.is_windows
        servers = []
        for entry in self.entries:
            choice = entry["choice"]
            if choice == "github" and not github:
                continue
            if choice == "auto" and not all(environment.has(tool) for tool in entry.get("needs", [])):
                continue
            if "url" in entry:
                servers.append(McpServer(entry["name"], url=entry["url"]))
            elif "wrapper" in entry:
                if github_binary is None:
                    continue
                servers.append(McpServer(entry["name"], command=(str(hook_python), str(wrapper_dir / entry["wrapper"]), str(github_binary))))
            else:
                command = list(entry["command"])
                if windows and command[0] == "npx":
                    command = ["cmd", "/c", *command]
                servers.append(McpServer(entry["name"], command=tuple(command)))
        return servers


class McpInstaller:
    """Keeps the setup's servers of one agent in line with the desired list; other servers are the person's."""

    def __init__(self, agent: str, environment: Environment, runner: CommandRunner, ledger: Ledger, prompter: Prompter,
                 journal: Journal | None = None, backups=None):
        self.journal, self.backups = journal or Journal(ledger, None, runner.dry_run), backups
        self.agent, self.environment, self.runner, self.ledger, self.prompter = agent, environment, runner, ledger, prompter
        self.changes: list[str] = []

    def _cli(self) -> str:
        return self.environment.tools.get(self.agent, self.agent)

    def existing(self) -> dict[str, str] | None:
        """Server name -> signature (URL or command line), read without env or header values; None when the list
        could not be read."""
        if self.agent == "claude":
            path = self.environment.layout.home / ".claude.json"
            try:
                servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
            except FileNotFoundError:
                return {}
            except (OSError, ValueError):
                return None
            return {name: value.get("url") or " ".join([value.get("command", ""), *value.get("args", [])]).strip()
                    for name, value in servers.items() if isinstance(value, dict)}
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
                transport = item.get("transport") or {}
                url = transport.get("url") if isinstance(transport, dict) else None
                command = " ".join([transport.get("command", ""), *transport.get("args", [])]).strip() if isinstance(transport, dict) else ""
                names[item["name"]] = url or command
        return names

    def apply(self, desired: list[McpServer], keep: set[str] = frozenset()) -> None:
        """`keep`: servers of the setup another step looks after; they are not removed here."""
        owned = set(self.ledger.mcp.get(self.agent, []))
        adopted = self.ledger.mcp_adopted.setdefault(self.agent, [])
        listed = self.existing()
        existing = listed or {}
        wanted = {server.name for server in desired}
        dropped = owned - wanted - set(keep)
        # Without the list nobody knows whether they are still there: they stay on record for the next run.
        postponed = dropped - set(adopted) if listed is None else set()
        for name in sorted(postponed):
            self.changes.append(Change(ChangeKind.KEPT, tr("{agent}: MCP {name} не удален: список серверов не прочитан, следующий запуск сетапа повторит", agent=self.agent, name=name)))
        for name in sorted(dropped):
            if name in existing and name not in adopted:
                self._remove(name)
                self.changes.append(Change(ChangeKind.REMOVED, tr("{agent}: MCP {name} удален", agent=self.agent, name=name)))
        adopted[:] = [name for name in adopted if name in wanted or name in keep]
        # Recorded as each command succeeds: a failed run must not leave added servers looking like the person's.
        kept = self.ledger.mcp[self.agent] = [name for name in owned if name in wanted or name in keep or name in postponed]
        for server in desired:
            current = existing.get(server.name)
            if current == server.signature():
                if server.name not in owned and server.name not in adopted:
                    adopted.append(server.name)
                if server.name not in kept:
                    kept.append(server.name)
                continue
            if current is not None:
                # Only the program or URL is shown: the arguments of someone's own server may hold a secret.
                shown = current if current.startswith("http") else (current.split() or ["?"])[0]
                if server.name not in owned and not self.prompter.confirm(
                        f"mcp_conflict:{server.name}",
                        tr("У {agent} уже есть свой MCP-сервер {name} ({shown}). Заменить версией сетапа? При удалении сетапа твой вариант не вернется.", agent=self.agent, name=server.name, shown=shown), False):
                    self.changes.append(Change(ChangeKind.KEPT, tr("{agent}: MCP {name} оставлен твой", agent=self.agent, name=server.name)))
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
        existing = self.existing() or {}
        adopted = set(self.ledger.mcp_adopted.get(self.agent, []))
        for name in self.ledger.mcp.get(self.agent, []):
            if name in existing and name not in adopted:
                self._remove(name)
        self.ledger.mcp.pop(self.agent, None)
        self.ledger.mcp_adopted.pop(self.agent, None)

    def _add(self, server: McpServer) -> bool:
        """Adds the server; False when it turned out to be there already."""
        cli = self._cli()
        if self.agent == "claude":
            if server.url:
                argv = [cli, "mcp", "add", "--scope", "user", "--transport", "http", server.name, server.url]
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
        if isinstance(tables, dict) and isinstance(tables.get(server.name), dict) and tables[server.name].get("url") == server.url:
            log.info("codex: [mcp_servers.%s] is already in %s", server.name, path)
            return False
        if text and not text.endswith("\n"):
            text += "\n"
        text += f"\n[mcp_servers.{server.name}]\nurl = {json.dumps(server.url)}\n"
        if path.is_file() and self.backups is not None:
            self.backups.save(path, self.environment.layout.home)
        self.journal.write_text(path, text)
        log.info("codex: wrote [mcp_servers.%s] to %s", server.name, path)
        return True

    def _remove(self, name: str) -> None:
        cli = self._cli()
        argv = [cli, "mcp", "remove", "--scope", "user", name] if self.agent == "claude" else [cli, "mcp", "remove", name]
        self.runner.run(argv, timeout=QUICK)
