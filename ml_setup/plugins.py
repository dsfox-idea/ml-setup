"""Claude Code plugins: this repository's marketplace and language-server plugins for installed toolchains."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .detect import Environment
from .ledger import Ledger
from .runner import CommandRunner

log = logging.getLogger("ml_setup")
REPOSITORY = Path(__file__).resolve().parent.parent
MARKETPLACE_DIR = REPOSITORY / "plugins"
MARKETPLACE = "ml-setup"
OFFICIAL = "claude-plugins-official"
LANGUAGE_SERVERS = {"gopls-lsp": "gopls", "rust-analyzer-lsp": "rust-analyzer"}


class PluginInstaller:
    def __init__(self, environment: Environment, runner: CommandRunner, ledger: Ledger):
        self.environment, self.runner, self.ledger = environment, runner, ledger
        self.changes: list[str] = []

    def _claude(self) -> str:
        return self.environment.tools.get("claude", "claude")

    def desired(self) -> list[str]:
        plugins = [f"{name}@{MARKETPLACE}" for name in self._marketplace_plugins()]
        plugins += [f"{plugin}@{OFFICIAL}" for plugin, binary in LANGUAGE_SERVERS.items()
                    if self.runner.which(binary)]
        return plugins

    @staticmethod
    def _marketplace_plugins() -> list[str]:
        data = json.loads((MARKETPLACE_DIR / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        return [plugin["name"] for plugin in data["plugins"]]

    def _enabled(self) -> set[str]:
        path = self.environment.layout.claude_dir / "settings.json"
        try:
            enabled = json.loads(path.read_text(encoding="utf-8")).get("enabledPlugins", {})
        except (OSError, ValueError):
            return set()
        return {name for name, on in enabled.items() if on}

    def _known_marketplaces(self) -> str:
        result = self.runner.probe([self._claude(), "plugin", "marketplace", "list"])
        return result.stdout if result else ""

    def apply(self) -> None:
        desired = self.desired()
        if MARKETPLACE not in self._known_marketplaces():
            self.runner.run([self._claude(), "plugin", "marketplace", "add", str(MARKETPLACE_DIR)])
            self.changes.append(f"маркетплейс плагинов {MARKETPLACE} подключен")
        if MARKETPLACE not in self.ledger.marketplaces:
            self.ledger.marketplaces.append(MARKETPLACE)
        enabled = self._enabled()
        for plugin in [plugin for plugin in self.ledger.plugins if plugin not in desired]:
            self.runner.run([self._claude(), "plugin", "uninstall", plugin])
            self.changes.append(f"плагин {plugin} удален")
        installed: list[str] = []
        for plugin in desired:
            name = plugin.split("@", 1)[0]
            elsewhere = sorted(other for other in enabled if other.split("@", 1)[0] == name and other != plugin)
            if elsewhere and plugin not in self.ledger.plugins:
                self.changes.append(f"плагин {name} уже стоит из другого источника ({elsewhere[0]}), оставлен он")
                continue
            if plugin not in enabled:
                self.runner.run([self._claude(), "plugin", "install", plugin, "--scope", "user"])
                self.changes.append(f"плагин {plugin} установлен")
            installed.append(plugin)
        self.ledger.plugins = installed

    def remove_all(self) -> None:
        for plugin in self.ledger.plugins:
            self.runner.run([self._claude(), "plugin", "uninstall", plugin])
        for marketplace in self.ledger.marketplaces:
            self.runner.run([self._claude(), "plugin", "marketplace", "remove", marketplace])
        self.ledger.plugins, self.ledger.marketplaces = [], []
