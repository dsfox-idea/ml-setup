"""The whole install in a temporary home: first run, idempotent rerun, reconfiguration and uninstall.

External programs are not run: FakeRunner records the commands and plays the part of `claude mcp` and
`codex mcp` so that a second run can see what the first one added.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
import re
import shlex
import shutil
import subprocess
import tempfile
import tomllib
import unittest
import venv
from pathlib import Path
from unittest import mock

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
import hook_text  # noqa: E402
from test_support import HermeticTest  # noqa: E402

from ml_setup import oslayout  # noqa: E402
from ml_setup.detect import AgentLogin, Environment  # noqa: E402
from ml_setup.files import BLOCK_START, Backups, FileWriter  # noqa: E402
from ml_setup.installer import Installer  # noqa: E402
from ml_setup.layers import Layer, LayerStack  # noqa: E402
from ml_setup.ledger import Journal, Ledger
from ml_setup.mcp import McpInstaller  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.runner import CommandError, CommandRunner, Trial  # noqa: E402
from ml_setup.settings import runs_script  # noqa: E402
from ml_setup.statem import StatemInstaller  # noqa: E402
from ml_setup.steps import SetupStopped, Status  # noqa: E402

WORKPLACE = REPOSITORY / "tests" / "fixtures" / "workplace-layer"
FOREIGN_RULES = "# My rules\n\nTheir rules\n"
FOREIGN_SETTINGS = {"theme": "light", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "their-stop-hook"}]}]}}


class FakeRunner(CommandRunner):
    def __init__(self, home: Path):
        super().__init__(dry_run=False)
        self.home = home
        self.commands: list[list[str]] = []
        self.codex_commands: dict[str, str] = {}
        self.marketplaces: dict[str, str] = {}  # name -> its folder, or its GitHub repository
        self.fail_on: tuple[str, ...] | None = None

    @staticmethod
    def which(name: str) -> str | None:
        return None

    # As Claude Code does: CLAUDE_CONFIG_DIR holds .claude.json too.
    @property
    def claude_dir(self) -> Path:
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.home / ".claude")

    @property
    def claude_json(self) -> Path:
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.home) / ".claude.json"

    @property
    def codex_config(self) -> Path:
        return self.home / ".codex" / "config.toml"

    @property
    def codex_servers(self) -> dict[str, str]:
        """Codex servers: commands added through the CLI, URLs the setup writes to config.toml."""
        text = self.codex_config.read_text(encoding="utf-8") if self.codex_config.is_file() else ""
        urls = {name: table["url"] for name, table in tomllib.loads(text).get("mcp_servers", {}).items() if "url" in table}
        return {**self.codex_commands, **urls}

    def probe(self, argv, timeout=30, shell_env=None):
        if shell_env is not None:  # a new terminal: it finds nothing until its profile has the setup's block
            profile = self.home / ".profile"
            found = profile.is_file() and "# <<< ml-setup <<<" in profile.read_text(encoding="utf-8")
            has = "".join(f"ml-setup:has:{name}\n" for name in re.findall(r"command -v (\S+)", argv[-1])) if found else ""
            return mock.Mock(returncode=0, stdout=f"{has}ml-setup:folder:\n", stderr="")
        if argv[1:] == ["--version"] and Path(argv[0]).name == "node":
            return mock.Mock(returncode=0, stdout="v22.12.0\n", stderr="")
        if argv[1:] in (["--version"], ["-c", ""]) or (argv[1:] == ["--help"] and Path(argv[0]).name == "statem" and Path(argv[0]).is_file()):
            return mock.Mock(returncode=0, stdout="1.0.0\n", stderr="")
        if argv[1:4] == ["plugin", "list", "--json"]:
            path = self.claude_dir / "settings.json"
            enabled = json.loads(path.read_text(encoding="utf-8")).get("enabledPlugins", {}) if path.is_file() else {}
            return mock.Mock(returncode=0, stdout=json.dumps([{"id": name, "enabled": on} for name, on in enabled.items()]), stderr="")
        if argv[1:4] == ["plugin", "marketplace", "list"]:
            listed = [{"name": name, "source": "directory", "path": source} if Path(source).is_absolute() else
                      {"name": name, "source": "github", "repo": source} for name, source in self.marketplaces.items()]
            return mock.Mock(returncode=0, stdout=json.dumps(listed), stderr="")
        if argv[1:4] == ["mcp", "list", "--json"]:
            text = self.codex_config.read_text(encoding="utf-8") if self.codex_config.is_file() else ""
            tokens = {name: table.get("bearer_token_env_var") for name, table in tomllib.loads(text).get("mcp_servers", {}).items()}
            data = [{"name": name, "transport": {"url": value, "bearer_token_env_var": tokens.get(name)}}
                    for name, value in self.codex_servers.items()]
            return mock.Mock(returncode=0, stdout=json.dumps(data), stderr="")
        return None

    def trial(self, argv, text, **_options):
        """Hooks and MCP servers work: tests/test_readiness.py starts real ones."""
        return Trial(0, answered=True)

    def post(self, url, text, **_options):
        return 200, True

    def run(self, argv, **kwargs) -> str:
        self.commands.append(list(argv))
        if self.fail_on and all(word in argv for word in self.fail_on):
            self.fail_on = None
            raise CommandError(f"{' '.join(argv)} exited with 1: simulated failure")
        agent = Path(argv[0]).name
        if argv[1:4] == ["plugin", "marketplace", "add"]:
            self.marketplaces["claude-plugins-official" if argv[4] == "anthropics/claude-plugins-official" else "ml-setup"] = argv[4]
        elif argv[1:4] == ["plugin", "marketplace", "remove"]:
            self.marketplaces.pop(argv[-1], None)
        elif argv[1:3] == ["plugin", "install"]:
            if argv[3].partition("@")[2] not in self.marketplaces:
                raise CommandError(f"{' '.join(argv)} exited with 1: That marketplace hasn't been added.")
            self._plugin(argv[3], True)
            self._installed_version(argv[3])
        elif argv[1:3] == ["plugin", "update"]:
            self._installed_version(argv[3])
        elif argv[1:3] == ["plugin", "uninstall"]:
            self._plugin(argv[3], False)
            self._installed_version(argv[3], remove=True)
        if argv[1:3] == ["mcp", "add"]:
            self._mcp_add(agent, argv)
        elif argv[1:3] == ["mcp", "remove"]:
            self._mcp_remove(agent, argv[-1])
        elif agent == "uv" and argv[1] == "venv":
            python = Path(argv[-1]) / "bin" / "python"
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_text("")
        return ""

    def _installed_version(self, plugin: str, remove: bool = False) -> None:
        """What Claude Code records for an installed plugin: this repository's version of it; nothing once removed."""
        name, _, marketplace = plugin.partition("@")
        source = REPOSITORY / "plugins" / name / ".claude-plugin" / "plugin.json"
        version = json.loads(source.read_text(encoding="utf-8"))["version"] if marketplace == "ml-setup" and source.is_file() else "1.0.0"
        path = self.claude_dir / "plugins" / "installed_plugins.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # missing or broken: written afresh, as Claude Code does
            data = {"version": 2, "plugins": {}}
        if remove:
            if plugin not in data["plugins"]:
                return
            data["plugins"].pop(plugin)
        else:
            data["plugins"][plugin] = [{"scope": "user", "version": version}]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def _plugin(self, plugin: str, enabled: bool) -> None:
        path = self.claude_dir / "settings.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        plugins = data.setdefault("enabledPlugins", {})
        if enabled:
            plugins[plugin] = True
        else:
            plugins.pop(plugin, None)
            if not plugins:
                data.pop("enabledPlugins")
        path.write_text(json.dumps(data))

    def _mcp_add(self, agent: str, argv: list[str]) -> None:
        if agent == "codex":
            self.codex_commands[argv[3]] = " ".join(argv[argv.index("--") + 1:])
            return
        path = self.claude_json
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if "--transport" in argv:
            name, url = argv[7:9]
            entry = {"type": "http", "url": url}
            if argv[9:10] == ["--header"]:  # last: the option takes every word after it
                entry["headers"] = dict([argv[10].split(": ", 1)])
        else:
            separator = argv.index("--")
            name, command = argv[separator - 1], argv[separator + 1:]
            entry = {"command": command[0], "args": command[1:]}
        data.setdefault("mcpServers", {})[name] = entry
        path.write_text(json.dumps(data))

    def _mcp_remove(self, agent: str, name: str) -> None:
        if agent == "codex":
            self.codex_commands.pop(name, None)
            if self.codex_config.is_file():
                text = self.codex_config.read_text(encoding="utf-8")
                self.codex_config.write_text(re.sub(rf"\n*\[mcp_servers\.{re.escape(name)}\]\n[^\[]*", "\n", text), encoding="utf-8")
            return
        path = self.claude_json
        data = json.loads(path.read_text(encoding="utf-8"))
        data["mcpServers"].pop(name, None)
        path.write_text(json.dumps(data))

    def ran(self, *words: str) -> bool:
        return any(all(word in command for word in words) for command in self.commands)


class InstallerBase(HermeticTest):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / ".config"), "CODEX_HOME": str(self.home / ".codex"),
                                                "SHELL": "/bin/sh"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.layout = OsLayout(self.home, "linux")
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "CLAUDE.md").write_text(FOREIGN_RULES, encoding="utf-8")
        (self.home / ".claude" / "settings.json").write_text(json.dumps(FOREIGN_SETTINGS), encoding="utf-8")
        self.runner = FakeRunner(self.home)
        self.ledger = Ledger()

    def environment(self) -> Environment:
        environment = Environment(self.layout)
        environment.tools = {name: f"/usr/bin/{name}" for name in ("git", "node", "uv", "claude", "codex", "gh", "bwrap", "socat")}
        environment.claude = environment.codex = AgentLogin(True, True)
        environment.gh_logged_in = True
        environment.refresh = lambda runner: None
        return environment

    def profile(self, agents: list[str], workplace: bool) -> Profile:
        return Profile(agents=agents, name="Ann", personal_email="a@example.org", address_form="female",
                       github_mcp=False, permission_mode="auto", other_vendor_review=True,
                       layers=[str(WORKPLACE)] if workplace else [],
                       layer_answers={"sample-workplace": {"login": "ann"}} if workplace else {},
                       mode="classic", codex_mode="classic")  # the classic hooks are what these tests check

    def install(self, profile: Profile, answers: dict | None = None) -> Installer:
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in profile.layers]],
                           profile.language)  # as cli.SetupCommand.stack builds it
        installer = Installer(self.environment(), self.runner, AnswersPrompter(answers or {}), self.ledger)
        installer.install(profile, stack)
        return installer

    def uninstall(self) -> Installer:
        installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        installer.uninstall()
        return installer

    def read(self, relative: str) -> str:
        return (self.home / relative).read_text(encoding="utf-8")

    def settings(self) -> dict:
        return json.loads(self.read(".claude/settings.json"))

    def hook_commands(self, data: dict) -> list[str]:
        return [hook["command"] for groups in data.get("hooks", {}).values() for group in groups for hook in group["hooks"]]


class ChangeKindTest(InstallerBase):
    """Whether a step changed anything comes from the kind of each change, never from its wording."""

    def test_every_change_of_a_run_has_a_kind(self):
        from ml_setup.changes import Change

        profile = self.profile(["claude", "codex"], workplace=True)
        recorded = [change for installer in (self.install(profile), self.install(profile), self.uninstall())
                    for change in installer.changes + installer.writer.changes]
        self.assertTrue(recorded)
        self.assertEqual([change for change in recorded if not isinstance(change, Change)], [])


