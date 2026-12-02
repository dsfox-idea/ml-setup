"""Bringing the machine in line with the profile, and taking the setup back out."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .detect import Environment
from .files import Backups, FileWriter, ManagedBlock
from .layers import LayerStack
from .ledger import Ledger, digest
from .mcp import REPOSITORY as MCP_REPOSITORY
from .mcp import McpCatalog, McpInstaller
from .oslayout import OsLayout
from .plugins import PluginInstaller
from .profile import Profile
from .prompter import Prompter
from .runner import CommandRunner
from .settings import HookEntry, HookTable, JsonDocument, SettingKeys
from .statem import PYTHON_VERSION, StatemInstaller
from .toolchain import Toolchain

log = logging.getLogger("ml_setup")

NODE_SERVERS_NEED = "node"


class Installer:
    def __init__(self, environment: Environment, runner: CommandRunner, prompter: Prompter, ledger: Ledger):
        self.environment, self.runner, self.prompter, self.ledger = environment, runner, prompter, ledger
        self.layout: OsLayout = environment.layout
        self.toolchain = Toolchain(environment, runner, prompter)
        self.backups = Backups(self.layout.config_dir / "backups")
        self.writer = FileWriter(ledger, prompter, self.backups, self.layout.home, runner.dry_run)
        self.changes: list[str] = []
        self.warnings: list[str] = []

    @property
    def hook_python(self) -> Path:
        return self.layout.venv_python(self.layout.venv)

    # ---- install -------------------------------------------------------------------------------------------------

    def prepare_tools(self, profile: Profile) -> None:
        """Programs first: the rest of the setup calls them."""
        for tool in ("git", "node"):
            self.toolchain.ensure(tool)
        for agent in profile.agents:
            self.toolchain.ensure(agent)
            if not getattr(self.environment, agent).logged_in:
                self._offer_login(agent)
        if profile.github_mcp:
            self.toolchain.ensure("gh")
            if not self.environment.gh_logged_in:
                self.toolchain.login("gh")
        if not self.environment.has("uv"):
            raise RuntimeError("uv не найден: запускай визард через setup.sh / setup.ps1, они его ставят")

    def _offer_login(self, agent: str) -> None:
        title = {"claude": "Claude Code", "codex": "Codex"}[agent]
        if self.prompter.choose(f"login:{agent}", f"{title} установлен, но вход не выполнен. Войти сейчас?",
                                [("login", "Войти сейчас"), ("later", "Позже")], "login") == "login":
            self.toolchain.login(agent)
        if not getattr(self.environment, agent).logged_in:
            self.warnings.append(f"{title}: вход не выполнен; войди позже ({'claude auth login' if agent == 'claude' else 'codex login'})")

    def install(self, profile: Profile, stack: LayerStack) -> None:
        self.prepare_tools(profile)
        self._hook_venv()
        renderer = stack.renderer(profile.template_vars(), profile.layer_answers)
        contents = stack.files(self.layout, renderer)
        wrapper = self.layout.data_dir / "mcp" / "github_mcp.py"
        contents[wrapper] = (MCP_REPOSITORY / "mcp" / "github_mcp.py").read_bytes()
        hook_config = stack.hook_config(renderer)
        config_path = self.layout.config_dir / "hooks.json"
        if hook_config:
            contents[config_path] = (json.dumps(hook_config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        for path, data in sorted(contents.items()):
            self.writer.write(path, data, executable=path.suffix == ".py" and path.parent.name == "hooks")
        self._blocks(profile, {agent: stack.rules_text(renderer, agent) for agent in ("claude", "codex")})
        if profile.uses("claude"):
            self._claude_settings(profile, stack)
        else:
            self._remove_claude_settings()
        self._codex_hooks(profile, stack)
        StatemInstaller(self.layout, self.runner, self.ledger, self.environment.tools["uv"],
                        self.environment.tools["git"]).apply(self.writer)
        statem_wrappers = {self.layout.bin_dir / "statem", self.layout.bin_dir / "statem.cmd"}
        self.writer.remove_unowned(set(contents) | statem_wrappers)
        self.changes += self.writer.changes
        self._mcp(profile)
        if profile.uses("claude"):
            plugins = PluginInstaller(self.environment, self.runner, self.ledger)
            plugins.apply()
            self.changes += plugins.changes

    def _hook_venv(self) -> None:
        if not self.hook_python.exists():
            self.runner.run([self.environment.tools["uv"], "venv", "--quiet", "--python", PYTHON_VERSION, str(self.layout.venv)])
            self.changes.append(f"создан Python для хуков: {self.layout.venv}")

    def _blocks(self, profile: Profile, rules: dict[str, str]) -> None:
        targets = {"claude": self.layout.claude_dir / "CLAUDE.md", "codex": self.layout.codex_dir / "AGENTS.md"}
        for agent, path in targets.items():
            block = ManagedBlock(path)
            if profile.uses(agent) and str(path) not in self.ledger.blocks and block.needs_consent(rules[agent]):
                choice = self.prompter.choose(
                    f"rules_conflict:{agent}",
                    f"В {path} уже есть твои инструкции. Правила сетапа добавятся отдельным блоком в начало; "
                    "если твои правила повторяют сетап, получится дубль.",
                    [("prepend", "Добавить блок сетапа в начало, мое оставить ниже"), ("skip", "Не трогать этот файл")],
                    "prepend",
                )
                if choice == "skip":
                    self.changes.append(f"правила не добавлены, файл оставлен как есть: {path}")
                    continue
            if profile.uses(agent):
                text = block.merged(rules[agent])
                if not path.is_file() or path.read_text(encoding="utf-8") != text:
                    self._write_text(path, text, f"правила обновлены: {path}")
                if str(path) not in self.ledger.blocks:
                    self.ledger.blocks.append(str(path))
            elif str(path) in self.ledger.blocks:
                remaining = block.without_block()
                if remaining is not None:
                    self._write_text(path, remaining, f"правила сетапа убраны из {path}")
                self.ledger.blocks.remove(str(path))

    def _write_text(self, path: Path, text: str, change: str) -> None:
        self.changes.append(change)
        if self.runner.dry_run:
            return
        if path.is_file():
            self.backups.save(path, self.layout.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _hook_entries(self, profile: Profile, stack: LayerStack, agent: str) -> list[HookEntry]:
        directory = (self.layout.claude_dir if agent == "claude" else self.layout.codex_dir) / "hooks"
        python = self.hook_python.as_posix()
        return [HookEntry(hook.event, hook.matcher, f'"{python}" -I -S "{(directory / hook.script).as_posix()}"', hook.timeout)
                for _layer, hook in stack.hooks(profile.agents) if hook.agent == agent]

    @staticmethod
    def _script_paths(entries: list[HookEntry]) -> list[str]:
        """The script each hook runs: a hook installed by hand with another Python runs the same script."""
        return [entry.command.rsplit('"', 2)[-2] for entry in entries]

    def _claude_settings(self, profile: Profile, stack: LayerStack) -> None:
        document = JsonDocument(self.layout.claude_dir / "settings.json")
        table = HookTable(document)
        table.remove([HookEntry.from_dict(item) for item in self.ledger.claude_hooks])
        entries = self._hook_entries(profile, stack, "claude")
        table.remove_scripts(self._script_paths(entries))
        table.add(entries)
        self.ledger.claude_hooks = [entry.as_dict() for entry in entries]
        desired = stack.settings("claude")
        desired.setdefault("permissions", {})["defaultMode"] = profile.permission_mode
        SettingKeys(document, self.ledger.settings.setdefault("claude", {})).apply(desired)
        self._save_json(document, "настройки Claude Code")

    def _remove_claude_settings(self) -> None:
        path = self.layout.claude_dir / "settings.json"
        if not path.is_file() or not (self.ledger.claude_hooks or self.ledger.settings.get("claude")):
            return
        document = JsonDocument(path)
        HookTable(document).remove([HookEntry.from_dict(item) for item in self.ledger.claude_hooks])
        SettingKeys(document, self.ledger.settings.setdefault("claude", {})).remove_all()
        self.ledger.claude_hooks = []
        self.ledger.settings.pop("claude", None)
        self._save_json(document, "настройки сетапа убраны из Claude Code")

    def _codex_hooks(self, profile: Profile, stack: LayerStack) -> None:
        path = self.layout.codex_dir / "hooks.json"
        entries = self._hook_entries(profile, stack, "codex") if profile.uses("codex") else []
        if not entries and not self.ledger.codex_hooks:
            return
        document = JsonDocument(path)
        table = HookTable(document)
        table.remove([HookEntry.from_dict(item) for item in self.ledger.codex_hooks])
        table.remove_scripts(self._script_paths(entries))
        table.add(entries)
        self.ledger.codex_hooks = [entry.as_dict() for entry in entries]
        if self._save_json(document, "хуки Codex") and entries:
            self.warnings.append("Codex спросит подтверждение для новых хуков при первом запуске: это его защита, так и задумано")

    def _save_json(self, document: JsonDocument, label: str) -> bool:
        if not document.changed:
            return False
        self._write_text(document.path, document.text(), f"{label}: {document.path}")
        return True

    def _mcp(self, profile: Profile) -> None:
        github_binary = self.toolchain.github_mcp_server() if profile.github_mcp else None
        servers = McpCatalog().desired(self.environment, profile.optional_mcp, profile.github_mcp, self.hook_python,
                                       github_binary, self.layout.data_dir / "mcp")
        for agent in ("claude", "codex"):
            installer = McpInstaller(agent, self.environment, self.runner, self.ledger, self.prompter)
            if profile.uses(agent):
                installer.apply(servers)
            elif self.ledger.mcp.get(agent) and self.environment.has(agent):
                installer.remove_all()
            self.changes += installer.changes

    # ---- uninstall -----------------------------------------------------------------------------------------------

    def uninstall(self) -> None:
        for agent in ("claude", "codex"):
            if self.ledger.mcp.get(agent) and self.environment.has(agent):
                McpInstaller(agent, self.environment, self.runner, self.ledger, self.prompter).remove_all()
        if self.ledger.plugins and self.environment.has("claude"):
            PluginInstaller(self.environment, self.runner, self.ledger).remove_all()
        self._remove_claude_settings()
        if self.ledger.codex_hooks:
            document = JsonDocument(self.layout.codex_dir / "hooks.json")
            HookTable(document).remove([HookEntry.from_dict(item) for item in self.ledger.codex_hooks])
            self.ledger.codex_hooks = []
            self._save_json(document, "хуки сетапа убраны из Codex")
        for name in list(self.ledger.blocks):
            remaining = ManagedBlock(Path(name)).without_block()
            if remaining is not None:
                self._write_text(Path(name), remaining, f"правила сетапа убраны из {name}")
        self.ledger.blocks = []
        self.writer.remove_unowned(set())
        self.changes += self.writer.changes
        self.ledger.statem = False

    # ---- status --------------------------------------------------------------------------------------------------

    def drift(self) -> list[str]:
        """Files of the setup that were edited or deleted since the last run."""
        found = []
        for name, recorded in sorted(self.ledger.files.items()):
            path = Path(name)
            if not path.is_file():
                found.append(f"удален: {path}")
            elif digest(path.read_bytes()) != recorded:
                found.append(f"изменен вручную: {path}")
        return found
