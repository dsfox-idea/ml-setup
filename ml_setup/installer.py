"""Bringing the machine in line with the profile, and taking the setup back out."""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

from .detect import Environment
from .files import Backups, FileWriter, ManagedBlock, ReplaceQuestion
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
from .skills import ExternalSkills
from .statem import PYTHON_VERSION, StatemInstaller
from .toolchain import Toolchain, ToolchainError

log = logging.getLogger("ml_setup")

AGENT_TITLES = {"claude": "Claude Code", "codex": "Codex"}
LOGIN_HINTS = {"claude": "claude auth login", "codex": "codex login", "gh": "gh auth login"}


class Installer:
    def __init__(self, environment: Environment, runner: CommandRunner, prompter: Prompter, ledger: Ledger):
        self.environment, self.runner, self.prompter, self.ledger = environment, runner, prompter, ledger
        self.layout: OsLayout = environment.layout
        self.toolchain = Toolchain(environment, runner, prompter)
        self.backups = Backups(self.layout.config_dir / "backups")
        self.writer = FileWriter(ledger, prompter, self.backups, self.layout.home, runner.dry_run)
        self.question = ReplaceQuestion(prompter)
        self.changes: list[str] = []
        self.warnings: list[str] = []

    @property
    def hook_python(self) -> Path:
        return self.layout.venv_python(self.layout.venv)

    def _tool(self, name: str) -> str:
        """The program's path; in --dry-run a missing program is only planned, so its name stands in."""
        return self.environment.tools.get(name, name)

    # ---- install -------------------------------------------------------------------------------------------------

    def prepare_tools(self, profile: Profile) -> None:
        """Programs first: the rest of the setup calls them."""
        self.toolchain.ensure("git")
        node_warning = self.toolchain.ensure_node()
        if node_warning:
            self.warnings.append(node_warning)
        for agent in profile.agents:
            self.toolchain.ensure(agent)
            if not getattr(self.environment, agent).logged_in:
                self._offer_login(agent)
        if profile.github_mcp:
            self.toolchain.ensure("gh")
            if not self.environment.gh_logged_in:
                self._login("gh", "GitHub CLI")
            if not self.environment.gh_logged_in and not self.runner.dry_run:
                profile.github_mcp = False
                self.warnings.append(f"GitHub MCP пропущен: вход в GitHub не выполнен. Чтобы подключить, войди "
                                     f"({LOGIN_HINTS['gh']}) и запусти setup снова")
        if not self.environment.has("uv") and not self.runner.dry_run:
            raise RuntimeError("uv не найден: запускай визард через setup.sh / setup.ps1, они его ставят")

    def _offer_login(self, agent: str) -> None:
        title = AGENT_TITLES[agent]
        if self.prompter.choose(f"login:{agent}", f"{title} установлен, но вход не выполнен. Войти сейчас?",
                                [("login", "Войти сейчас"), ("later", "Позже")], "login") == "login":
            self._login(agent, title)
        if not getattr(self.environment, agent).logged_in:
            self.warnings.append(f"{title}: вход не выполнен; войди позже ({LOGIN_HINTS[agent]})")

    def _login(self, tool: str, title: str) -> None:
        """A failed login, or one cancelled with Ctrl+C, is skipped: the rest of the setup does not need it."""
        try:
            self.toolchain.login(tool)
        except ToolchainError as error:
            log.warning("login %s: %s", tool, error)
        except KeyboardInterrupt:
            log.warning("login %s: cancelled", tool)
            print(f"\n{title}: вход пропущен, продолжаю установку.")

    def install(self, profile: Profile, stack: LayerStack) -> None:
        self.prepare_tools(profile)
        self._hook_venv()
        renderer = stack.renderer(profile.template_vars(), profile.layer_answers)
        contents = stack.files(self.layout, renderer, profile.agents)
        contents.update(ExternalSkills(self.layout, self.runner, self.ledger, self._tool("git")).contents(profile.agents))
        wrapper = self.layout.data_dir / "mcp" / "github_mcp.py"
        contents[wrapper] = (MCP_REPOSITORY / "mcp" / "github_mcp.py").read_bytes()
        hook_config = stack.hook_config(renderer)
        if hook_config:
            contents[self.layout.config_dir / "hooks.json"] = (json.dumps(hook_config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        for path, data in sorted(contents.items()):
            self.writer.write(path, data, executable=path.suffix == ".py" and path.parent.name == "hooks")
        self._blocks(profile, {agent: stack.rules_text(renderer, agent) for agent in ("claude", "codex")})
        if profile.uses("claude"):
            self._claude_settings(profile, stack)
        else:
            self._remove_claude_settings()
        self._codex_hooks(profile, stack)
        StatemInstaller(self.layout, self.runner, self.ledger, self._tool("uv"), self._tool("git")).apply(self.writer)
        statem_wrappers = {self.layout.bin_dir / "statem", self.layout.bin_dir / "statem.cmd"}
        self.writer.remove_unowned(set(contents) | statem_wrappers)
        self.changes += self.writer.changes
        self._mcp(profile)
        plugins = PluginInstaller(self.environment, self.runner, self.ledger)
        if profile.uses("claude"):
            plugins.apply()
        elif (self.ledger.plugins or self.ledger.marketplaces) and self.environment.has("claude"):
            plugins.remove_all()
        self.changes += plugins.changes
        self.warnings += plugins.warnings

    def _hook_venv(self) -> None:
        if not self.hook_python.exists():
            created = not self.layout.venv.exists()
            self.runner.run([self._tool("uv"), "venv", "--quiet", "--python", PYTHON_VERSION, str(self.layout.venv)])
            self.changes.append(f"создан Python для хуков: {self.layout.venv}")
            if created and not self.runner.dry_run:
                self.ledger.created(self.layout.venv)

    # ---- rules blocks --------------------------------------------------------------------------------------------

    def _blocks(self, profile: Profile, rules: dict[str, str]) -> None:
        targets = {"claude": self.layout.claude_dir / "CLAUDE.md", "codex": self.layout.codex_dir / "AGENTS.md"}
        for agent, path in targets.items():
            if profile.uses(agent):
                self._put_block(agent, path, rules[agent])
            elif str(path) in self.ledger.blocks:
                self._take_block(path, f"правила сетапа убраны из {path}")

    def _put_block(self, agent: str, path: Path, rules: str) -> None:
        block = ManagedBlock(path)
        state = self.ledger.blocks.get(str(path))
        if state is None:
            if block.needs_consent(rules):
                choice = self.prompter.choose(
                    f"rules_conflict:{agent}",
                    f"В {path} уже есть твои инструкции. Правила сетапа добавятся отдельным блоком в начало; "
                    "если твои правила повторяют сетап, получится дубль.",
                    [("prepend", "Добавить блок сетапа в начало, мое оставить ниже"), ("skip", "Не трогать этот файл")],
                    "prepend",
                )
                if choice == "skip":
                    self.changes.append(f"правила не добавлены, файл оставлен как есть: {path}")
                    return
            state = {"created": not path.exists(), "wrapped": rules.strip() if block.wraps_existing(rules) else None}
        else:
            current = block.content()
            if current is None and path.is_file():
                if not self.question.allows(f"rules:{agent}", f"Блок правил сетапа в {path} удален тобой; вернуть его", "", rules.strip()):
                    self.changes.append(f"блок правил не возвращен: {path}")
                    return
            elif (current is not None and state.get("digest") is not None
                  and digest(current.encode()) != state["digest"] and current != rules.strip()):
                if not self.question.allows(f"rules:{agent}", f"Блок правил сетапа в {path} (ты его правил)", current, rules.strip()):
                    self.changes.append(f"блок правил оставлен с твоими правками: {path}")
                    return
        text = block.merged(rules)
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            self._write_text(path, text, f"правила обновлены: {path}")
        if not self.runner.dry_run:
            self.ledger.blocks[str(path)] = {**state, "digest": digest(rules.strip().encode())}

    def _take_block(self, path: Path, change: str) -> None:
        state = self.ledger.blocks.get(str(path), {})
        remaining = ManagedBlock(path).without_block(state.get("wrapped") or "")
        if remaining is not None:
            if state.get("created") and not remaining.strip():
                self.changes.append(f"удален файл, созданный сетапом: {path}")
                if not self.runner.dry_run:
                    path.unlink()
            else:
                self._write_text(path, remaining, change)
        if not self.runner.dry_run:
            self.ledger.blocks.pop(str(path), None)

    def _write_text(self, path: Path, text: str, change: str) -> None:
        self.changes.append(change)
        if self.runner.dry_run:
            return
        if path.is_file():
            self.backups.save(path, self.layout.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    # ---- settings and hooks --------------------------------------------------------------------------------------

    def _hook_entries(self, profile: Profile, stack: LayerStack, agent: str) -> list[HookEntry]:
        directory = (self.layout.claude_dir if agent == "claude" else self.layout.codex_dir) / "hooks"
        python = self.hook_python.as_posix()
        return [HookEntry(hook.event, hook.matcher, f'"{python}" -I -S "{(directory / hook.script).as_posix()}"', hook.timeout)
                for _layer, hook in stack.hooks(profile.agents) if hook.agent == agent]

    @staticmethod
    def _script_paths(entries: list[HookEntry]) -> list[str]:
        """The script each hook runs: a hook installed by hand with another Python runs the same script."""
        return [entry.command.rsplit('"', 2)[-2] for entry in entries]

    def _replace_hooks(self, table: HookTable, agent: str, previous: list[dict], entries: list[HookEntry]) -> None:
        table.remove([HookEntry.from_dict(item) for item in previous])
        replaced = self.ledger.replaced_hooks.setdefault(agent, [])
        for item in table.remove_scripts(self._script_paths(entries)):
            if item not in replaced:
                replaced.append(item)
        table.add(entries)

    def _claude_settings(self, profile: Profile, stack: LayerStack) -> None:
        document = JsonDocument(self.layout.claude_dir / "settings.json")
        entries = self._hook_entries(profile, stack, "claude")
        self._replace_hooks(HookTable(document), "claude", self.ledger.claude_hooks, entries)
        self.ledger.claude_hooks = [entry.as_dict() for entry in entries]
        desired = stack.settings("claude")
        if profile.permission_mode == "auto":
            desired.setdefault("permissions", {})["defaultMode"] = "auto"
        SettingKeys(document, self.ledger.settings.setdefault("claude", {})).apply(desired)
        self._save_json(document, "настройки Claude Code")

    def _remove_claude_settings(self) -> None:
        path = self.layout.claude_dir / "settings.json"
        if not path.is_file() or not (self.ledger.claude_hooks or self.ledger.settings.get("claude")):
            return
        document = JsonDocument(path)
        table = HookTable(document)
        table.remove([HookEntry.from_dict(item) for item in self.ledger.claude_hooks])
        table.restore(self.ledger.replaced_hooks.pop("claude", []))
        SettingKeys(document, self.ledger.settings.setdefault("claude", {})).remove_all()
        self.ledger.claude_hooks = []
        self.ledger.settings.pop("claude", None)
        self._save_json(document, "настройки сетапа убраны из Claude Code")

    def _codex_hooks(self, profile: Profile, stack: LayerStack) -> None:
        entries = self._hook_entries(profile, stack, "codex") if profile.uses("codex") else []
        if not entries and not self.ledger.codex_hooks:
            return
        document = JsonDocument(self.layout.codex_dir / "hooks.json")
        table = HookTable(document)
        if entries:
            self._replace_hooks(table, "codex", self.ledger.codex_hooks, entries)
        else:
            table.remove([HookEntry.from_dict(item) for item in self.ledger.codex_hooks])
            table.restore(self.ledger.replaced_hooks.pop("codex", []))
        self.ledger.codex_hooks = [entry.as_dict() for entry in entries]
        if self._save_json(document, "хуки Codex") and entries:
            self.warnings.append("Codex спросит подтверждение для новых хуков при первом запуске: это его защита, так и задумано")

    def _save_json(self, document: JsonDocument, label: str) -> bool:
        if not document.changed:
            return False
        self._write_text(document.path, document.text(), f"{label}: {document.path}")
        return True

    # ---- MCP -----------------------------------------------------------------------------------------------------

    def _mcp(self, profile: Profile) -> None:
        github_binary = self.toolchain.github_mcp_server(self.ledger) if profile.github_mcp else None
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
        if (self.ledger.plugins or self.ledger.marketplaces) and self.environment.has("claude"):
            plugins = PluginInstaller(self.environment, self.runner, self.ledger)
            plugins.remove_all()
            self.warnings += plugins.warnings
        self._remove_claude_settings()
        if self.ledger.codex_hooks:
            document = JsonDocument(self.layout.codex_dir / "hooks.json")
            table = HookTable(document)
            table.remove([HookEntry.from_dict(item) for item in self.ledger.codex_hooks])
            table.restore(self.ledger.replaced_hooks.pop("codex", []))
            self.ledger.codex_hooks = []
            self._save_json(document, "хуки сетапа убраны из Codex")
        for name in list(self.ledger.blocks):
            self._take_block(Path(name), f"правила сетапа убраны из {name}")
        self.writer.remove_unowned(set())
        self.changes += self.writer.changes
        for name in reversed(self.ledger.created_paths):
            path = Path(name)
            self.changes.append(f"удалено созданное сетапом: {path}")
            if not self.runner.dry_run:
                shutil.rmtree(path, ignore_errors=True) if path.is_dir() else path.unlink(missing_ok=True)
        if not self.runner.dry_run:
            self.ledger.created_paths = []

    # ---- status --------------------------------------------------------------------------------------------------

    def drift(self) -> list[str]:
        """Setup files, rules blocks, hooks and settings keys edited or deleted since the last run."""
        found = []
        for name, recorded in sorted(self.ledger.files.items()):
            path = Path(name)
            if not path.is_file():
                found.append(f"удален: {path}")
            elif digest(path.read_bytes()) != recorded:
                found.append(f"изменен вручную: {path}")
        for name, state in sorted(self.ledger.blocks.items()):
            content = ManagedBlock(Path(name)).content()
            if content is None:
                found.append(f"блок правил удален: {name}")
            elif state.get("digest") is not None and digest(content.encode()) != state["digest"]:
                found.append(f"блок правил изменен вручную: {name}")
        for path, hooks, keys in ((self.layout.claude_dir / "settings.json", self.ledger.claude_hooks,
                                   self.ledger.settings.get("claude")),
                                  (self.layout.codex_dir / "hooks.json", self.ledger.codex_hooks, None)):
            if not (hooks or keys):
                continue
            try:
                document = JsonDocument(path)
                missing = HookTable(document).missing([HookEntry.from_dict(item) for item in hooks])
                changed = SettingKeys(document, json.loads(json.dumps(keys))).drift() if keys else []
            except (ValueError, OSError, AttributeError, TypeError):
                found.append(f"не читается: {path}")
                continue
            for entry in missing:
                found.append(f"хук удален или изменен вручную: {entry.event} {self._script_paths([entry])[0]} в {path}")
            for key in changed:
                found.append(f"настройка изменена вручную: {key} в {path}")
        return found