class HookCommandTest(InstallerBase):
    def test_hooks_run_in_utf8_mode_on_every_os(self):
        # -I ignores PYTHONUTF8: without -X utf8 a hook on Windows writes the ANSI code page and crashes on Russian.
        self.install(self.profile(["claude"], False))
        commands = [command for command in self.hook_commands(self.settings()) if '"' in command]
        self.assertTrue(commands)
        for command in commands:
            with self.subTest(command=command):
                self.assertIn('" -X utf8 -I -S "', command)


class HooksStayInPlaceTest(InstallerBase):
    """An install puts right only the hooks that are not as the setup wrote them. The order of the table is not the
    setup's: another tool or the person may change it, and Codex asks to confirm hooks after every rewrite."""

    FILES = (".claude/settings.json", ".codex/hooks.json")

    def setUp(self):
        super().setUp()
        self.profile_ = self.profile(["claude", "codex"], workplace=True)
        self.install(self.profile_)

    def table(self, name: str) -> dict:
        return json.loads(self.read(name))

    def write(self, name: str, data: dict) -> None:
        (self.home / name).write_text(json.dumps(data, indent=4), encoding="utf-8")

    def reorder(self) -> dict[str, str]:
        """Every table turned around, with a hook of the person's among the setup's; the texts written."""
        for name in self.FILES:
            data = self.table(name)
            for groups in data["hooks"].values():
                groups.reverse()
                for group in groups:
                    group["hooks"].reverse()
                    group["hooks"].insert(1, {"type": "command", "command": "mine-in-the-middle"})
            data["hooks"] = dict(reversed(data["hooks"].items()))
            self.write(name, data)
        return {name: self.read(name) for name in self.FILES}

    def hooks(self, name: str) -> list[tuple]:
        return sorted((event, group.get("matcher", ""), hook["command"], hook.get("timeout", 0))
                      for event, groups in self.table(name)["hooks"].items() for group in groups for hook in group["hooks"])

    def test_a_table_in_another_order_is_not_written_again(self):
        texts = self.reorder()
        installer = self.install(self.profile_)
        self.assertEqual({name: self.read(name) for name in self.FILES}, texts)
        self.assertFalse([warning for warning in installer.warnings if "Codex спросит" in warning])
        self.uninstall()
        for name in self.FILES:
            left = {command for _event, _matcher, command, _timeout in self.hooks(name)}
            self.assertEqual(left - {"their-stop-hook"}, {"mine-in-the-middle"}, name)

    def test_only_the_damaged_hook_is_put_again(self):
        def drop(group, hook):
            group["hooks"].remove(hook)

        def retime(_group, hook):
            hook["timeout"] = 1

        def extend(_group, hook):
            hook["async"] = True

        def repeat(group, hook):
            group["hooks"].append(dict(hook))

        def rematch(group, _hook):
            group["matcher"] = "Edited"

        for damage in (drop, retime, extend, repeat, rematch):
            for name in self.FILES:
                with self.subTest(damage=damage.__name__, file=name):
                    self.reorder()
                    whole = self.hooks(name)
                    data = self.table(name)
                    event, group = next((event, group) for event, groups in data["hooks"].items() for group in groups
                                        if group.get("matcher") and sum("ml-setup" in hook["command"] for hook in group["hooks"]) == 1)
                    victim = next(hook for hook in group["hooks"] if "ml-setup" in hook["command"])
                    command = victim["command"]
                    damage(group, victim)
                    self.write(name, data)

                    def others(table):
                        return [(at, hook) for at, groups in table["hooks"].items() for one in groups for hook in one["hooks"]
                                if (at, hook["command"]) != (event, command)]

                    self.install(self.profile_)
                    after = self.table(name)
                    self.assertEqual(others(after), others(data), "the other hooks keep their places")
                    ours = [item for item in whole if "ml-setup" in item[2]]
                    self.assertEqual([item for item in self.hooks(name) if "ml-setup" in item[2]], ours)
                    self.assertNotIn("async", json.dumps(after))

    def test_a_run_killed_after_the_write_leaves_every_hook(self):
        # The record then holds a hook twice: as it was before that run and as the file has it now.
        texts = {name: self.read(name) for name in self.FILES}
        for hooks in (self.ledger.claude_hooks, self.ledger.codex_hooks):
            hooks[:0] = [{**hook, "timeout": hook["timeout"] + 1} for hook in hooks]
        self.install(self.profile_)
        self.assertEqual({name: self.read(name) for name in self.FILES}, texts)

    def test_an_identical_hook_from_before_the_setup_comes_back(self):
        mine = self.ledger.claude_hooks[0]
        self.uninstall()
        hook = {"type": "command", "command": mine["command"], "timeout": mine["timeout"]}
        group = {"matcher": mine["matcher"], "hooks": [hook]} if mine["matcher"] else {"hooks": [hook]}
        self.write(".claude/settings.json", {"hooks": {mine["event"]: [group]}})
        self.install(self.profile_)
        self.install(self.profile_)
        self.uninstall()
        self.assertEqual(self.settings()["hooks"], {mine["event"]: [group]})


