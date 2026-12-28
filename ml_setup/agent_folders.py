"""The folders the agents keep their files in: the person's CLAUDE_CONFIG_DIR and CODEX_HOME, and the ones the setup went to.

One setup stands in one folder of each agent. A run with another value of the variable would write a second copy and
lose track of the first, so an install and a switch of the mode stop there; what looks at the setup or removes it
works with the folder the setup is in."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .i18n import tr
from .ledger import Ledger
from .oslayout import OsLayout

TITLES = {"claude": "Claude Code", "codex": "Codex"}
VARIABLES = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
DEFAULTS = {"claude": ".claude", "codex": ".codex"}
UNQUOTABLE = set("$`\"*{}\r\n")  # a shell, a permission rule or a text with {fields} reads more than a path in them


class AgentFolders:
    def __init__(self, layout: OsLayout, ledger: Ledger, agents: list[str]):
        """`agents`: whose files the setup keeps besides the ones all share, which stand in Claude Code's folder."""
        self.layout, self.ledger = layout, ledger
        self.asked = {agent: os.environ.get(variable) or "" for agent, variable in VARIABLES.items()}
        self.recorded = bool(ledger.agent_folders)
        there = ledger.files or ledger.pending or ledger.mcp or ledger.plugins or ledger.marketplaces
        known = (ledger.agent_folders or self._older()) if there else {}
        # Spelled as at the install, also when the variable now names the same folder in another way (a link to it):
        # the ledger knows the files by their names.
        self.installed = {agent: known.get(agent, value) if agent in ("claude", *agents) else value for agent, value in self.asked.items()}
        self.moved = {agent: value for agent, value in self.installed.items() if self._places(agent, value) != self._places(agent, self.asked[agent])}

    def _older(self) -> dict[str, str]:
        """The folders of a setup from before they were on record: Claude Code's was always ~/.claude, and Codex's is
        where its rules are."""
        usual = self._folder("claude", "")
        same = self.asked["claude"] and Path(self.asked["claude"]).resolve() == usual.resolve()
        folders = {"claude": str(usual) if same else ""}
        rules = {Path(name).parent for name in self.ledger.blocks if Path(name).name == "AGENTS.md"}
        if len(rules) == 1:
            folder = rules.pop()
            folders["codex"] = "" if folder == self._folder("codex", "") else str(folder)
        return folders

    def _folder(self, agent: str, value: str) -> Path:
        return Path(value) if value else self.layout.home / DEFAULTS[agent]

    def _record_file(self, value: str) -> Path:
        """Claude Code's .claude.json: next to ~/.claude, and inside a folder the variable names, be it ~/.claude."""
        return Path(value or self.layout.home) / ".claude.json"

    def _places(self, agent: str, value: str) -> list[Path]:
        return [path.resolve() for path in (self._folder(agent, value), *([self._record_file(value)] if agent == "claude" else []))]

    def differences(self) -> list[str]:
        said = []
        for agent, value in self.moved.items():
            asked, installed = self._folder(agent, self.asked[agent]), self._folder(agent, value)
            if asked.resolve() == installed.resolve():
                asked, installed = self._record_file(self.asked[agent]), self._record_file(value)
            said.append(tr("{agent} сейчас берет настройки из {asked}, а сетап стоит в {installed}", agent=TITLES[agent],
                           asked=asked, installed=installed))
        return said

    def ways_out(self) -> str:
        """What to do about `differences`."""
        first = "; ".join(tr("запусти с {variable}={value}", variable=VARIABLES[agent], value=value) if value
                          else tr("запусти без переменной {variable}", variable=VARIABLES[agent]) for agent, value in self.moved.items())
        return tr("чтобы оставить сетап там, {first}; чтобы перенести его, выполни setup.sh uninstall и поставь заново", first=first)

    def require_same(self) -> None:
        """For what writes the setup's files: stops before the first change."""
        for agent, value in self.asked.items():
            if value and not Path(value).is_absolute():
                raise ValueError(tr("в {variable} нужен полный путь к папке, а там «{value}»", variable=VARIABLES[agent], value=value))
            if set(value) & UNQUOTABLE:
                raise ValueError(tr("в пути из {variable} есть знак, который меняет команды хуков ({signs}): «{value}»; выбери другую папку",
                                    variable=VARIABLES[agent], signs=" ".join(sorted(set(value) & UNQUOTABLE)), value=value))
        if self.moved:
            raise ValueError("; ".join([*self.differences(), self.ways_out()]))
        self.use_installed()

    def registered_elsewhere(self) -> bool:
        """An older setup wrote its files to ~/.claude whatever the variable said, but `claude`, which it ran for the
        servers and plugins, followed the variable. True only when all its servers are there and none in the usual place:
        servers of the same names in another folder may be the person's own."""
        names = set(self.ledger.mcp.get("claude", [])) - set(self.ledger.mcp_adopted.get("claude", []))
        if self.recorded or "claude" not in self.moved or not names:
            return False
        try:
            usual, asked = (set(json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})) if path.exists() else set()
                            for path in (self._record_file(""), self._record_file(self.asked["claude"])))
        except (OSError, ValueError, AttributeError, TypeError):
            return False
        return names <= asked and not names & usual

    def use_installed(self) -> None:
        """The setup's own folders from here on, also for the commands of the agents that are started."""
        for agent, value in self.installed.items():
            if value:
                os.environ[VARIABLES[agent]] = value
            else:
                os.environ.pop(VARIABLES[agent], None)

    def record(self) -> None:
        self.ledger.agent_folders = dict(self.installed)
