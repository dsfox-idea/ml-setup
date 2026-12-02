"""The whole install in a temporary home: first run, idempotent rerun, reconfiguration and uninstall.

External programs are not run: FakeRunner records the commands and plays the part of `claude mcp` and
`codex mcp` so that a second run can see what the first one added.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY))

from ml_setup.detect import AgentLogin, Environment  # noqa: E402
from ml_setup.files import BLOCK_START  # noqa: E402
from ml_setup.installer import Installer  # noqa: E402
from ml_setup.layers import Layer, LayerStack  # noqa: E402
from ml_setup.ledger import Ledger  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.runner import CommandRunner  # noqa: E402

WORKPLACE = REPOSITORY / "tests" / "fixtures" / "workplace-layer"
FOREIGN_RULES = "<!-- other:start -->\nTheir rules\n<!-- other:end -->\n"
FOREIGN_SETTINGS = {"theme": "light", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "their-stop-hook"}]}]}}


class FakeRunner(CommandRunner):
    def __init__(self, home: Path):
        super().__init__(dry_run=False)
        self.home = home
        self.commands: list[list[str]] = []
        self.codex_servers: dict[str, str] = {}

    @staticmethod
    def which(name: str) -> str | None:
        return None

    def probe(self, argv, timeout=30):
        if argv[1:4] == ["mcp", "list", "--json"]:
            data = [{"name": name, "transport": {"url": value}} for name, value in self.codex_servers.items()]
            return mock.Mock(returncode=0, stdout=json.dumps(data), stderr="")
        return None

    def run(self, argv, **kwargs) -> str:
        self.commands.append(list(argv))
        agent = Path(argv[0]).name
        if argv[1:3] == ["mcp", "add"]:
            self._mcp_add(agent, argv)
        elif argv[1:3] == ["mcp", "remove"]:
            self._mcp_remove(agent, argv[-1])
        elif agent == "uv" and argv[1] == "venv":
            python = Path(argv[-1]) / "bin" / "python"
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_text("")
        return ""

    def _mcp_add(self, agent: str, argv: list[str]) -> None:
        if agent == "codex":
            name = argv[3]
            self.codex_servers[name] = argv[argv.index("--url") + 1] if "--url" in argv else " ".join(argv[argv.index("--") + 1:])
            return
        path = self.home / ".claude.json"
        data = json.loads(path.read_text()) if path.is_file() else {}
        if "--transport" in argv:
            name, url = argv[-2], argv[-1]
            entry = {"type": "http", "url": url}
        else:
            separator = argv.index("--")
            name, command = argv[separator - 1], argv[separator + 1:]
            entry = {"command": command[0], "args": command[1:]}
        data.setdefault("mcpServers", {})[name] = entry
        path.write_text(json.dumps(data))

    def _mcp_remove(self, agent: str, name: str) -> None:
        if agent == "codex":
            self.codex_servers.pop(name, None)
            return
        path = self.home / ".claude.json"
        data = json.loads(path.read_text())
        data["mcpServers"].pop(name, None)
        path.write_text(json.dumps(data))

    def ran(self, *words: str) -> bool:
        return any(all(word in command for word in words) for command in self.commands)


class InstallerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / ".config"), "CODEX_HOME": str(self.home / ".codex")})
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
        environment.tools = {name: f"/usr/bin/{name}" for name in ("git", "node", "uv", "claude", "codex", "gh")}
        environment.claude = environment.codex = AgentLogin(True, True)
        environment.gh_logged_in = True
        environment.refresh = lambda runner: None
        return environment

    def profile(self, agents: list[str], workplace: bool) -> Profile:
        return Profile(agents=agents, name="Ann", personal_email="a@example.org", address_form="female",
                       optional_mcp=["excalidraw"], github_mcp=False, permission_mode="auto",
                       layers=[str(WORKPLACE)] if workplace else [],
                       layer_answers={"sample-workplace": {"login": "ann"}} if workplace else {})

    def install(self, profile: Profile) -> Installer:
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in profile.layers]])
        installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        installer.install(profile, stack)
        return installer

    def read(self, relative: str) -> str:
        return (self.home / relative).read_text(encoding="utf-8")

    def settings(self) -> dict:
        return json.loads(self.read(".claude/settings.json"))

    def hook_commands(self, data: dict) -> list[str]:
        return [hook["command"] for groups in data.get("hooks", {}).values() for group in groups for hook in group["hooks"]]

    def test_full_cycle(self):
        self.install(self.profile(["claude", "codex"], workplace=True))

        claude_rules = self.read(".claude/CLAUDE.md")
        self.assertTrue(claude_rules.startswith(BLOCK_START))
        self.assertIn("Their rules", claude_rules)
        self.assertIn("ann", claude_rules)
        self.assertIn(BLOCK_START, self.read(".codex/AGENTS.md"))
        self.assertIn("PUB-4.", self.read(".claude/phases/publish.md"))
        self.assertTrue((self.home / ".claude/phases/corporate.md").is_file())
        self.assertFalse((self.home / ".claude/hooks/test_phase_context.py").exists())
        commands = self.hook_commands(self.settings())
        self.assertIn("their-stop-hook", commands)
        for script in ("phase_context.py", "codex_publish_gate.py", "statem_stop.py", "workplace_gate.py"):
            self.assertTrue(any(script in command for command in commands), script)
        self.assertEqual(self.settings()["permissions"]["defaultMode"], "auto")
        self.assertIn("Bash(vcsx push *)", self.settings()["permissions"]["allow"])
        config = json.loads(self.read(".config/ml-setup/hooks.json"))
        self.assertEqual(config["workplace_roots"], ["~/work/ann"])
        self.assertTrue((self.home / ".local/bin/statem").is_file())
        self.assertEqual(set(json.loads(self.read(".claude.json"))["mcpServers"]), {"context7", "playwright", "chrome-devtools", "excalidraw"})
        self.assertEqual(set(self.runner.codex_servers), {"context7", "playwright", "chrome-devtools", "excalidraw"})
        self.assertTrue(self.runner.ran("plugin", "install", "bg-watch@ml-setup"))

        snapshot = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file() and ".config/ml-setup/backups" not in str(path)}
        before = len(self.runner.commands)
        rerun = self.install(self.profile(["claude", "codex"], workplace=True))
        self.assertEqual([change for change in rerun.changes if "MCP" in change or "создан" in change or "обновлен" in change], [])
        after = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file() and ".config/ml-setup/backups" not in str(path)}
        self.assertEqual(after, snapshot)
        self.assertFalse(any(command[1:3] == ["mcp", "add"] for command in self.runner.commands[before:]))

        self.install(self.profile(["claude"], workplace=False))
        self.assertNotIn(BLOCK_START, self.read(".codex/AGENTS.md"))
        self.assertFalse((self.home / ".claude/phases/corporate.md").exists())
        self.assertNotIn("PUB-4.", self.read(".claude/phases/publish.md"))
        self.assertFalse((self.home / ".config/ml-setup/hooks.json").exists())
        commands = self.hook_commands(self.settings())
        self.assertFalse(any("codex_publish_gate.py" in command or "workplace_gate.py" in command for command in commands))
        self.assertNotIn("Bash(vcsx push *)", self.settings()["permissions"]["allow"])
        self.assertEqual(self.runner.codex_servers, {})

        installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        installer.uninstall()
        self.assertEqual(self.read(".claude/CLAUDE.md"), FOREIGN_RULES)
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
        answers = AnswersPrompter({"rules_conflict": "skip"})
        installer = Installer(self.environment(), self.runner, answers, self.ledger)
        installer.install(self.profile(["claude"], workplace=False), stack)
        commands = self.hook_commands(self.settings())
        self.assertEqual(sum(script in command for command in commands), 4)
        self.assertFalse(any(command.startswith("/usr/bin/python3") for command in commands))
        self.assertFalse(self.runner.ran("plugin", "install", "bg-watch@ml-setup"))
        self.assertEqual(self.read(".claude/CLAUDE.md"), FOREIGN_RULES)

    def test_hand_edited_setup_file_is_asked_about_and_kept(self):
        self.install(self.profile(["claude"], workplace=False))
        plan = self.home / ".claude/phases/plan.md"
        plan.write_text("my own planning rules", encoding="utf-8")
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        Installer(self.environment(), self.runner, AnswersPrompter({"conflict": "keep"}), self.ledger).install(self.profile(["claude"], False), stack)
        self.assertEqual(plan.read_text(), "my own planning rules")

    def test_dry_run_changes_nothing(self):
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        runner = CommandRunner(dry_run=True)
        runner.which = lambda name: None
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")])
        installer = Installer(self.environment(), runner, AnswersPrompter({}), Ledger())
        installer.install(self.profile(["claude", "codex"], workplace=False), stack)
        self.assertTrue(installer.changes)
        self.assertTrue(runner.planned)
        after = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