class CodexHookCommandTest(InstallerBase):
    """Codex on Windows runs a hook with PowerShell, which takes a quoted first word for a string: every hook written
    as `"python" script` ended with exit code 1."""

    real_programs = ("pwsh", "powershell")

    def entries(self, home: str, platform: str = "win32", agent: str = "codex") -> list:
        """The hook entries of an install for a person with this home folder."""
        self.layout = OsLayout(Path(home), platform)
        profile = self.profile([agent], False)
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")], profile.language)
        installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        with mock.patch.dict(os.environ, {"CODEX_HOME": f"{home}/.codex"}):
            entries = installer._hook_entries(profile, stack, agent)
        self.assertTrue(entries)
        return entries

    def test_codex_on_windows_gets_a_command_powershell_reads(self):
        for home, start in (("C:/Users/ann", "C:/Users/ann/.local/share/ml-setup/venv/Scripts/python.exe -X utf8 -I -S "),
                            ("C:/Users/Ann Lee", '& "C:/Users/Ann Lee/.local/share/ml-setup/venv/Scripts/python.exe" -X utf8 -I -S ')):
            for entry in self.entries(home):
                with self.subTest(command=entry.command):
                    self.assertTrue(entry.command.startswith(start))
                    script = Installer.script_paths([entry])[0]
                    self.assertTrue(script.startswith(f"{home}/.codex/hooks/"))
                    self.assertTrue(runs_script({"command": entry.command}, [script], Path(home)))

    def test_the_other_hook_commands_keep_the_quoted_python(self):
        for home, platform, agent, python in (("C:/Users/ann", "win32", "claude", "Scripts/python.exe"),
                                              ("/home/ann", "linux", "codex", "bin/python"),
                                              ("/Users/ann", "darwin", "codex", "bin/python")):
            for entry in self.entries(home, platform, agent):
                with self.subTest(command=entry.command):
                    self.assertTrue(entry.command.startswith(f'"{home}/.local/share/ml-setup/venv/{python}" -X utf8 -I -S "'))

    def test_an_update_replaces_the_quoted_hooks(self):
        def commands() -> list[str]:
            path = self.home / ".codex/hooks.json"
            return self.hook_commands(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else []

        profile = self.profile(["codex"], False)
        self.install(profile)
        quoted = commands()
        python = self.layout.venv_python(self.layout.venv).as_posix()
        self.assertTrue(all(command.startswith(f'"{python}" ') for command in quoted))
        with mock.patch.object(OsLayout, "codex_hook_python", lambda layout: python):
            self.install(profile)
        self.assertEqual(commands(), [command.replace(f'"{python}"', python) for command in quoted])
        self.assertFalse(self.ledger.replaced_hooks.get("codex"))
        self.uninstall()
        self.assertEqual(commands(), [])

    @unittest.skipUnless(sys.platform == "win32", "PowerShell as Codex starts it on Windows")
    def test_powershell_runs_the_command_and_passes_its_input(self):
        shells = [found for found in map(shutil.which, self.real_programs) if found]
        self.assertTrue(shells)
        for name in (*HomeNameTest.HOMES, *HomeNameTest.HOSTILE):
            entry = self.entries((self.home / name).as_posix())[0]
            HomeNameTest.python(self.layout.venv)
            script = Path(Installer.script_paths([entry])[0])
            script.parent.mkdir(parents=True)
            script.write_text("import sys; print(sys.stdin.read().strip(), sys.flags.utf8_mode)", encoding="utf-8")
            for shell in shells:
                with self.subTest(home=name, shell=shell):
                    done = subprocess.run([shell, "-NoProfile", "-Command", entry.command], input="payload", text=True,
                                          encoding="utf-8", errors="replace", capture_output=True, timeout=60)
                    self.assertEqual((done.returncode, done.stdout.strip()), (0, "payload 1"), done.stderr)


class HomeNameTest(InstallerBase):
    """A home folder may hold characters a shell acts on inside double quotes: `$Lee` of C:/Users/Ann$Lee was expanded
    to nothing and the hook did not start."""

    real_programs = ("sh", "git")
    entries = CodexHookCommandTest.entries
    HOMES = ("Ann$Lee", "Ann`Lee", "Ann Lee", "O'Brien $x", "O'Brien", "ann", "O\u2019Brien $x", "Ann \u201cL\u201d", "a''b", "a''b\u2019$'")
    # PowerShell takes typographic quotes for quotes: the name would end the string and go on as a command.
    HOSTILE = ("A$\u2019; echo INJECTED; echo \u2019", "A\u201d; echo INJECTED; echo \u201c")

    def git_bash(self) -> str | None:
        """What runs Claude Code's hooks: sh, on Windows Git's own (its folder is not on PATH)."""
        git = shutil.which("git")
        own = Path(git).parent.parent / "bin" / "bash.exe" if git and os.name == "nt" else Path("/none")
        return str(own) if own.is_file() else shutil.which("sh")

    @staticmethod
    def python(venv_folder: Path) -> None:
        # venv refuses a folder with the separator of PATH in its name (`;` on Windows); nothing here puts it on PATH.
        with mock.patch.object(os, "pathsep", "\0"):
            venv.create(venv_folder, symlinks=os.name != "nt")

    def test_sh_runs_every_hook_command(self):
        platform, shell = "win32" if os.name == "nt" else "linux", self.git_bash()
        if shell is None:
            self.skipTest("no sh on this machine")
        for name in (*self.HOMES, *self.HOSTILE):
            for agent in ("claude",) if platform == "win32" else ("claude", "codex"):
                with self.subTest(home=name, agent=agent):
                    home = self.home / name
                    entry = self.entries(home.as_posix(), platform, agent)[0]
                    if not self.layout.venv.exists():
                        self.python(self.layout.venv)
                    script = Path(Installer.script_paths([entry])[0])
                    script.parent.mkdir(parents=True)
                    script.write_text("import sys; print(sys.stdin.read().strip(), sys.flags.utf8_mode)", encoding="utf-8")
                    done = subprocess.run([shell, "-c", entry.command], input="payload", text=True, capture_output=True, timeout=60)
                    self.assertEqual((done.returncode, done.stdout.strip()), (0, "payload 1"), done.stderr)

    def test_the_statem_command_starts(self):
        shell = self.git_bash()
        if shell is None:
            self.skipTest("no sh on this machine")
        for name in (*self.HOMES, *self.HOSTILE):
            with self.subTest(home=name):
                layout = OsLayout(self.home / name, "win32" if os.name == "nt" else "linux")
                ledger = Ledger()
                writer = FileWriter(ledger, AnswersPrompter({}), Backups(self.home / "backups"), layout.home, dry_run=False)
                StatemInstaller(layout, FakeRunner(layout.home), ledger, "uv", "git").apply(writer)
                shutil.rmtree(layout.statem_venv, ignore_errors=True)
                self.python(layout.statem_venv)
                cli = layout.claude_dir / "statem" / "statem_cli.py"
                cli.parent.mkdir(parents=True)
                cli.write_text("import sys; print(sys.argv[1:])")
                # As a line for the shell: Git Bash takes the apostrophes out of an argument of its own without spaces.
                line = f'{shlex.quote((layout.bin_dir / "statem").as_posix())} cur "a b"'
                done = subprocess.run([shell, "-c", line], text=True, capture_output=True, timeout=60)
                self.assertEqual((done.returncode, done.stdout.strip()), (0, "['cur', 'a b']"), done.stderr)

    def test_the_setup_reads_its_own_commands_back(self):
        for name in self.HOMES:
            for platform, agent in (("win32", "codex"), ("win32", "claude"), ("linux", "codex"), ("linux", "claude")):
                home = f"C:/Users/{name}" if platform == "win32" else f"/home/{name}"
                for entry in self.entries(home, platform, agent):
                    with self.subTest(command=entry.command):
                        script = Installer.script_paths([entry])[0]
                        self.assertTrue(script.startswith(f"{home}/.{agent}/hooks/"), script)
                        self.assertTrue(runs_script({"command": entry.command}, [script], Path(home)))
                        self.assertTrue(runs_script({"command": f'"/usr/bin/python3" "{script}"'}, [script], Path(home)), "as before")
                        self.assertFalse(runs_script({"command": f"guard.sh && {entry.command}"}, [script], Path(home)))

    def test_a_hook_of_another_folder_is_the_persons(self):
        """`''` is one apostrophe only inside PowerShell's single quotes: here it names the folder O''Brien."""
        script = "/home/O'Brien/.claude/hooks/g.py"
        for command in ("python3 \"/home/O''Brien/.claude/hooks/g.py\"", "python3 '/home/O''Brien/.claude/hooks/g.py'"):
            with self.subTest(command=command):
                self.assertFalse(runs_script({"command": command}, [script], Path("/home/O'Brien")))

    def test_the_hooks_quote_a_path_for_powershell_as_the_setup_does(self):
        for name in (*self.HOMES, *self.HOSTILE):
            with self.subTest(home=name):
                self.assertEqual(hook_text.quoted(name), oslayout.quoted(name, powershell=True))

    def test_powershell_is_given_single_quotes_only_where_double_ones_expand(self):
        for name, spelled in (("Ann$Lee", "'C:/Users/Ann$Lee"), ("Ann`Lee", "'C:/Users/Ann`Lee"), ("O'Brien $x", "'C:/Users/O''Brien $x"),
                              ("Ann Lee", '"C:/Users/Ann Lee'), ("O'Brien", '"C:/Users/O\'Brien')):
            with self.subTest(home=name):
                command = self.entries(f"C:/Users/{name}")[0].command
                self.assertTrue(command.startswith(f"& {spelled}/.local/share/ml-setup/venv/Scripts/python.exe{spelled[0]} -X utf8 -I -S {spelled}/.codex/hooks/"), command)
                line = self.layout.runnable("python3 ~/.claude/hooks/env_keys.py --add X")
                self.assertEqual(line, f"uv run --no-project --python {spelled}/.local/share/ml-setup/venv/Scripts/python.exe{spelled[0]} "
                                       f"python {spelled}/.claude/hooks/env_keys.py{spelled[0]} --add X")


class SupersededHookTest(InstallerBase):
    """A layer names the hooks its own replace (a guard installed by hand before the layer had one): the install
    takes them out of the agent's settings and uninstall puts them back."""

    def test_a_superseded_hook_comes_back_when_its_layer_goes(self):
        old = {"type": "command", "command": f"/usr/bin/python3 -I -S {self.home}/.claude/hooks/old_workplace_guard.py"}
        settings = json.loads(self.read(".claude/settings.json"))
        settings["hooks"]["PreToolUse"] = [{"matcher": "", "hooks": [old]}]
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.profile(["claude"], workplace=True))
        self.install(self.profile(["claude"], workplace=False))
        self.assertIn(old["command"], self.hook_commands(self.settings()))

    def test_a_superseded_hook_goes_and_comes_back(self):
        old = {"type": "command", "command": f"/usr/bin/python3 -I -S {self.home}/.claude/hooks/old_workplace_guard.py"}
        settings = json.loads(self.read(".claude/settings.json"))
        settings["hooks"]["PreToolUse"] = [{"matcher": "", "hooks": [old]}]
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.profile(["claude"], workplace=True))
        self.assertNotIn(old["command"], self.hook_commands(self.settings()))
        self.uninstall()
        self.assertIn(old["command"], self.hook_commands(self.settings()))
        self.assertIn("their-stop-hook", self.hook_commands(self.settings()))


    def test_the_core_takes_out_the_publication_hook_it_merged_into_review_gate(self):
        # An older setup or a hand install registered codex_publish_gate.py; review_gate.py does its work now.
        old = {"type": "command", "command": f"python3 -I -S {self.home}/.claude/hooks/codex_publish_gate.py", "timeout": 900}
        settings = json.loads(self.read(".claude/settings.json"))
        settings["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [old]}]
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.install(self.profile(["claude"], workplace=False))
        self.assertNotIn(old["command"], self.hook_commands(self.settings()))
        self.uninstall()
        self.assertIn(old["command"], self.hook_commands(self.settings()))

class ForeignBlockTest(InstallerBase):
    """Other tools keep their own blocks in CLAUDE.md between their markers (a desktop app: app-core). They
    stay in the file through install and uninstall; only the person's own text goes to .bak and back."""

    TOOL = "<!-- app-core:start -->\nThe app's rules {version}\n<!-- app-core:end -->\n"

    def rules_file(self, text: str) -> Path:
        path = self.home / ".claude" / "CLAUDE.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_tools_block_stays_and_the_persons_text_goes_to_bak(self):
        original = "# My rules\n\nmine\n\n" + self.TOOL.format(version=1)
        path = self.rules_file(original)
        self.install(self.profile(["claude"], workplace=False))
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(BLOCK_START))
        self.assertIn(self.TOOL.format(version=1), text)
        self.assertNotIn("mine", text)
        self.assertEqual(self.read(".claude/CLAUDE.md.bak"), original)
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        self.assertFalse((self.home / ".claude/CLAUDE.md.bak").exists())

    def test_the_tools_update_of_its_block_survives_uninstall(self):
        path = self.rules_file("mine\n\n" + self.TOOL.format(version=1))
        self.install(self.profile(["claude"], workplace=False))
        path.write_text(path.read_text(encoding="utf-8").replace("rules 1", "rules 2"), encoding="utf-8")
        self.install(self.profile(["claude"], workplace=False))
        self.assertIn(self.TOOL.format(version=2), path.read_text(encoding="utf-8"))
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8"), "mine\n\n" + self.TOOL.format(version=2))

    def test_a_block_the_tool_removed_does_not_come_back(self):
        path = self.rules_file("mine\n\n" + self.TOOL.format(version=1))
        self.install(self.profile(["claude"], workplace=False))
        path.write_text(path.read_text(encoding="utf-8").replace(self.TOOL.format(version=1), ""), encoding="utf-8")
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8"), "mine\n")

    def test_the_persons_own_text_comes_back_byte_for_byte(self):
        original = "mine\n\n\n\nmore of mine\n\n\n" + self.TOOL.format(version=1) + "\n\n"
        path = self.rules_file(original)
        self.install(self.profile(["claude"], workplace=False))
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_a_tool_block_at_the_end_without_a_line_break_comes_back_as_it_was(self):
        original = "mine\n\n" + self.TOOL.format(version=1).rstrip("\n")
        path = self.rules_file(original)
        self.install(self.profile(["claude"], workplace=False))
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_a_tool_block_removed_from_the_middle_keeps_the_lines_around_it(self):
        path = self.rules_file("first line\n" + self.TOOL.format(version=1) + "last line\n")
        self.install(self.profile(["claude"], workplace=False))
        path.write_text(path.read_text(encoding="utf-8").replace(self.TOOL.format(version=1), ""), encoding="utf-8")
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8"), "first line\nlast line\n")

    def test_two_blocks_of_one_tool_both_stay_and_come_back(self):
        first = "<!-- tool:start -->\none\n<!-- tool:end -->\n"
        second = "<!-- tool:start -->\ntwo\n<!-- tool:end -->\n"
        original = "mine\n\n" + first + "\nmiddle\n\n" + second
        path = self.rules_file(original)
        self.install(self.profile(["claude"], workplace=False))
        text = path.read_text(encoding="utf-8")
        self.assertIn(first, text)
        self.assertIn(second, text)
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_one_of_two_tool_blocks_removed_is_not_brought_back(self):
        first = "<!-- tool:start -->\none\n<!-- tool:end -->\n"
        second = "<!-- tool:start -->\ntwo\n<!-- tool:end -->\n"
        path = self.rules_file("mine\n\n" + first + "\n" + second)
        self.install(self.profile(["claude"], workplace=False))
        path.write_text(path.read_text(encoding="utf-8").replace(first, ""), encoding="utf-8")
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8").count("<!-- tool:start -->"), 1)

    def test_a_file_of_tool_blocks_alone_needs_no_bak(self):
        original = self.TOOL.format(version=1)
        path = self.rules_file(original)
        self.install(self.profile(["claude"], workplace=False))
        self.assertFalse((self.home / ".claude/CLAUDE.md.bak").exists())
        self.assertIn(original, path.read_text(encoding="utf-8"))
        self.uninstall()
        self.assertEqual(path.read_text(encoding="utf-8"), original)


class FailedMcpAddTest(InstallerBase):
    def test_a_server_whose_add_failed_is_not_on_record_as_the_setups(self):
        self.runner.fail_on = ("mcp", "add", "playwright")
        with self.assertRaises(SetupStopped):
            self.install(self.profile(["claude"], workplace=False))
        self.assertNotIn("playwright", self.ledger.mcp.get("claude", []))


