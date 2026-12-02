"""Claude Code plugins: this repository's marketplace and language-server plugins for installed toolchains."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .detect import Environment
from .ledger import Ledger
from .runner import CommandError, CommandRunner

log = logging.getLogger("ml_setup")
REPOSITORY = Path(__file__).resolve().parent.parent
MARKETPLACE_DIR = REPOSITORY / "plugins"
MARKETPLACE = "ml-setup"
OFFICIAL = "claude-plugins-official"
LANGUAGE_SERVERS = {"gopls-lsp": "gopls", "rust-analyzer-lsp": "rust-analyzer"}


class PluginInstaller:
    """Plugins the person already had are taken over and never removed; removal never stops the setup."""

    def __init__(self, environment: Environment, runner: CommandRunner, ledger: Ledger):
        self.environment, self.runner, self.ledger = environment, runner, ledger
        self.changes: list[str] = []
        self.warnings: list[str] = []

    def _claude(self) -> str:
        return self.environment.tools.get("claude", "claude")

    def desired(self) -> list[str]:
        plugins = [f"{name}@{MARKETPLACE}" for name in self._marketplace_plugins()]
        plugins += [f"{plugin}@{OFFICIAL}" for plugin, binary in LANGUAGE_SERVERS.items() if self.runner.which(binary)]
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

    def _try(self, argv: list[str], what: str) -> bool:
        try:
            self.runner.run(argv)
            return True
        except CommandError as error:
            log.warning("%s failed: %s", what, error)
            self.warnings.append(f"не удалось {what}; сделай это вручную, если нужно")
            return False

    def apply(self) -> None:
        desired = self.desired()
        if MARKETPLACE not in self._known_marketplaces():
            self.runner.run([self._claude(), "plugin", "marketplace", "add", str(MARKETPLACE_DIR)])
            self.changes.append(f"маркетплейс плагинов {MARKETPLACE} подключен")
            if MARKETPLACE not in self.ledger.marketplaces:
                self.ledger.marketplaces.append(MARKETPLACE)
        enabled = self._enabled()
        for plugin in [plugin for plugin in self.ledger.plugins if plugin not in desired]:
            if plugin in enabled and plugin not in self.ledger.plugins_adopted:
                if self._try([self._claude(), "plugin", "uninstall", plugin], f"удалить плагин {plugin}"):
                    self.changes.append(f"плагин {plugin} удален")
        self.ledger.plugins_adopted = [plugin for plugin in self.ledger.plugins_adopted if plugin in desired]
        installed: list[str] = []
        for plugin in desired:
            name = plugin.split("@", 1)[0]
            elsewhere = sorted(other for other in enabled if other.split("@", 1)[0] == name and other != plugin)
            if elsewhere and plugin not in self.ledger.plugins:
                self.changes.append(f"плагин {name} уже стоит из другого источника ({elsewhere[0]}), оставлен он")
                continue
            if plugin in enabled:
                if plugin not in self.ledger.plugins and plugin not in self.ledger.plugins_adopted:
                    self.ledger.plugins_adopted.append(plugin)
            else:
                self.runner.run([self._claude(), "plugin", "install", plugin, "--scope", "user"])
                self.changes.append(f"плагин {plugin} установлен")
            installed.append(plugin)
        self.ledger.plugins = installed

    def remove_all(self) -> None:
        enabled = self._enabled()
        for plugin in self.ledger.plugins:
            if plugin in enabled and plugin not in self.ledger.plugins_adopted:
                self._try([self._claude(), "plugin", "uninstall", plugin], f"удалить плагин {plugin}")
        known = self._known_marketplaces()
        for marketplace in self.ledger.marketplaces:
            if marketplace in known:
                self._try([self._claude(), "plugin", "marketplace", "remove", marketplace], f"убрать маркетплейс {marketplace}")
        self.ledger.plugins, self.ledger.plugins_adopted, self.ledger.marketplaces = [], [], []
