"""Claude Code plugins: this repository's marketplace and language-server plugins for installed toolchains."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .i18n import tr
from .detect import Environment
from .changes import Change, ChangeKind
from .ledger import Journal, Ledger
from .runner import DOWNLOAD, QUICK, CommandError, CommandRunner

log = logging.getLogger("ml_setup")
REPOSITORY = Path(__file__).resolve().parent.parent
MARKETPLACE_DIR = REPOSITORY / "plugins"
MARKETPLACE = "ml-setup"
OFFICIAL = "claude-plugins-official"
OFFICIAL_SOURCE = "anthropics/claude-plugins-official"
NO_OFFICIAL = "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL"  # Claude Code's own: the person does not want it
NATIVE_PLUGINS = (f"task-pane@{MARKETPLACE}",)  # the native mode uses these of the marketplace; classic uses them all
# Denies ExitPlanMode and shows the plan in a pane of its own, so Claude Code's approval form never opens. task-pane
# replaced the copy this repository had; the one of another marketplace is turned off.
PLAN_PANE = "plan-pane"
LANGUAGE_SERVERS = {"gopls-lsp": "gopls", "rust-analyzer-lsp": "rust-analyzer"}


class PluginInstaller:
    """Plugins the person already had are taken over and never removed; removal never stops the setup."""

    def __init__(self, environment: Environment, runner: CommandRunner, ledger: Ledger, journal: Journal | None = None,
                 native: bool = False, detect_languages: bool = True):
        self.journal = journal or Journal(ledger, None, runner.dry_run)
        self.native = native
        # A mode switch leaves the language plugins alone, neither installed nor removed: the PATH of the Claude Code
        # that switches may lack the servers the install saw. The install decides them by PATH.
        self.detect_languages = detect_languages
        self.environment, self.runner, self.ledger = environment, runner, ledger
        self.changes: list[str] = []
        self.warnings: list[str] = []

    def _claude(self) -> str:
        return self.environment.tools.get("claude", "claude")

    @classmethod
    def own(cls, native: bool) -> list[str]:
        """The plugins of this repository's marketplace that the mode uses."""
        plugins = [f"{name}@{MARKETPLACE}" for name in cls._marketplace_plugins()]
        return [plugin for plugin in plugins if plugin in NATIVE_PLUGINS] if native else plugins

    def desired(self) -> list[str]:
        plugins = self.own(self.native)
        if self.detect_languages:
            plugins += [f"{plugin}@{OFFICIAL}" for plugin, binary in LANGUAGE_SERVERS.items() if self.runner.which(binary)]
        return plugins

    @staticmethod
    def _marketplace_plugins() -> list[str]:
        data = json.loads((MARKETPLACE_DIR / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        return [plugin["name"] for plugin in data["plugins"]]

    def _plugin_map(self) -> dict[str, bool]:
        path = self.environment.layout.claude_dir / "settings.json"
        try:
            plugins = json.loads(path.read_text(encoding="utf-8")).get("enabledPlugins", {})
        except (OSError, ValueError):
            return {}
        return plugins if isinstance(plugins, dict) else {}

    def _installed(self) -> set[str]:
        """Installed plugins, enabled or disabled by the person."""
        return set(self._plugin_map())

    @staticmethod
    def _repo_version(name: str) -> str | None:
        try:
            return json.loads((MARKETPLACE_DIR / name / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")).get("version")
        except (OSError, ValueError):
            return None

    def _installed_version(self, plugin: str) -> str | None:
        """The version Claude Code installed, as its own record says; None when it cannot be told."""
        path = self.environment.layout.claude_dir / "plugins" / "installed_plugins.json"
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))["plugins"][plugin]
            # the person's own install: a project's copy of the plugin is the project's business
            versions = {entry.get("version") for entry in entries if entry.get("scope") == "user"}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
        return versions.pop() if len(versions) == 1 else None

    def _gone(self, plugin: str) -> bool:
        """Claude Code's own record has no copy of the person's; a key in settings.json may outlive the plugin."""
        path = self.environment.layout.claude_dir / "plugins" / "installed_plugins.json"
        try:
            plugins = json.loads(path.read_text(encoding="utf-8"))["plugins"]
            return not any(entry.get("scope") == "user" for entry in plugins.get(plugin, []))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def _marketplaces(self) -> dict[str, Path | None]:
        """The marketplaces Claude Code knows, each with its folder when it reads one."""
        listing = [self._claude(), "plugin", "marketplace", "list"]
        result = self.runner.probe([*listing, "--json"])
        try:
            return {item["name"]: Path(item["path"]) if item.get("source") == "directory" and item.get("path") else None
                    for item in json.loads(result.stdout)}
        except (ValueError, KeyError, TypeError, AttributeError):  # a Claude Code that prints no JSON: only the name can be told
            result = self.runner.probe(listing)
            # A whole word: the name may also stand inside another name or a path.
            return {name: None for name in (MARKETPLACE, OFFICIAL) if result and name in result.stdout.split()}

    @staticmethod
    def _moved(folder: Path | None) -> bool:
        """The marketplace is no longer in the folder on record; one that cannot be read may still be there."""
        if folder is None:
            return False
        try:
            (folder / ".claude-plugin" / "marketplace.json").stat()
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            pass
        return False

    @staticmethod
    def _official_declined() -> bool:
        return os.environ.get(NO_OFFICIAL, "").lower() not in ("", "0", "false", "no", "off")

    def _connect_official(self) -> bool:
        """Claude Code connects its marketplace when its first session starts, and the setup runs before that. Not on
        record: Claude Code has it anyway, and removing it would take the plugins the person installed from it."""
        if self._official_declined():
            return False
        try:
            self.runner.run([self._claude(), "plugin", "marketplace", "add", OFFICIAL_SOURCE], timeout=DOWNLOAD)
        except CommandError as error:
            log.warning("marketplace %s is not connected: %s", OFFICIAL, error)
            return False
        self.changes.append(Change(ChangeKind.ADDED, tr("маркетплейс плагинов {marketplace} подключен", marketplace=OFFICIAL)))
        return True

    def _try(self, argv: list[str], what: str) -> bool:
        try:
            self.runner.run(argv, timeout=QUICK)
            return True
        except CommandError as error:
            log.warning("%s failed: %s", what, error)
            self.warnings.append(tr("не удалось {what}; сделай это вручную, если нужно", what=what))
            return False

    def apply(self) -> None:
        desired = self.desired()
        known = self._marketplaces()
        add = [self._claude(), "plugin", "marketplace", "add", str(MARKETPLACE_DIR)]
        if MARKETPLACE not in known:
            if MARKETPLACE not in self.ledger.marketplaces:
                self.ledger.marketplaces.append(MARKETPLACE)
            self.journal.save()  # on record before it is added: a killed run's marketplace is the setup's
            self.runner.run(add, timeout=QUICK)
            self.changes.append(Change(ChangeKind.ADDED, tr("маркетплейс плагинов {marketplace} подключен", marketplace=MARKETPLACE)))
        elif self._moved(known[MARKETPLACE]):
            # Added again, it gets the new folder and its plugins stay as they are; `remove` would take them and their settings.
            self.runner.run(add, timeout=QUICK)
            self.changes.append(Change(ChangeKind.UPDATED, tr("маркетплейс плагинов {marketplace} подключен из новой папки: прежней больше нет",
                                                              marketplace=MARKETPLACE)))
        installed = self._installed()
        # The native mode turns the plugins it does not use off in settings.json; they stay installed and on record.
        kept = {plugin for plugin in self.ledger.plugins if plugin.endswith(f"@{MARKETPLACE}")} if self.native else set()
        if not self.detect_languages:
            kept |= {plugin for plugin in self.ledger.plugins if plugin.endswith(f"@{OFFICIAL}")}
        for plugin in [plugin for plugin in self.ledger.plugins if plugin not in desired and plugin not in kept]:
            if plugin in installed and plugin not in self.ledger.plugins_adopted:
                if not self._try([self._claude(), "plugin", "uninstall", plugin], tr("удалить плагин {plugin}", plugin=plugin)):
                    continue  # still the setup's: the next run removes it again
                self.changes.append(Change(ChangeKind.REMOVED, tr("плагин {plugin} удален", plugin=plugin)))
            self.ledger.plugins.remove(plugin)
        self.ledger.plugins_adopted = [plugin for plugin in self.ledger.plugins_adopted if plugin in desired or plugin in kept]
        official = True if OFFICIAL in known else None  # None: nobody needed it yet
        without_source = []
        for plugin in desired:
            name = plugin.split("@", 1)[0]
            elsewhere = sorted(other for other in installed if other.split("@", 1)[0] == name and other != plugin)
            if elsewhere and plugin not in self.ledger.plugins:
                self.changes.append(Change(ChangeKind.KEPT, tr("плагин {name} уже стоит из другого источника ({source}), оставлен он", name=name,
                                                      source=elsewhere[0])))
                continue
            if plugin in installed:
                if plugin not in self.ledger.plugins and plugin not in self.ledger.plugins_adopted:
                    self.ledger.plugins_adopted.append(plugin)
                # A newer version in this repository reaches the installed copy; when either version cannot be told,
                # the update runs (it says so itself when there is nothing to do).
                version = self._repo_version(name) if plugin.endswith(f"@{MARKETPLACE}") else None
                if plugin.endswith(f"@{MARKETPLACE}") and (version is None or version != self._installed_version(plugin)):
                    if self._try([self._claude(), "plugin", "update", plugin, "--scope", "user"],
                                 tr("обновить плагин {plugin}", plugin=plugin)):
                        now = self._installed_version(plugin)
                        # A dry run only plans the update: the record still names the old version.
                        if version is not None and (self.runner.dry_run or now == version):
                            self.changes.append(Change(ChangeKind.UPDATED, tr("плагин {name} обновлен до {version}", name=name,
                                                                              version=version)))
                        elif version is not None and not self.runner.dry_run:
                            # the marketplace reads another copy of this repository: its version is what Claude has
                            self.warnings.append(tr("плагин {name} остался в версии {installed}, а в этом репозитории {version}: "
                                                    "маркетплейс {marketplace} подключен из другой копии",
                                                    name=name, installed=now or "?", version=version, marketplace=MARKETPLACE))
            else:
                if plugin.endswith(f"@{OFFICIAL}"):
                    official = self._connect_official() if official is None else official
                    if not official:
                        without_source.append(name)
                        continue
                ours = plugin in self.ledger.plugins
                if not ours:
                    self.ledger.plugins.append(plugin)
                    self.journal.save()  # on record before it is installed: a killed run's plugin is the setup's
                if not self._try([self._claude(), "plugin", "install", plugin, "--scope", "user"], tr("установить плагин {plugin}", plugin=plugin)):
                    if not ours:
                        self.ledger.plugins.remove(plugin)
                    continue
                self.changes.append(Change(ChangeKind.ADDED, tr("плагин {plugin} установлен", plugin=plugin)))
            if plugin not in self.ledger.plugins:
                self.ledger.plugins.append(plugin)
        if without_source:
            names = ", ".join(without_source)
            self.warnings.append(
                tr("плагины не поставлены: {plugins}. Их маркетплейс {marketplace} отключен переменной {variable}",
                   plugins=names, marketplace=OFFICIAL, variable=NO_OFFICIAL) if self._official_declined() else
                tr("плагины не поставлены: {plugins}. Маркетплейс {marketplace} не подключился; проверь сеть и запусти setup снова",
                   plugins=names, marketplace=OFFICIAL))

    def remove_all(self) -> None:
        """A plugin that could not be removed stays on record with its marketplace: the next run removes them."""
        installed = self._installed()
        values = self.ledger.settings.get("claude", {}).get("set", {})
        left = []
        for plugin in [plugin for plugin in self.ledger.plugins if plugin not in self.ledger.plugins_adopted]:
            if plugin in installed and not self._gone(plugin) and not self._try(
                    [self._claude(), "plugin", "uninstall", plugin], tr("удалить плагин {plugin}", plugin=plugin)):
                left.append(plugin)
            elif value := values.get(f"enabledPlugins.{plugin}"):
                value.update(had=False, previous=None)  # the plugin is gone, and its value before with it
        kept = [marketplace for marketplace in self.ledger.marketplaces
                if any(plugin.endswith(f"@{marketplace}") for plugin in left)]
        known = self._marketplaces()
        for marketplace in self.ledger.marketplaces:
            if marketplace in known and marketplace not in kept:
                self._try([self._claude(), "plugin", "marketplace", "remove", marketplace], tr("убрать маркетплейс {marketplace}", marketplace=marketplace))
        self.ledger.plugins, self.ledger.plugins_adopted, self.ledger.marketplaces = left, [], kept