class DroppedServersTest(InstallerBase):
    DROPPED = {"chrome-devtools": "npx -y chrome-devtools-mcp@latest --no-usage-statistics --no-performance-crux",
               "excalidraw": "https://mcp.excalidraw.com", "figma": "https://mcp.figma.com/mcp"}

    def test_an_update_removes_the_servers_the_setup_no_longer_ships_and_keeps_the_persons(self):
        profile = self.profile(["claude", "codex"], workplace=False)
        self.install(profile)
        for name, signature in self.DROPPED.items():
            address = ["--transport", "http", name, signature] if signature.startswith("http") else [name, "--", *signature.split()]
            self.runner.run(["claude", "mcp", "add", "--scope", "user", *address])
            self.runner.codex_commands[name] = signature
            for agent in ("claude", "codex"):
                self.ledger.mcp[agent].append(name)
        self.ledger.mcp_adopted["claude"].append("figma")  # the person had it before the setup
        self.runner.codex_commands["own"] = "own-server"
        self.install(profile)
        self.assertEqual(set(json.loads(self.read(".claude.json"))["mcpServers"]), {"context7", "playwright", "figma"})
        self.assertEqual(set(self.runner.codex_servers), {"context7", "playwright", "own"})
        for agent in ("claude", "codex"):
            self.assertEqual(set(self.ledger.mcp[agent]), {"context7", "playwright"})
        self.assertEqual(self.ledger.mcp_adopted["claude"], [])

    def test_a_server_list_that_fails_once_leaves_the_removal_to_the_next_run(self):
        profile = self.profile(["codex"], workplace=False)
        self.install(profile)
        self.runner.codex_commands.update(self.DROPPED)
        self.ledger.mcp["codex"].extend(self.DROPPED)
        listing = self.runner.probe
        for name, answer in (("no answer", None), ("an error", mock.Mock(returncode=1, stdout="", stderr="busy")),
                             ("not JSON", mock.Mock(returncode=0, stdout="busy", stderr=""))):
            with self.subTest(name):
                self.runner.probe = lambda argv, timeout=30, answer=answer, **_options: (
                    answer if argv[1:4] == ["mcp", "list", "--json"] else listing(argv, timeout))
                installer = self.install(profile)
                self.assertLessEqual(set(self.DROPPED), set(self.ledger.mcp["codex"]))
                (warning,) = [warning for warning in installer.warnings if "MCP" in warning]
                self.assertIn("figma", warning)
                self.assertIn("список серверов не прочитан", warning)
                self.assertFalse([change for change in installer.changes if "figma" in change], "not a server of the person")
        self.runner.probe = listing
        self.install(profile)
        self.assertEqual(set(self.runner.codex_servers), {"context7", "playwright"})
        self.assertEqual(set(self.ledger.mcp["codex"]), {"context7", "playwright"})

    def with_dropped_servers(self, profile: Profile) -> None:
        self.install(profile)
        self.runner.codex_commands.update(self.DROPPED)
        self.ledger.mcp["codex"].extend(self.DROPPED)

    def test_a_server_that_cannot_be_removed_stops_neither_the_install_nor_its_other_servers(self):
        profile = self.profile(["claude", "codex"], workplace=False)
        self.with_dropped_servers(profile)
        self.runner.fail_on = ("mcp", "remove", "figma")
        installer = self.install(profile)
        self.assertEqual(set(self.runner.codex_servers), {"context7", "playwright", "figma"})
        self.assertEqual(set(self.ledger.mcp["codex"]), {"context7", "playwright", "figma"})
        (warning,) = [warning for warning in installer.warnings if "MCP" in warning]
        self.assertIn("simulated failure", warning)
        self.assertIn("codex mcp remove figma", warning)
        self.assertTrue(self.ledger.package, "the install went through")
        self.assertFalse([warning for warning in self.install(profile).warnings if "MCP" in warning])
        self.assertNotIn("figma", self.runner.codex_servers)

    def test_a_retry_of_the_step_forgets_the_removal_that_failed_before(self):
        profile = self.profile(["codex"], workplace=False)
        self.with_dropped_servers(profile)
        self.runner.codex_commands.pop("playwright")
        real, failing = self.runner.run, ["figma", "playwright"]

        def run(argv, **options):
            if argv[1:2] == ["mcp"] and failing and failing[0] in argv:
                raise CommandError(f"{failing.pop(0)}: simulated failure")
            return real(argv, **options)

        with mock.patch.object(self.runner, "run", run):
            installer = self.install(profile, {"failure:mcp": "retry"})
        self.assertEqual(failing, [])
        self.assertFalse([warning for warning in installer.warnings if "MCP" in warning])
        self.assertNotIn("figma", self.runner.codex_servers)

    def test_a_github_server_no_longer_chosen_is_removed_by_its_own_step_once(self):
        profile = self.profile(["codex"], workplace=False)
        self.install(profile)
        self.runner.codex_commands["github"] = "github-mcp"
        self.ledger.mcp["codex"].append("github")
        self.runner.fail_on = ("mcp", "remove", "github")
        installer = self.install(profile)
        self.assertEqual(len([warning for warning in installer.warnings if "MCP" in warning]), 1)
        self.assertIn("github", self.ledger.mcp["codex"], "the warning and the record say the same")
        self.assertIn("github", self.runner.codex_servers)
        self.install(profile)
        self.assertNotIn("github", {*self.runner.codex_servers, *self.ledger.mcp["codex"]})

    def test_the_servers_of_an_agent_that_was_dropped_stay_on_record_until_they_are_removed(self):
        both, claude = self.profile(["claude", "codex"], workplace=False), self.profile(["claude"], workplace=False)
        listing = self.runner.probe
        for name in ("no list", "a failed command"):
            with self.subTest(name):
                self.install(both)
                if name == "no list":
                    self.runner.probe = lambda argv, timeout=30, **_options: None if argv[1:3] == ["mcp", "list"] else listing(argv, timeout)
                else:
                    self.runner.fail_on = ("mcp", "remove", "playwright")
                installer = self.install(claude)
                self.assertIn("playwright", self.ledger.mcp["codex"])
                self.assertEqual(len([warning for warning in installer.warnings if "MCP" in warning]), 1)
                self.runner.probe = listing
                self.install(claude)
                self.assertEqual(self.runner.codex_servers, {})
                self.assertNotIn("codex", self.ledger.mcp)

    def test_uninstall_goes_on_past_a_server_it_cannot_remove(self):
        self.install(self.profile(["claude", "codex"], workplace=False))
        self.runner.fail_on = ("mcp", "remove", "playwright")
        installer = self.uninstall()
        self.assertEqual(self.read(".claude/CLAUDE.md"), FOREIGN_RULES)
        self.assertEqual(self.ledger.mcp, {"claude": ["playwright"]})
        self.assertIn("claude mcp remove --scope user playwright", "\n".join(installer.warnings))
        self.uninstall()
        self.assertEqual(self.ledger.mcp, {})
        self.assertEqual(json.loads(self.read(".claude.json"))["mcpServers"], {})

    def test_an_unreadable_claude_config_keeps_the_servers_on_record(self):
        (self.home / ".claude.json").write_text("{broken", encoding="utf-8")
        self.ledger.mcp["claude"] = ["figma"]
        McpInstaller("claude", self.environment(), self.runner, self.ledger, AnswersPrompter({})).apply([])
        self.assertEqual(self.ledger.mcp["claude"], ["figma"])


class ForeignFolderTest(InstallerBase):
    def test_a_folder_of_the_person_where_the_setup_would_clone_or_make_a_venv_survives_uninstall(self):
        folders = [self.layout.statem_source, self.layout.statem_venv]
        for folder in folders:
            folder.mkdir(parents=True)
            (folder / "mine.txt").write_text("mine", encoding="utf-8")
        try:
            self.install(self.profile(["claude"], workplace=False))
        except SetupStopped:
            pass
        self.uninstall()
        for folder in folders:
            self.assertTrue((folder / "mine.txt").is_file(), f"{folder} was taken for the setup's and removed")


class ReadOnlyTest(InstallerBase):
    """Git makes its packs read-only: Windows deletes no such file, other systems none in a read-only folder."""

    def pack(self, clone: Path | None = None) -> Path:
        pack = (clone or self.layout.statem_source) / ".git" / "objects" / "pack" / "pack-1.pack"
        pack.parent.mkdir(parents=True)
        pack.write_bytes(b"pack")
        return pack

    def test_what_is_read_only_is_removed_too_and_a_link_leads_nowhere(self):
        pack, outside = self.pack(), self.home / "mine.txt"
        outside.write_text("mine", encoding="utf-8")
        outside.chmod(0o400)
        if os.name != "nt":
            (pack.parent / "link").symlink_to(outside)
        pack.chmod(0o400)
        pack.parent.chmod(0o500)
        above = self.layout.statem_source.parent
        above.chmod(0o755)
        rights = above.stat().st_mode
        Journal(self.ledger, self.home, False).remove(self.layout.statem_source)
        self.assertFalse(self.layout.statem_source.exists())
        self.assertEqual(above.stat().st_mode, rights, "the folder above keeps its rights")
        self.assertFalse(outside.stat().st_mode & 0o200, "a file behind a link is not touched")

    def test_what_an_uninstall_left_of_the_clone_stops_no_install(self):
        clones = [self.layout.statem_source, self.layout.data_dir / "skills" / "code-review-skill"]
        packs = [self.pack(clone) for clone in clones]
        self.install(self.profile(["codex"], workplace=False))
        for clone, pack in zip(clones, packs, strict=True):
            self.assertTrue(self.runner.ran("clone", str(clone)), clone)
            self.assertFalse(pack.exists())
            self.assertIn(str(clone), self.ledger.created_paths)

    def test_a_folder_with_a_file_of_the_person_is_kept(self):
        pack = self.pack()
        (self.layout.statem_source / "mine.txt").write_text("mine", encoding="utf-8")
        self.install(self.profile(["claude"], workplace=False))
        self.assertTrue(pack.exists())


class SymlinkTest(InstallerBase):
    def test_settings_and_rules_kept_as_links_stay_links(self):
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        for name in ("settings.json", "CLAUDE.md"):
            target = dotfiles / name
            target.write_bytes((self.home / ".claude" / name).read_bytes())
            (self.home / ".claude" / name).unlink()
            (self.home / ".claude" / name).symlink_to(target)
        self.install(self.profile(["claude"], workplace=False))
        self.uninstall()
        for name in ("settings.json", "CLAUDE.md"):
            self.assertTrue((self.home / ".claude" / name).is_symlink(), f"{name} is no longer a link")
        self.install(self.profile(["claude"], workplace=False))
        (dotfiles / "CLAUDE.md.part").write_text("cut short", encoding="utf-8")  # what a killed write leaves there
        self.uninstall()
        self.assertFalse((dotfiles / "CLAUDE.md.part").exists())
        self.assertEqual((dotfiles / "CLAUDE.md").read_text(encoding="utf-8"), FOREIGN_RULES)


@unittest.skipIf(os.name == "nt", "POSIX modes")
class KeptModeTest(InstallerBase):
    def test_rules_only_their_owner_reads_stay_so_in_the_bak_and_after_uninstall(self):
        rules = self.home / ".claude" / "CLAUDE.md"
        rules.chmod(0o600)
        self.install(self.profile(["claude"], workplace=False))
        self.assertEqual((self.home / ".claude" / "CLAUDE.md.bak").stat().st_mode & 0o777, 0o600)
        self.uninstall()
        self.assertEqual(rules.stat().st_mode & 0o777, 0o600)

    def test_a_settings_file_only_its_owner_reads_stays_so(self):
        settings = self.home / ".claude" / "settings.json"
        settings.chmod(0o600)
        self.install(self.profile(["claude"], workplace=False))
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        self.uninstall()
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)


