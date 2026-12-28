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
UNQUOTABLE = set("$`\"*{}\r\n")  # a shell, a permission rule or a text with {fields} reads more than a path in them


def holds(ledger: Ledger, agent: str) -> bool:
    """Whether anything of the setup is still in the agent's folder. The files all agents share are in Claude Code's."""
    if agent == "claude":
        return bool(ledger.files or ledger.pending or ledger.claude_hooks or ledger.mcp.get("claude") or ledger.plugins or ledger.marketplaces)
    return bool(ledger.codex_hooks or ledger.mcp.get("codex") or any(Path(name).name == "AGENTS.md" for name in ledger.blocks))


class AgentFolders:
    def __init__(self, layout: OsLayout, ledger: Ledger):
        self.layout, self.ledger = layout, ledger
        self.asked = {agent: os.environ.get(variable) or "" for agent, variable in VARIABLES.items()}
        known = {agent: value for agent, value in (ledger.agent_folders or self._older()).items() if holds(ledger, agent)}
        if os.environ.get("CODEX_THREAD_ID") and not self.asked["claude"]:
            self.asked["claude"] = known.get("claude", "")  # Codex may not hand Claude Code's variable over: it says nothing
        # Spelled as at the install, also when the variable now names the same folder in another way (a link to it):
        # the ledger knows the files by their names.
        self.installed = {agent: known.get(agent, value) for agent, value in self.asked.items()}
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

    def left_elsewhere(self) -> list[str]:
        """For uninstall: an older setup wrote its files to ~/.claude whatever the variable said, but `claude`, which it
        ran for the servers and plugins, followed the variable. Which folder that was nobody wrote down, and servers of
        these names may be the person's own: they are told, and nothing is removed there."""
        names = [*sorted(self.ledger.mcp.get("claude", [])), *sorted(self.ledger.plugins)]
        if self.ledger.agent_folders or "claude" not in self.moved or not names:
            return []
        return [tr("Прежний сетап мог зарегистрировать {names} в {folder}: там ничего не удалено, проверь claude mcp list и claude plugin list",
                   names=", ".join(names), folder=self._folder("claude", self.asked["claude"]))]

    def use_installed(self) -> None:
        """The setup's own folders from here on, also for the commands of the agents that are started."""
        for agent, value in self.installed.items():
            if value:
                os.environ[VARIABLES[agent]] = value
            else:
                os.environ.pop(VARIABLES[agent], None)

    def record(self) -> None:
        self.ledger.agent_folders = dict(self.installed)
