"""The folders the agents keep their files in: the person's CLAUDE_CONFIG_DIR and CODEX_HOME, and the ones the setup went to.

One setup stands in one folder of each agent. A run with another value of the variable would write a second copy and
lose track of the first, so an install and a switch of the mode stop there; what looks at the setup or removes it
works with the folder the setup is in."""

from __future__ import annotations

import os
from pathlib import Path

from .i18n import tr
from .ledger import Ledger
from .oslayout import OsLayout

TITLES = {"claude": "Claude Code", "codex": "Codex"}
VARIABLES = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
DEFAULTS = {"claude": ".claude", "codex": ".codex"}


class AgentFolders:
    def __init__(self, layout: OsLayout, ledger: Ledger, agents: list[str]):
        """`agents`: whose files the setup keeps besides the ones all share, which stand in Claude Code's folder."""
        self.layout, self.ledger = layout, ledger
        self.asked = {agent: os.environ.get(variable) or "" for agent, variable in VARIABLES.items()}
        # Before the folders were on record Claude Code's was always ~/.claude, and Codex's what CODEX_HOME said.
        self.recorded = bool(ledger.agent_folders)
        installed = {**self.asked, "claude": "", **ledger.agent_folders} if ledger.files or ledger.pending else self.asked
        self.moved = {agent: installed[agent] for agent in VARIABLES if agent in ("claude", *agents)
                      and self._real(agent, installed[agent]) != self._real(agent, self.asked[agent])}

    def _folder(self, agent: str, value: str) -> Path:
        return Path(value) if value else self.layout.home / DEFAULTS[agent]

    def _real(self, agent: str, value: str) -> Path:
        return self._folder(agent, value).resolve()

    def differences(self) -> list[str]:
        return [tr("{agent} сейчас берет настройки из {asked}, а сетап стоит в {installed}", agent=TITLES[agent],
                   asked=self._folder(agent, self.asked[agent]), installed=self._folder(agent, value))
                for agent, value in self.moved.items()]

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
        if self.moved:
            raise ValueError("; ".join([*self.differences(), self.ways_out()]))

    def use_installed(self) -> None:
        """The setup's own folders from here on, also for the commands of the agents that are started."""
        for agent, value in self.moved.items():
            if value:
                os.environ[VARIABLES[agent]] = value
            else:
                os.environ.pop(VARIABLES[agent], None)

    def record(self) -> None:
        self.ledger.agent_folders = dict(self.asked)