class NativeReplacedHookTest(InstallerBase):
    """native registers none of the setup's hooks, and the person's hooks the install replaced stay out as well: they
    run the setup's own scripts (another Python, the same file) or a script a layer superseded. Uninstall brings them
    back; the person's other hooks stay in every mode."""

    def setUp(self):
        super().setUp()
        self.replaced = [f"/usr/bin/python3 -I -S {self.home}/.claude/hooks/phase_context.py",
                         f"python3 -I -S {self.home}/.claude/hooks/codex_publish_gate.py"]
        settings = json.loads(self.read(".claude/settings.json"))
        settings["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [{"type": "command", "command": command}
                                                                         for command in self.replaced]}]
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.profile_ = self.profile(["claude"], workplace=False)
        self.install(self.profile_)

    def switch(self, mode: str) -> None:
        self.profile_.mode = mode
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")], self.profile_.language)
        Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger).switch(self.profile_, stack)

    def assert_replaced_out(self) -> None:
        commands = self.hook_commands(self.settings())
        for command in self.replaced:
            self.assertNotIn(command, commands)
        self.assertIn("their-stop-hook", commands)

    def test_native_keeps_them_out_and_uninstall_brings_them_back(self):
        self.switch("native")
        self.assert_replaced_out()
        ours = [command for command in self.hook_commands(self.settings()) if "ml-setup" in command]
        self.assertEqual(["typed_command.py" in command for command in ours], [True], "the one core hook of every mode")
        self.switch("classic")
        self.assert_replaced_out()
        self.switch("native")
        self.uninstall()
        commands = self.hook_commands(self.settings())
        for command in self.replaced + ["their-stop-hook"]:
            self.assertIn(command, commands)

    def test_a_hook_of_another_script_with_the_same_name_stays_in_native(self):
        foreign = f"python3 {self.home}/team/review_gate.py"
        settings = self.settings()
        settings["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": [{"type": "command", "command": foreign}]})
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.switch("native")
        self.assertIn(foreign, self.hook_commands(self.settings()))

    def test_a_native_switch_takes_out_what_an_older_one_brought_back(self):
        self.switch("native")
        # What an older version left: the replaced hooks back in the settings and none left in the ledger.
        settings = self.settings()
        settings["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [{"type": "command", "command": command}
                                                                         for command in self.replaced]}]
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.ledger.replaced_hooks["claude"] = []
        self.switch("native")
        self.assert_replaced_out()
        self.uninstall()
        self.assertIn(self.replaced[1], self.hook_commands(self.settings()))


class RestoredModeTest(InstallerBase):
    def test_a_replaced_executable_of_the_person_comes_back_executable(self):
        statem = self.home / ".local" / "bin" / "statem"
        statem.parent.mkdir(parents=True)
        statem.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        statem.chmod(0o755)
        self.install(self.profile(["claude"], workplace=False))
        self.uninstall()
        self.assertEqual(statem.read_text(encoding="utf-8"), "#!/bin/sh\necho mine\n")
        self.assertTrue(os.access(statem, os.X_OK))


class WindowsInstallTest(InstallerBase):
    """What the agents on Windows are given: they run commands in Git Bash and in PowerShell."""

    def setUp(self):
        super().setUp()
        self.layout = OsLayout(self.home, "win32")

    def test_statem_is_found_by_git_bash_and_by_powershell(self):
        self.install(self.profile(["claude"], workplace=False))
        self.assertIn("%*", self.read(".local/bin/statem.cmd"))
        script = self.read(".local/bin/statem")
        self.assertTrue(script.startswith("#!/bin/sh\n"))
        self.assertIn((self.home / ".venvs/statem/Scripts/python.exe").as_posix(), script)
        self.uninstall()
        self.assertEqual(list((self.home / ".local/bin").glob("statem*")), [])

    def test_the_texts_name_the_python_of_the_hooks(self):
        python = (self.home / ".local/share/ml-setup/venv/Scripts/python.exe").as_posix()
        for mode in ("classic", "native"):
            profile = self.profile(["claude", "codex"], workplace=False)
            profile.mode = mode
            self.install(profile)
            for name in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".claude/phases/review.md", ".claude/skills/review-pr/SKILL.md",
                         ".claude/statem/dev-task.yaml"):
                with self.subTest(mode=mode, name=name):
                    text = self.read(name)
                    self.assertNotRegex(text, r"python3? ~/")
                    self.assertIn(f"{python} {(self.home / '.claude/hooks').as_posix()}/", text)
            self.assertIn(f"{python} {(self.home / '.codex/hooks/env_keys.py').as_posix()}", self.read(".codex/AGENTS.md"))

    def test_a_yaml_file_of_a_layer_in_another_encoding_is_copied_as_it_is(self):
        folder = self.home / "layer"
        (folder / "files").mkdir(parents=True)
        content = "key: значение\n".encode("cp1251")
        (folder / "files" / "a.yaml").write_bytes(content)
        (folder / "layer.json").write_text(json.dumps({"name": "theirs", "files": [{"from": "files", "to": "claude:theirs"}]}), encoding="utf-8")
        installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        installer.install(self.profile(["claude"], workplace=False), LayerStack([Layer.load(REPOSITORY / "layers" / "core"), Layer.load(folder)]))
        self.assertEqual((self.home / ".claude/theirs/a.yaml").read_bytes(), content)

    def test_the_commands_take_the_hooks_python_where_python3_is_missing(self):
        for home, python in (("/home/ann", "/home/ann/.local/share/ml-setup/venv/bin/python"),
                             ("/home/ann b", "'/home/ann b/.local/share/ml-setup/venv/bin/python'")):
            layout, text = OsLayout(Path(home), "linux"), "run `python3 ~/.claude/hooks/env_keys.py --add X`, python3 -m venv"
            with mock.patch.object(oslayout, "python3_runs", return_value=False):
                self.assertEqual(layout.runnable(text), f"run `{python} ~/.claude/hooks/env_keys.py --add X`, python3 -m venv")
            with mock.patch.object(oslayout, "python3_runs", return_value=True):
                self.assertEqual(layout.runnable(text), text)

    @unittest.skipIf(os.name == "nt", "Windows never takes python3")
    def test_the_python_of_uv_is_not_the_machines_python3(self):
        own, machine = self.home / "uv-python", self.home / "usr"
        for folder in (own, machine):
            (folder / "bin").mkdir(parents=True)
        (own / "bin" / "python3").write_text("#!/bin/sh\n")
        (own / "bin" / "python3").chmod(0o755)

        def runs(*folders: Path) -> bool:
            with mock.patch.dict(os.environ, {"UV": "/bin/uv", "PATH": os.pathsep.join(str(folder / "bin") for folder in folders)}), \
                    mock.patch.object(sys, "prefix", str(own)):
                return oslayout.python3_runs()
        self.assertFalse(runs(own, machine))
        self.assertFalse(runs(machine, own), "detect.py puts another git's folder first where /usr/bin/git is a stub")
        self.assertTrue(runs(own, machine, own), "uv took the machine's own Python")

    def test_a_home_the_shells_split_is_quoted_behind_uv(self):
        for home in ("C:/Users/Ann B", "C:/Users/O'Brien"):
            command = OsLayout(Path(home), "win32").runnable("python3 ~/.claude/hooks/env_keys.py --add X")
            self.assertEqual(command, f'uv run --no-project --python "{home}/.local/share/ml-setup/venv/Scripts/python.exe" python '
                                      f'"{home}/.claude/hooks/env_keys.py" --add X')


class CodexHomeTest(InstallerBase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(oslayout, "python3_runs", return_value=True))

    def test_the_texts_name_the_folder_codex_really_has(self):
        for folder in ("codex-home", "codex home"):
            for mode in ("classic", "native"):
                with self.subTest(folder=folder, mode=mode), \
                        mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / folder)}):
                    profile = self.profile(["claude", "codex"], workplace=False)
                    profile.mode = profile.codex_mode = mode
                    self.install(profile)
                    rules = self.read(f"{folder}/AGENTS.md")
                    command = re.search(r"`(python3 [^`]*env_keys\.py'?)", rules)[1]
                    _python, script = shlex.split(command)
                    self.assertEqual(Path(script), self.home / folder / "hooks/env_keys.py")
                    self.assertTrue(Path(script).is_file())
                    for text in (rules, self.read(".claude/phases/review.md")):
                        self.assertNotIn("~/.codex/", text)

    def test_a_new_site_of_the_browser_is_asked_for_in_every_mode(self):
        """Of the rules that match Codex takes the strictest: an approval of the whole browser command does not cover `allow`."""
        path = "codex home/rules/ml-setup-browser.rules"
        for mode in ("classic", "native", "fast"):
            with self.subTest(mode=mode), mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / "codex home")}):
                profile = self.profile(["claude", "codex"], workplace=False)
                profile.mode = profile.codex_mode = mode
                self.install(profile)
                rules = []
                exec(self.read(path), {"prefix_rule": lambda pattern, decision: rules.append((pattern, decision))})  # the file reads as Python
                (pattern, decision), = rules
                self.assertEqual((decision, pattern[0], pattern[2]), ("prompt", ["python3", "python"], "allow"))
                self.assertEqual(set(pattern[1]), {
                    "~/.claude/skills/browser/browser.py", (self.home / ".claude/skills/browser/browser.py").as_posix(),
                    "~/.codex/skills/browser/browser.py", (self.home / "codex home/skills/browser/browser.py").as_posix()})
                command = re.search(r"`B` below stands for `python3 ([^`]+)`", self.read("codex home/skills/browser/SKILL.md"))[1]
                self.assertIn(shlex.split(command)[0], pattern[1], "the command the skill gives")
                self.assertEqual(len(pattern[1]), 4)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / "codex home")}):
            self.uninstall()
        self.assertFalse((self.home / path).exists())

    def test_a_command_rule_names_a_linked_folder_by_both_its_names(self):
        real, link = self.home / "real", self.home / "link"
        real.mkdir()
        try:
            link.symlink_to(real, target_is_directory=True)
        except OSError:  # Windows without the right to make one
            self.skipTest("no links here")
        marked = '"<codex_dir>/a.py"'
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(link)}):
            said = json.loads(f"[{self.layout.full_paths(marked)}]")
        self.assertEqual(said, [(link / "a.py").as_posix(), (real.resolve() / "a.py").as_posix()])

    def test_the_command_rules_of_another_layer_stay_as_written(self):
        rule = 'prefix_rule(pattern = ["python3", "~/.claude/hooks/tool.py"], decision = "forbidden")\n'
        self.assertEqual(self.layout.full_paths(rule), rule)

    def test_the_texts_stay_as_written_for_the_usual_folder(self):
        text = "python3 ~/.codex/hooks/env_keys.py <file>, ~/.codex/skills/a/SKILL.md, ~/.codex-other/x"
        self.assertEqual(self.layout.runnable(text), text)
        with mock.patch.dict(os.environ, {"CODEX_HOME": "/srv/codex"}):
            self.assertEqual(self.layout.runnable(text), "python3 /srv/codex/hooks/env_keys.py <file>, /srv/codex/skills/a/SKILL.md, ~/.codex-other/x")
            self.assertIn(" /srv/codex/skills/a/SKILL.md,", OsLayout(self.home, "win32").runnable(text))


