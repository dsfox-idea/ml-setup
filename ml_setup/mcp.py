"""MCP servers for Claude Code and Codex, added and removed through their own CLIs."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from .detect import Environment
from .ledger import Ledger
from .prompter import Prompter
from .runner import CommandRunner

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

    def optional(self) -> list[dict]:
        return [entry for entry in self.entries if entry["choice"] == "optional"]

    def desired(self, environment: Environment, optional: list[str], github: bool, hook_python: Path,
                github_binary: Path | None, wrapper_dir: Path) -> list[McpServer]:
        windows = environment.layout.is_windows
        servers = []
        for entry in self.entries:
            choice = entry["choice"]
            if choice == "optional" and entry["name"] not in optional:
                continue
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

    def __init__(self, agent: str, environment: Environment, runner: CommandRunner, ledger: Ledger, prompter: Prompter):
        self.agent, self.environment, self.runner, self.ledger, self.prompter = agent, environment, runner, ledger, prompter
        self.changes: list[str] = []

    def _cli(self) -> str:
        return self.environment.tools.get(self.agent, self.agent)

    def existing(self) -> dict[str, str]:
        """Server name -> signature (URL or command line), read without env or header values."""
        if self.agent == "claude":
            path = self.environment.layout.home / ".claude.json"
            try:
                servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
            except (OSError, ValueError):
                return {}
            return {name: value.get("url") or " ".join([value.get("command", ""), *value.get("args", [])]).strip()
                    for name, value in servers.items() if isinstance(value, dict)}
        result = self.runner.probe([self._cli(), "mcp", "list", "--json"])
        try:
            data = json.loads(result.stdout) if result and result.returncode == 0 else []
        except ValueError:
            data = []
        names = {}
        for item in data if isinstance(data, list) else []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                transport = item.get("transport") or {}
                url = transport.get("url") if isinstance(transport, dict) else None
                command = " ".join([transport.get("command", ""), *transport.get("args", [])]).strip() if isinstance(transport, dict) else ""
                names[item["name"]] = url or command
        return names

    def apply(self, desired: list[McpServer]) -> None:
        owned = set(self.ledger.mcp.get(self.agent, []))
        adopted = self.ledger.mcp_adopted.setdefault(self.agent, [])
        existing = self.existing()
        wanted = {server.name for server in desired}
        for name in sorted(owned - wanted):
            if name in existing and name not in adopted:
                self._remove(name)
                self.changes.append(f"{self.agent}: MCP {name} удален")
        adopted[:] = [name for name in adopted if name in wanted]
        # Recorded as each command succeeds: a failed run must not leave added servers looking like the person's.
        kept = self.ledger.mcp[self.agent] = [name for name in owned if name in wanted]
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
                        f"У {self.agent} уже есть свой MCP-сервер {server.name} ({shown}). Заменить версией сетапа? "
                        "При удалении сетапа твой вариант не вернется.", False):
                    self.changes.append(f"{self.agent}: MCP {server.name} оставлен твой")
                    continue
                self._remove(server.name)
                if server.name in adopted:
                    adopted.remove(server.name)
            self._add(server)
            if server.name not in kept:
                kept.append(server.name)
            self.changes.append(f"{self.agent}: MCP {server.name} {'обновлен' if current else 'добавлен'}")

    def remove_all(self) -> None:
        existing = self.existing()
        adopted = set(self.ledger.mcp_adopted.get(self.agent, []))
        for name in self.ledger.mcp.get(self.agent, []):
            if name in existing and name not in adopted:
                self._remove(name)
        self.ledger.mcp.pop(self.agent, None)
        self.ledger.mcp_adopted.pop(self.agent, None)

    def _add(self, server: McpServer) -> None:
        cli = self._cli()
        if self.agent == "claude":
            if server.url:
                argv = [cli, "mcp", "add", "--scope", "user", "--transport", "http", server.name, server.url]
            else:
                argv = [cli, "mcp", "add", "--scope", "user", server.name, "--", *server.command]
        else:
            argv = [cli, "mcp", "add", server.name, "--url", server.url] if server.url else [cli, "mcp", "add", server.name, "--", *server.command]
        self.runner.run(argv)

    def _remove(self, name: str) -> None:
        cli = self._cli()
        argv = [cli, "mcp", "remove", "--scope", "user", name] if self.agent == "claude" else [cli, "mcp", "remove", name]
        self.runner.run(argv)