class InstallerTest(InstallerBase):
    def test_full_cycle(self):
        self.install(self.profile(["claude", "codex"], workplace=True))

        claude_rules = self.read(".claude/CLAUDE.md")
        self.assertTrue(claude_rules.startswith(BLOCK_START))
        self.assertNotIn("Their rules", claude_rules, "the person's own file goes to .bak, not under the setup's rules")
        self.assertEqual(self.read(".claude/CLAUDE.md.bak"), FOREIGN_RULES)
        self.assertIn("ann", claude_rules)
        self.assertIn(BLOCK_START, self.read(".codex/AGENTS.md"))
        self.assertIn("PUB-4.", self.read(".claude/phases/publish.md"))
        self.assertTrue((self.home / ".claude/phases/corporate.md").is_file())
        self.assertFalse((self.home / ".claude/hooks/test_phase_context.py").exists())
        commands = self.hook_commands(self.settings())
        self.assertIn("their-stop-hook", commands)
        for script in ("phase_context.py", "statem_stop.py", "workplace_gate.py", "review_gate.py",
                       "shell_quoting.py"):
            self.assertTrue(any(script in command for command in commands), script)
        self.assertEqual(self.settings()["permissions"]["defaultMode"], "auto")
        self.assertIn("Bash(vcsx push *)", self.settings()["permissions"]["allow"])
        # The person confirms each merge: the review gate leaves `gh pr merge` to this question in Claude Code.
        self.assertIn("Bash(gh pr merge *)", self.settings()["permissions"]["ask"])
        config = json.loads(self.read(".config/ml-setup/hooks.json"))
        self.assertEqual(config["workplace_roots"], ["~/work/ann"])
        self.assertTrue((self.home / ".local/bin/statem").is_file())
        self.assertEqual(set(json.loads(self.read(".claude.json"))["mcpServers"]), {"context7", "playwright"})
        self.assertEqual(set(self.runner.codex_servers), {"context7", "playwright"})
        self.assertTrue(self.runner.ran("plugin", "install", "bg-watch@ml-setup"))
        self.assertTrue(self.runner.ran("plugin", "install", "task-pane@ml-setup"))
        self.assertEqual(self.settings()["tui"], "fullscreen")
        # No Claude trailer in commits and no "Generated with Claude Code" in PRs, by setting rather than by memory.
        self.assertEqual(self.settings()["attribution"], {"commit": "", "pr": "", "sessionUrl": False})
        self.assertTrue((self.home / ".codex/skills/use-statem/SKILL.md").is_file())

        snapshot = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file() and ".config/ml-setup/backups" not in str(path)
                    and path.name != "ledger.json"}
        before = len(self.runner.commands)
        rerun = self.install(self.profile(["claude", "codex"], workplace=True))
        self.assertEqual([change for change in rerun.changes if "MCP" in change or "создан" in change or "обновлен" in change], [])
        after = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file() and ".config/ml-setup/backups" not in str(path)
                    and path.name != "ledger.json"}
        self.assertEqual(after, snapshot)
        self.assertFalse(any(command[1:3] == ["mcp", "add"] for command in self.runner.commands[before:]))

        self.install(self.profile(["claude"], workplace=False))
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())
        self.assertFalse((self.home / ".codex/skills/use-statem/SKILL.md").exists())
        self.assertFalse((self.home / ".claude/phases/corporate.md").exists())
        self.assertNotIn("PUB-4.", self.read(".claude/phases/publish.md"))
        # The workplace layer's hook settings left with it; the hooks keep reading the setup's language.
        self.assertEqual(json.loads(self.read(".config/ml-setup/hooks.json")), {"language": "ru"})
        commands = self.hook_commands(self.settings())
        self.assertFalse(any("workplace_gate.py" in command for command in commands))
        self.assertNotIn("Bash(vcsx push *)", self.settings()["permissions"]["allow"])
        self.assertEqual(self.runner.codex_servers, {})

        self.uninstall()
        self.assertEqual(self.read(".claude/CLAUDE.md"), FOREIGN_RULES)
        self.assertFalse((self.home / ".claude/CLAUDE.md.bak").exists())
        self.assertEqual(self.settings(), FOREIGN_SETTINGS)
        self.assertFalse((self.home / ".claude/phases/plan.md").exists())
        self.assertEqual(json.loads(self.read(".claude.json"))["mcpServers"], {})
        self.assertEqual(self.ledger.files, {})

    def test_setup_installed_by_hand_is_taken_over_without_duplicates(self):
        script = (self.home / ".claude/hooks/phase_context.py").as_posix()
        manual = {"enabledPlugins": {"bg-watch@my-local": True},
                  "hooks": {"SessionStart": [{"matcher": "startup|compact",
                                              "hooks": [{"type": "command", "command": f"/usr/bin/python3 -I -S {script}"}]}]}}
        (self.home / ".claude/settings.json").write_text(json.dumps(manual), encoding="utf-8")
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        answers = AnswersPrompter({})
        installer = Installer(self.environment(), self.runner, answers, self.ledger)
        installer.install(self.profile(["claude"], workplace=False), stack)
        commands = self.hook_commands(self.settings())
        self.assertEqual(sum(script in command for command in commands), 4)
        self.assertFalse(any(command.startswith("/usr/bin/python3") for command in commands))
        self.assertFalse(self.runner.ran("plugin", "install", "bg-watch@ml-setup"))
        self.assertEqual(self.read(".claude/CLAUDE.md.bak"), FOREIGN_RULES)

    def test_hand_edited_setup_file_is_asked_about_and_kept(self):
        self.install(self.profile(["claude"], workplace=False))
        plan = self.home / ".claude/phases/plan.md"
        plan.write_text("my own planning rules", encoding="utf-8")
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        Installer(self.environment(), self.runner, AnswersPrompter({"conflict": "keep"}), self.ledger).install(self.profile(["claude"], False), stack)
        self.assertEqual(plan.read_text(encoding="utf-8"), "my own planning rules")

    def test_dry_run_changes_nothing(self):
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        runner = CommandRunner(dry_run=True)
        runner.which = lambda name: None
        runner.probe = FakeRunner(self.home).probe
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        installer = Installer(self.environment(), runner, AnswersPrompter({}), Ledger())
        installer.install(self.profile(["claude", "codex"], workplace=False), stack)
        self.assertTrue(installer.changes)
        self.assertTrue(runner.planned)
        after = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        self.assertEqual(after, before)


class RestoreTest(InstallerBase):
    """What the person had before the setup comes back on uninstall, also after a failed run."""

    def test_settings_survive_a_run_that_failed_midway(self):
        (self.home / ".claude/settings.json").write_text(json.dumps({"permissions": {"defaultMode": "acceptEdits"}}), encoding="utf-8")
        self.runner.fail_on = ("mcp", "add", "playwright")
        with self.assertRaises(SetupStopped):
            self.install(self.profile(["claude"], workplace=False))
        self.ledger = Ledger.load(self.layout.config_dir) if (self.layout.config_dir / "ledger.json").exists() else self.ledger
        self.install(self.profile(["claude"], workplace=False))
        self.uninstall()
        self.assertEqual(self.settings(), {"permissions": {"defaultMode": "acceptEdits"}})

    def test_replaced_file_comes_back_and_identical_file_stays(self):
        plan = self.home / ".claude/phases/plan.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("MY PLAN RULES", encoding="utf-8")
        agent = self.home / ".claude/agents/statem-runbook-reviewer.md"
        agent.parent.mkdir(parents=True)
        agent.write_bytes((REPOSITORY / "layers/core/agents/statem-runbook-reviewer.md").read_bytes())
        self.install(self.profile(["claude"], workplace=False), {"conflict": "backup"})
        self.assertNotEqual(plan.read_text(encoding="utf-8"), "MY PLAN RULES")
        self.uninstall()
        self.assertEqual(plan.read_text(encoding="utf-8"), "MY PLAN RULES")
        self.assertTrue(agent.is_file())

    def test_hand_installed_hooks_come_back(self):
        script = (self.home / ".claude/hooks/statem_stop.py").as_posix()
        mine = {"type": "command", "command": f"/usr/bin/python3 {script}"}
        (self.home / ".claude/settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [mine]}]}}), encoding="utf-8")
        self.install(self.profile(["claude"], workplace=False))
        self.assertNotIn(mine["command"], self.hook_commands(self.settings()))
        self.uninstall()
        self.assertEqual(self.settings(), {"hooks": {"Stop": [{"hooks": [mine]}]}})

    def test_own_mcp_server_and_plugin_stay_after_uninstall(self):
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": {"context7": {"type": "http", "url": "https://mcp.context7.com/mcp"}}}))
        settings = {"enabledPlugins": {"bg-watch@ml-setup": True}}
        (self.home / ".claude/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        self.runner.marketplaces["ml-setup"] = str(REPOSITORY / "plugins")
        self.install(self.profile(["claude"], workplace=False))
        self.uninstall()
        self.assertIn("context7", json.loads(self.read(".claude.json"))["mcpServers"])
        self.assertEqual(self.settings(), settings)
        self.assertIn("ml-setup", self.runner.marketplaces)

    def test_codex_only_setup_leaves_claude_alone_and_has_the_shared_tools(self):
        self.install(self.profile(["codex"], workplace=False))
        self.assertIn(BLOCK_START, self.read(".codex/AGENTS.md"))
        self.assertEqual(self.read(".claude/CLAUDE.md"), FOREIGN_RULES)
        self.assertEqual(self.settings(), FOREIGN_SETTINGS)
        self.assertFalse((self.home / ".claude.json").exists())
        self.assertFalse(self.runner.ran("plugin"))
        self.assertEqual(set(self.runner.codex_servers), {"context7", "playwright"})
        codex_hooks = self.hook_commands(json.loads(self.read(".codex/hooks.json")))
        self.assertTrue(any("review_gate.py" in command for command in codex_hooks))
        for command in codex_hooks:
            self.assertTrue(Path(command.rsplit('"', 2)[-2]).is_file(), command)
        # codex mcp add --url waits for a browser login on servers that offer OAuth.
        self.assertFalse(self.runner.ran("mcp", "add", "--url"))
        for relative in (".claude/phases/plan.md", ".claude/hooks/review_evidence.py", ".claude/hooks/review_checklist.md",
                         ".claude/statem/dev-task.yaml", ".local/bin/statem", ".codex/skills/use-statem/SKILL.md"):
            self.assertTrue((self.home / relative).is_file(), relative)
        self.uninstall()
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())
        self.assertEqual(self.runner.codex_servers, {})
        self.assertEqual(self.settings(), FOREIGN_SETTINGS)

    def test_a_skipped_github_login_leaves_github_mcp_waiting_and_the_setup_goes_on(self):
        # Ctrl+C skips the sign-in; a sign-in that fails is a failed optional step, skipped without a person.
        for failure, status in ((KeyboardInterrupt(), Status.SKIPPED_BY_CHOICE),
                                (CommandError("gh auth login exited with 1"), Status.SKIPPED_AFTER_FAILURE)):
            with self.subTest(failure=type(failure).__name__):
                self.runner.commands.clear()
                run = self.runner.run

                def login_fails(argv, **kwargs):
                    if argv[1:3] == ["auth", "login"]:
                        raise failure
                    return run(argv, **kwargs)

                environment = self.environment()
                environment.gh_logged_in = False
                profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org", github_mcp=True)
                stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
                installer = Installer(environment, self.runner, AnswersPrompter({"login": "login"}), self.ledger)
                with mock.patch.object(self.runner, "run", login_fails):
                    results = dict((step.key, result) for step, result in installer.install(profile, stack))
                self.assertEqual(results["logins"].status, status)
                self.assertTrue(profile.github_mcp, "the choice stays: the next run connects it after a login")
                self.assertEqual(results["github_mcp"].status, Status.SKIPPED_BY_CHOICE)
                self.assertIn("gh auth login", results["github_mcp"].hint)
                self.assertNotIn("github", json.loads(self.read(".claude.json"))["mcpServers"])
                self.assertFalse(self.runner.ran("release", "download"))
                self.assertIn(BLOCK_START, self.read(".claude/CLAUDE.md"))

    def test_created_rules_file_goes_and_wrapped_rules_come_back(self):
        (self.home / ".claude/CLAUDE.md").unlink()
        self.install(self.profile(["claude", "codex"], workplace=False))
        rules = (self.home / ".codex/AGENTS.md").read_text(encoding="utf-8")
        self.uninstall()
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())
        inner = rules.split("<!-- ml-setup:start -->\n", 1)[1].split("\n<!-- ml-setup:end -->", 1)[0]
        (self.home / ".codex/AGENTS.md").write_text(inner + "\n\nmy notes\n", encoding="utf-8")
        self.ledger = Ledger()
        self.install(self.profile(["codex"], workplace=False))
        self.uninstall()
        # The person's notes after the hand-installed rules sent the whole file to .bak; it comes back as it was.
        self.assertEqual((self.home / ".codex/AGENTS.md").read_text(encoding="utf-8"), inner + "\n\nmy notes\n")

    def test_deleted_rules_block_is_asked_about(self):
        self.install(self.profile(["claude"], workplace=False))
        path = self.home / ".claude/CLAUDE.md"
        path.write_text(FOREIGN_RULES, encoding="utf-8")
        self.install(self.profile(["claude"], workplace=False), {"conflict": "keep"})
        self.assertEqual(path.read_text(encoding="utf-8"), FOREIGN_RULES)

    def test_edited_rules_block_is_asked_about(self):
        self.install(self.profile(["claude"], workplace=False))
        path = self.home / ".claude/CLAUDE.md"
        path.write_text(path.read_text(encoding="utf-8").replace("# A. ", "# A (edited). "), encoding="utf-8")
        installer = Installer(self.environment(), self.runner, AnswersPrompter({"conflict": "keep"}), self.ledger)
        installer.install(self.profile(["claude"], workplace=False), LayerStack([Layer.load(REPOSITORY / "layers" / "core")]))
        self.assertIn("# A (edited). ", path.read_text(encoding="utf-8"))
        self.assertTrue(any("блок правил изменен" in line for line in installer.drift()))

    def test_status_reports_hand_edits_to_settings_and_hooks(self):
        installer = self.install(self.profile(["claude"], workplace=False))
        self.assertEqual(installer.drift(), [])
        settings = self.settings()
        event = self.ledger.claude_hooks[0]["event"]
        retimed = next(hook for hook in self.ledger.claude_hooks if hook["event"] != event)
        for group in settings["hooks"][retimed["event"]]:
            for hook in group["hooks"]:
                if hook["command"] == retimed["command"]:
                    hook["timeout"] += 1
        settings["permissions"]["defaultMode"] = "default"
        settings["permissions"]["allow"].remove("Grep")
        settings["skillListingBudgetFraction"] = 0.05
        del settings["hooks"][event]
        path = self.home / ".claude/settings.json"
        path.write_text(json.dumps(settings), encoding="utf-8")
        drift = installer.drift()
        self.assertIn(f"настройка изменена вручную: permissions.defaultMode в {path}", drift)
        self.assertIn(f"настройка изменена вручную: permissions.allow в {path}", drift)
        self.assertFalse(any("skillListingBudgetFraction" in line for line in drift))
        self.assertTrue(any(line.startswith(f"хук удален или изменен вручную: {event} ") for line in drift))
        self.assertTrue(any(line.startswith(f"хук удален или изменен вручную: {retimed['event']} ") for line in drift))
        self.ledger.settings["claude"].pop("added")
        ledger_before = json.dumps(dataclasses.asdict(self.ledger), sort_keys=True)
        installer.drift()
        self.assertEqual(json.dumps(dataclasses.asdict(self.ledger), sort_keys=True), ledger_before)
        for broken in ("{broken", "[]", '{"hooks": []}', '{"hooks": {"Stop": ["text"]}}'):
            path.write_text(broken, encoding="utf-8")
            self.assertIn(f"не читается: {path}", installer.drift(), broken)
        if os.name != "nt" and os.geteuid() != 0:
            path.write_text("{}", encoding="utf-8")
            path.chmod(0)
            try:
                self.assertIn(f"не читается: {path}", installer.drift())
            finally:
                path.chmod(0o600)

    def test_usual_confirmations_leave_default_mode_unset(self):
        profile = self.profile(["claude"], workplace=False)
        profile.permission_mode = "default"
        self.install(profile)
        self.assertNotIn("defaultMode", self.settings().get("permissions", {}))

    def test_plugin_removal_problems_do_not_stop_uninstall(self):
        self.install(self.profile(["claude"], workplace=False))
        self.runner.fail_on = ("plugin", "uninstall")
        installer = self.uninstall()
        self.assertTrue(installer.warnings)
        self.assertEqual(len(self.ledger.plugins), 1, "the one that is still there")
        self.uninstall()
        self.assertEqual((self.ledger.plugins, self.ledger.marketplaces), ([], []))


class PartialRunTest(InstallerBase):
    """Things a failed run did are on record, and broken installs are repaired by the next run."""

    def test_servers_added_before_a_failure_are_not_taken_for_the_persons(self):
        self.runner.fail_on = ("mcp", "add", "playwright")
        with self.assertRaises(SetupStopped):
            self.install(self.profile(["claude"], workplace=False))
        self.install(self.profile(["claude"], workplace=False))
        self.assertEqual(self.ledger.mcp_adopted.get("claude", []), [])
        self.uninstall()
        self.assertEqual(json.loads(self.read(".claude.json"))["mcpServers"], {})

    def test_a_plugin_the_setup_dropped_stays_its_own_until_it_is_removed(self):
        # plan-pane, installed by an earlier setup, was replaced by task-pane: a failed removal is tried again.
        profile = self.profile(["claude"], workplace=False)
        self.install(profile)
        self.runner._plugin("plan-pane@ml-setup", True)
        self.ledger.plugins.append("plan-pane@ml-setup")
        self.runner.fail_on = ("plugin", "uninstall", "plan-pane@ml-setup")
        self.install(profile)
        self.assertIn("plan-pane@ml-setup", self.ledger.plugins)
        self.assertIn("plan-pane@ml-setup", self.settings().get("enabledPlugins", {}))
        self.install(profile)
        self.assertNotIn("plan-pane@ml-setup", self.ledger.plugins)
        self.assertNotIn("plan-pane@ml-setup", self.settings().get("enabledPlugins", {}))

    def installed_plugins(self) -> Path:
        return self.home / ".claude/plugins/installed_plugins.json"

    def set_installed_version(self, plugin: str, version: str) -> None:
        data = json.loads(self.installed_plugins().read_text(encoding="utf-8"))
        data["plugins"][plugin] = [{"scope": "user", "version": version}]
        self.installed_plugins().write_text(json.dumps(data))

    def updates(self) -> list[str]:
        return [command[3] for command in self.runner.commands if command[1:3] == ["plugin", "update"]]

    def test_a_newer_plugin_in_this_repository_reaches_the_installed_copy(self):
        profile = self.profile(["claude"], workplace=False)
        self.install(profile)
        self.assertEqual(self.updates(), [], "a fresh install needs no update")
        self.set_installed_version("task-pane@ml-setup", "0.0.1")
        result = self.install(profile)
        self.assertEqual(self.updates(), ["task-pane@ml-setup"])
        version = json.loads((REPOSITORY / "plugins/task-pane/.claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertIn(f"плагин task-pane обновлен до {version}", result.changes)
        before = len(self.updates())
        self.install(profile)
        self.assertEqual(len(self.updates()), before, "the same version again: nothing to update")

    def test_a_dry_run_shows_the_update_it_plans(self):
        profile = self.profile(["claude"], workplace=False)
        self.install(profile)
        self.set_installed_version("task-pane@ml-setup", "0.0.1")
        self.runner.dry_run = True
        self.runner._installed_version = lambda plugin, remove=False: None  # a dry run changes no record
        result = self.install(profile)
        self.assertEqual(self.updates()[-1:], ["task-pane@ml-setup"])
        version = json.loads((REPOSITORY / "plugins/task-pane/.claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertIn(f"плагин task-pane обновлен до {version}", result.changes)
        self.assertFalse(any("другой копии" in warning for warning in result.warnings), result.warnings)
        self.assertEqual(json.loads(self.installed_plugins().read_text(encoding="utf-8"))["plugins"]["task-pane@ml-setup"][0]["version"], "0.0.1")

    def test_a_plugin_version_that_cannot_be_told_is_updated_and_a_failed_update_is_a_warning(self):
        profile = self.profile(["claude"], workplace=False)
        self.install(profile)
        self.installed_plugins().write_text("not json")
        self.runner.fail_on = ("plugin", "update", "task-pane@ml-setup")
        result = self.install(profile)
        self.assertIn("bg-watch@ml-setup", self.updates(), "an unreadable record: the update runs")
        self.assertTrue(any("task-pane@ml-setup" in warning for warning in result.warnings), result.warnings)

    def test_an_update_that_left_the_old_version_is_a_warning_not_an_update(self):
        profile = self.profile(["claude"], workplace=False)
        self.install(profile)
        self.set_installed_version("task-pane@ml-setup", "0.0.1")
        original = self.runner._installed_version
        self.runner._installed_version = lambda plugin, remove=False: None if "task-pane" in plugin else original(plugin, remove)
        result = self.install(profile)
        self.assertFalse(any("обновлен" in change and "task-pane" in change for change in result.changes), result.changes)
        self.assertTrue(any("другой копии" in warning for warning in result.warnings), result.warnings)

    def test_only_the_persons_install_decides_an_update(self):
        profile = self.profile(["claude"], workplace=False)
        self.install(profile)
        data = json.loads(self.installed_plugins().read_text(encoding="utf-8"))
        data["plugins"]["task-pane@ml-setup"].append({"scope": "project", "version": "0.0.1"})
        self.installed_plugins().write_text(json.dumps(data))
        before = len(self.updates())
        self.install(profile)
        self.assertEqual(len(self.updates()), before, "a project's older copy does not make the person's update again")

    def test_a_plugin_of_another_source_is_not_updated(self):
        profile = self.profile(["claude"], workplace=False)
        self.runner._plugin("task-pane@elsewhere", True)
        self.install(profile)
        self.assertNotIn("task-pane@ml-setup", self.updates())
        self.assertNotIn("task-pane@elsewhere", self.updates())
        self.assertFalse(self.runner.ran("plugin", "install", "task-pane@ml-setup"), "a second plugin of the same name")

    def test_statem_that_does_not_import_is_installed_again(self):
        from ml_setup.statem import PINNED_COMMIT

        source = self.home / ".local/share/statem/src/.git"
        source.mkdir(parents=True)
        python = self.home / ".venvs/statem/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text("")
        original = self.runner.probe

        def probe(argv, timeout=30, **_options):
            if argv[-2:] == ["rev-parse", "HEAD"]:
                return mock.Mock(returncode=0, stdout=PINNED_COMMIT + "\n", stderr="")
            if argv[1:] == ["-c", "import statem"]:
                return mock.Mock(returncode=1, stdout="", stderr="ModuleNotFoundError")
            return original(argv, timeout)

        self.runner.probe = probe
        self.install(self.profile(["claude"], workplace=False))
        self.assertTrue(self.runner.ran("pip", "install"))


class MovedMarketplaceTest(InstallerBase):
    """Claude Code keeps the marketplace by the folder the setup ran from; that folder may move or go."""

    HERE = str(REPOSITORY / "plugins")
    RECONNECTED = "маркетплейс плагинов ml-setup подключен из новой папки: прежней больше нет"

    def setUp(self):
        super().setUp()
        self.claude = self.profile(["claude"], workplace=False)
        self.install(self.claude)
        self.runner.commands.clear()

    def copy_of_the_setup(self) -> Path:
        folder = self.home / "copy" / "plugins"
        (folder / ".claude-plugin").mkdir(parents=True)
        shutil.copy(REPOSITORY / "plugins/.claude-plugin/marketplace.json", folder / ".claude-plugin")
        return folder

    def test_the_same_folder_is_not_connected_again(self):
        result = self.install(self.claude)
        self.assertFalse(self.runner.ran("marketplace", "add"))
        self.assertNotIn(self.RECONNECTED, result.changes)

    def test_a_folder_that_is_gone_gives_way_to_the_one_the_setup_runs_from(self):
        native = dataclasses.replace(self.claude, mode="native")  # turns bg-watch off, and it stays installed
        self.install(native)
        plugins = self.settings()["enabledPlugins"]
        self.assertIs(plugins["bg-watch@ml-setup"], False)
        self.runner.marketplaces["ml-setup"] = str(self.home / "gone" / "plugins")
        self.assertIn(self.RECONNECTED, self.install(native).changes)
        self.assertEqual(self.runner.marketplaces, {"ml-setup": self.HERE})
        self.assertFalse(self.runner.ran("marketplace", "remove"), "it would take the plugins and their settings")
        self.assertFalse(self.runner.ran("plugin", "install"))
        self.assertEqual(self.settings()["enabledPlugins"], plugins)
        self.assertNotIn(self.RECONNECTED, self.install(native).changes)
        self.uninstall()
        self.assertEqual(self.runner.marketplaces, {})

    def test_a_folder_left_without_the_marketplace_counts_as_gone(self):
        folder = self.home / "emptied" / "plugins"
        folder.mkdir(parents=True)
        self.runner.marketplaces["ml-setup"] = str(folder)
        self.install(self.claude)
        self.assertEqual(self.runner.marketplaces, {"ml-setup": self.HERE})

    def test_another_copy_that_is_there_stays(self):
        folder = str(self.copy_of_the_setup())
        self.runner.marketplaces["ml-setup"] = folder
        self.install(self.claude)
        self.assertEqual(self.runner.marketplaces, {"ml-setup": folder})

    def test_a_folder_that_cannot_be_read_stays(self):
        folder = self.copy_of_the_setup()
        self.runner.marketplaces["ml-setup"] = str(folder)
        stat = Path.stat

        def refused(path, **options):
            if path == folder / ".claude-plugin" / "marketplace.json":
                raise PermissionError(13, "Permission denied", str(path))
            return stat(path, **options)

        with mock.patch.object(Path, "stat", refused):
            self.install(self.claude)
        self.assertEqual(self.runner.marketplaces, {"ml-setup": str(folder)})

    def listing(self, as_json: str, as_text: str) -> None:
        """Claude Code answers `marketplace list` with these."""
        probe = self.runner.probe

        def answer(argv, *args, **options):
            if argv[1:4] == ["plugin", "marketplace", "list"]:
                return mock.Mock(returncode=0, stdout=as_json if "--json" in argv else as_text, stderr="")
            return probe(argv, *args, **options)

        self.runner.probe = answer

    def test_a_marketplace_that_is_no_folder_stays(self):
        self.listing(json.dumps([{"name": "ml-setup", "source": "github", "repo": "someone/ml-setup"}]), "")
        self.install(self.claude)
        self.assertFalse(self.runner.ran("marketplace", "add"))

    def test_the_name_in_the_path_of_another_marketplace_is_not_the_marketplace(self):
        self.listing(json.dumps([{"name": "mine", "source": "directory", "path": "/work/ml-setup/mine"}]), "mine /work/ml-setup/mine")
        self.install(self.claude)
        self.assertTrue(self.runner.ran("marketplace", "add", self.HERE))

    def test_a_claude_code_without_json_is_read_by_the_name(self):
        self.listing("error: unknown option '--json'", "  ❯ ml-setup\n    Source: Folder (/work/plugins)")
        self.install(self.claude)
        self.assertFalse(self.runner.ran("marketplace", "add"))
        self.listing("error: unknown option '--json'", "No marketplaces configured")
        self.install(self.claude)
        self.assertTrue(self.runner.ran("marketplace", "add", self.HERE))

    def test_a_marketplace_the_person_had_stays_theirs_when_its_folder_changes(self):
        self.uninstall()
        self.runner.marketplaces["ml-setup"] = str(self.home / "gone" / "plugins")
        self.install(self.claude)
        self.assertEqual(self.runner.marketplaces, {"ml-setup": self.HERE})
        self.uninstall()
        self.assertEqual(self.runner.marketplaces, {"ml-setup": self.HERE})

    def test_a_failed_connection_is_made_by_the_next_run(self):
        self.runner.marketplaces["ml-setup"] = gone = str(self.home / "gone" / "plugins")
        self.runner.fail_on = ("plugin", "marketplace", "add")
        try:
            self.install(self.claude)
        except SetupStopped:
            pass
        self.assertEqual(self.runner.marketplaces, {"ml-setup": gone})
        self.install(self.claude)
        self.assertEqual(self.runner.marketplaces, {"ml-setup": self.HERE})

    def test_a_dry_run_plans_the_connection(self):
        self.runner.marketplaces["ml-setup"] = gone = str(self.home / "gone" / "plugins")
        runner = CommandRunner(dry_run=True)
        runner.probe, runner.which = self.runner.probe, self.runner.which
        installer = Installer(self.environment(), runner, AnswersPrompter({}), self.ledger)
        installer.install(self.claude, LayerStack([Layer.load(REPOSITORY / "layers" / "core")], self.claude.language))
        self.assertIn(self.RECONNECTED, installer.changes)
        self.assertEqual(self.runner.marketplaces, {"ml-setup": gone})


class LanguagePluginTest(InstallerBase):
    """Go and Rust plugins come from Claude Code's own marketplace, which a machine that never opened it does not have."""

    OFFICIAL = "claude-plugins-official"
    PLUGINS = ["gopls-lsp@claude-plugins-official", "rust-analyzer-lsp@claude-plugins-official"]
    ADD = ("marketplace", "add", "anthropics/claude-plugins-official")

    def setUp(self):
        super().setUp()
        self.claude = self.profile(["claude"], workplace=False)
        self.runner.which = lambda name: f"/usr/bin/{name}" if name in ("gopls", "rust-analyzer") else None

    def language_plugins(self) -> list[str]:
        return [plugin for plugin in self.settings()["enabledPlugins"] if plugin.endswith(self.OFFICIAL)]

    def warned(self, installer: Installer) -> list[str]:
        return [warning for warning in installer.warnings if "lsp" in warning]

    def test_the_first_run_connects_the_marketplace_and_installs_them(self):
        first = self.install(self.claude)
        self.assertEqual(self.language_plugins(), self.PLUGINS)
        self.assertEqual(self.warned(first), [])
        self.assertIn(f"маркетплейс плагинов {self.OFFICIAL} подключен", first.changes)
        self.runner.commands.clear()
        self.install(self.claude)
        self.assertFalse(self.runner.ran(*self.ADD))
        self.assertFalse(self.runner.ran("plugin", "install"))

    def test_uninstall_takes_the_plugins_and_leaves_the_marketplace(self):
        self.install(self.claude)
        self.runner._plugin("theirs@claude-plugins-official", True)
        self.uninstall()
        self.assertEqual(self.language_plugins(), ["theirs@claude-plugins-official"])
        self.assertEqual(list(self.runner.marketplaces), [self.OFFICIAL])

    def test_a_marketplace_that_is_there_is_not_added(self):
        self.runner.marketplaces[self.OFFICIAL] = "anthropics/claude-plugins-official"
        self.install(self.claude)
        self.assertFalse(self.runner.ran(*self.ADD))
        self.assertEqual(self.language_plugins(), self.PLUGINS)

    def test_the_name_inside_another_name_or_a_path_is_not_the_marketplace(self):
        probe = self.runner.probe
        text = "  ❯ claude-plugins-official-mirror\n    Source: Folder (/work/claude-plugins-official)"

        def without_json(argv, *args, **options):
            if argv[1:4] == ["plugin", "marketplace", "list"]:
                return mock.Mock(returncode=0, stdout="unknown option" if "--json" in argv else text, stderr="")
            return probe(argv, *args, **options)

        self.runner.probe = without_json
        self.install(self.claude)
        self.assertTrue(self.runner.ran(*self.ADD))

    def test_a_machine_without_the_servers_gets_no_marketplace(self):
        self.runner.which = lambda name: None
        self.install(self.claude)
        self.assertFalse(self.runner.ran(*self.ADD))

    def test_a_plugin_kept_from_another_source_needs_no_marketplace(self):
        self.runner.which = lambda name: "/usr/bin/gopls" if name == "gopls" else None
        self.runner._plugin("gopls-lsp@elsewhere", True)
        self.install(self.claude)
        self.assertFalse(self.runner.ran(*self.ADD))

    def test_without_the_network_one_warning_names_them_and_the_next_run_installs_them(self):
        self.runner.fail_on = self.ADD
        first = self.install(self.claude)
        self.assertEqual(self.language_plugins(), [])
        self.assertEqual(len(self.warned(first)), 1, first.warnings)
        self.assertIn("gopls-lsp, rust-analyzer-lsp", self.warned(first)[0])
        self.assertFalse(set(self.PLUGINS) & set(self.ledger.plugins))
        self.assertIn("task-pane@ml-setup", self.ledger.plugins)
        self.assertEqual(self.warned(self.install(self.claude)), [])
        self.assertEqual(self.language_plugins(), self.PLUGINS)

    def test_a_person_who_turned_the_marketplace_off_does_not_get_it(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL": "1"}):
            result = self.install(self.claude)
        self.assertFalse(self.runner.ran(*self.ADD))
        self.assertEqual(len(self.warned(result)), 1, result.warnings)
        self.assertIn("CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL", self.warned(result)[0])
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL": "0"}):
            self.install(self.claude)
        self.assertEqual(self.language_plugins(), self.PLUGINS)

    def test_a_dry_run_plans_it(self):
        runner = CommandRunner(dry_run=True)
        runner.probe, runner.which = self.runner.probe, self.runner.which
        installer = Installer(self.environment(), runner, AnswersPrompter({}), Ledger())
        installer.install(self.claude, LayerStack([Layer.load(REPOSITORY / "layers" / "core")], self.claude.language))
        self.assertIn(f"маркетплейс плагинов {self.OFFICIAL} подключен", installer.changes)
        self.assertEqual(self.runner.marketplaces, {})


class DryRunWithoutToolsTest(InstallerBase):
    def test_clean_machine_dry_run_plans_instead_of_crashing(self):
        environment = Environment(OsLayout(self.home, "win32"))
        environment.tools = {"winget": "winget", "uv": "uv"}  # setup.ps1 starts the wizard with uv
        environment.refresh = lambda runner: None
        runner = CommandRunner(dry_run=True)
        runner.which = lambda name: None
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        installer = Installer(environment, runner, AnswersPrompter({"login": "later"}), Ledger())
        installer.install(self.profile(["claude"], workplace=False), stack)
        self.assertTrue(any("winget" in line for line in runner.planned))


if __name__ == "__main__":
    unittest.main()
