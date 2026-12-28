"""CLAUDE_CONFIG_DIR and CODEX_HOME: the setup goes where the agents read, and stays in one place."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))

from test_installer import InstallerBase  # noqa: E402

from ml_setup import cli  # noqa: E402
from ml_setup.ledger import Ledger  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.report import EXIT_STOPPED  # noqa: E402


class FoldersBase(InstallerBase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(cli.OsLayout, "current", return_value=self.layout))
        self.enterContext(mock.patch.object(cli.Environment, "detect", side_effect=lambda *_: self.environment()))
        self.enterContext(mock.patch.object(cli, "CommandRunner", return_value=self.runner))
        self.addCleanup(cli.close_logging)
        self.other = self.home / "other dir"
        self.answers = self.home / "answers.json"
        self.answers.write_text(json.dumps({"language": "ru", "agents": ["claude", "codex"], "name": "Ann", "github": "skip",
                                            "personal_email": "a@example.org", "mode": "classic", "codex_mode": "classic"}), encoding="utf-8")

    def environment(self):
        environment = super().environment()
        environment.gh_logged_in = False
        return environment

    def setup_run(self, *arguments: str, **folders: str) -> tuple[int, str]:
        """One run of the setup in a terminal where the variables are `folders`."""
        said, shown = io.StringIO(), []
        words = [*(arguments or ("install", "--answers", str(self.answers))), *([] if arguments[:1] in (("check",), ("mode",)) else ["--yes"])]
        with mock.patch.dict(os.environ, folders), mock.patch("sys.stderr", said), mock.patch("sys.stdout", io.StringIO()), \
                mock.patch.object(cli.ConsolePrompter, "show", lambda _self, text: shown.append(text)), \
                mock.patch.object(cli.AnswersPrompter, "show", lambda _self, text: shown.append(text)):
            if "CLAUDE_CONFIG_DIR" not in folders:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            code = cli.main(words)
        return code, said.getvalue() + "\n".join(shown)

    def files(self) -> dict[str, bytes]:
        kept = {self.layout.config_dir / "setup.log"}
        return {str(path): path.read_bytes() for path in self.home.rglob("*") if path.is_file() and path not in kept}


class OwnFolderTest(FoldersBase):
    def test_everything_goes_to_the_persons_folder_and_nothing_to_the_usual_one(self):
        before = self.files()
        code, said = self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        self.assertEqual(code, 0, said)
        self.assertEqual({name: data for name, data in self.files().items() if name in before}, before, "~/.claude is as it was")
        self.assertEqual({path.name for path in (self.home / ".claude").iterdir()}, {"CLAUDE.md", "settings.json"})
        for name in ("CLAUDE.md", "settings.json", "hooks/review_gate.py", "phases/build.md", "skills/mode/SKILL.md", "statem/dev-task.yaml"):
            self.assertTrue((self.other / name).is_file(), name)
        for command in self.hook_commands(json.loads((self.other / "settings.json").read_text(encoding="utf-8"))):
            self.assertIn((self.other / "hooks").as_posix(), command)

    def test_no_text_for_the_agents_names_the_usual_folder(self):
        self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        texts = [path for folder in (self.other, self.home / ".codex") for path in folder.rglob("*") if path.suffix in (".md", ".yaml")]
        self.assertGreater(len(texts), 15)
        self.assertEqual([str(path) for path in texts if re.search(r"~/\.claude/", path.read_text(encoding="utf-8"))], [])
        self.assertIn(f"statem start '{self.other.as_posix()}/statem/dev-task.yaml'", (self.home / ".codex" / "AGENTS.md").read_text(encoding="utf-8"))

    def test_the_servers_of_that_folder_are_read_so_a_second_run_changes_nothing(self):
        (self.other).mkdir()
        (self.other / ".claude.json").write_text(json.dumps({"mcpServers": {"context7": {"type": "http", "url": "https://mcp.context7.com/mcp"}}}),
                                                 encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.other)}):
            from ml_setup.mcp import McpInstaller
            self.assertEqual(list(McpInstaller("claude", self.environment(), self.runner, self.ledger, None).registered()), ["context7"])
            self.assertEqual(self.layout.claude_json, self.other / ".claude.json")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}):
            self.assertEqual((self.layout.claude_dir, self.layout.claude_json), (self.home / ".claude", self.home / ".claude.json"))

    def test_the_variable_may_name_the_usual_folder(self):
        usual = str(self.home / ".claude")
        for _run in range(2):
            code, said = self.setup_run(CLAUDE_CONFIG_DIR=usual)
            self.assertEqual(code, 0, said)
        self.assertTrue((self.home / ".claude" / ".claude.json").is_file())
        self.assertFalse((self.home / ".claude.json").exists())
        code, said = self.setup_run()
        self.assertEqual(code, EXIT_STOPPED, "the same files, but the servers are in another .claude.json")
        self.assertIn(str(self.home / ".claude" / ".claude.json"), said)
        self.assertEqual(self.setup_run("uninstall")[0], 0)
        self.assertEqual(json.loads((self.home / ".claude" / ".claude.json").read_text(encoding="utf-8"))["mcpServers"], {})
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")}):
            self.assertEqual(self.layout.claude_json, self.home / ".claude" / ".claude.json")

    def test_a_path_that_is_not_full_is_refused(self):
        before = self.files()
        for variable in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            with self.subTest(variable=variable):
                code, said = self.setup_run(**{variable: "~/conf"})
                self.assertEqual(code, EXIT_STOPPED)
                self.assertIn(f"в {variable} нужен полный путь", said)
        self.assertEqual(self.files(), before)


    def test_a_path_that_changes_the_commands_of_the_hooks_is_refused(self):
        before = self.files()
        for name in ("a $(touch x)", "a {work}", "a`b", 'a"b', "a*"):
            with self.subTest(name=name):
                code, said = self.setup_run(CLAUDE_CONFIG_DIR=str(self.home / name))
                self.assertEqual(code, EXIT_STOPPED)
                self.assertIn("меняет команды хуков", said)
        self.assertEqual(self.files(), before)

    def test_the_persons_files_of_one_name_come_back_from_a_folder_outside_the_home(self):
        with tempfile.TemporaryDirectory() as outside:
            own = {name: Path(outside, "skills", name, "SKILL.md") for name in ("mode", "browser", "review-pr")}
            for name, path in own.items():
                path.parent.mkdir(parents=True)
                path.write_text(f"mine: {name}\n", encoding="utf-8")
            self.assertEqual(self.setup_run(CLAUDE_CONFIG_DIR=outside)[0], 0)
            self.assertNotIn("mine", own["mode"].read_text(encoding="utf-8"))
            self.assertEqual(self.setup_run("uninstall", CLAUDE_CONFIG_DIR=outside)[0], 0)
            for name, path in own.items():
                self.assertEqual(path.read_text(encoding="utf-8"), f"mine: {name}\n")


class MovedFolderTest(FoldersBase):
    def moved(self) -> list[dict[str, str]]:
        """The setup is in ~/.claude and ~/.codex; the terminal now names another folder of one of them."""
        return [{"CLAUDE_CONFIG_DIR": str(self.other)}, {"CODEX_HOME": str(self.other)}]

    def test_an_install_and_a_switch_stop_and_name_both_folders_and_the_ways_out(self):
        self.setup_run()
        for folders in self.moved():
            before = self.files()
            for arguments in ((), ("mode", "native")):
                with self.subTest(folders=folders, arguments=arguments):
                    code, said = self.setup_run(*arguments, **folders)
                    self.assertEqual(code, EXIT_STOPPED)
                    self.assertIn(str(self.other), said)
                    self.assertIn(str(self.home / (".claude" if "CLAUDE_CONFIG_DIR" in folders else ".codex")), said)
                    self.assertIn("setup.sh uninstall", said)
                    self.assertEqual(self.files(), before)

    def test_check_looks_where_the_setup_is_and_names_the_difference(self):
        self.setup_run()
        clean = self.setup_run("check")[1]
        self.assertNotIn("сейчас берет настройки", clean)
        said = self.setup_run("check", **self.moved()[0])[1]
        self.assertIn("Claude Code сейчас берет настройки из", said)
        self.assertNotIn("пропал", said, "the hooks are found where they were installed")

    def test_uninstall_removes_the_setup_from_where_it_is(self):
        own = {name: self.files()[str(self.home / name)] for name in (".claude/CLAUDE.md",)}
        for installed, asked in (({"CLAUDE_CONFIG_DIR": str(self.other)}, {}), ({}, {"CLAUDE_CONFIG_DIR": str(self.other)}),
                                 ({}, {"CODEX_HOME": str(self.other)})):
            with self.subTest(installed=installed, asked=asked):
                self.assertEqual(self.setup_run(**installed)[0], 0)
                ledger = Ledger.load(self.layout.config_dir)
                self.assertGreater(len(ledger.files), 50)
                code, said = self.setup_run("uninstall", **asked)
                self.assertEqual(code, 0, said)
                self.assertEqual([name for name in ledger.files if Path(name).exists()], [])
                for settings in (self.home / ".claude/settings.json", self.other / "settings.json", self.home / ".codex/hooks.json"):
                    self.assertNotIn("hooks/review_gate.py", settings.read_text(encoding="utf-8") if settings.is_file() else "")
                for name, data in own.items():
                    self.assertEqual((self.home / name).read_bytes(), data)
                self.assertEqual(Ledger.load(self.layout.config_dir).agent_folders, {})

    def test_after_an_uninstall_any_folder_will_do(self):
        self.setup_run()
        self.setup_run("uninstall")
        code, said = self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        self.assertEqual(code, 0, said)

    def older(self) -> None:
        """The record of a setup from before the folders were on it."""
        ledger = Ledger.load(self.layout.config_dir)
        ledger.agent_folders = {}
        ledger.save(self.layout.config_dir)

    def servers(self, folder: Path) -> dict:
        return json.loads((folder / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]

    def test_the_persons_server_of_the_same_name_in_the_other_folder_stays(self):
        self.setup_run()
        self.older()
        self.other.mkdir()
        mine = {name: {"type": "stdio", "command": "/my/own"} for name in self.servers(self.home)}
        (self.other / ".claude.json").write_text(json.dumps({"mcpServers": mine}), encoding="utf-8")
        code, said = self.setup_run("uninstall", CLAUDE_CONFIG_DIR=str(self.other))
        self.assertEqual(code, 0)
        self.assertIn(f"Прежний сетап мог зарегистрировать {', '.join(sorted(mine))}", said)
        self.assertEqual(self.servers(self.other), mine)
        self.assertEqual(self.servers(self.home), {})

    def test_an_older_setup_is_found_where_its_codex_rules_are(self):
        was, now = self.home / "codex was", self.home / "codex now"
        self.assertEqual(self.setup_run(CODEX_HOME=str(was))[0], 0)
        self.older()
        code, said = self.setup_run(CODEX_HOME=str(now))
        self.assertEqual(code, EXIT_STOPPED)
        self.assertIn(str(was), said)
        self.assertEqual(self.setup_run("uninstall", CODEX_HOME=str(now))[0], 0)
        self.assertEqual([path for path in was.rglob("*.py")], [])

    @unittest.skipIf(sys.platform == "win32", "a link needs a right there")
    def test_a_link_to_the_same_folder_is_the_same_folder(self):
        self.other.mkdir()
        link = self.home / "link"
        link.symlink_to(self.other)
        self.assertEqual(self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))[0], 0)
        before = self.files()
        code, said = self.setup_run(CLAUDE_CONFIG_DIR=str(link))
        self.assertEqual(code, 0, said)
        self.assertEqual(self.files().keys(), before.keys())
        self.assertEqual(Ledger.load(self.layout.config_dir).agent_folders["claude"], str(self.other))

    def test_a_server_that_could_not_be_removed_is_looked_for_in_the_same_folder_again(self):
        self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        self.runner.fail_on = ("mcp", "remove", "context7")
        self.setup_run("uninstall", CLAUDE_CONFIG_DIR=str(self.other))
        self.assertIn("context7", self.servers(self.other))
        self.setup_run("uninstall")
        self.assertEqual(self.servers(self.other), {})
        self.assertEqual(Ledger.load(self.layout.config_dir).agent_folders, {})

    def test_uninstall_starts_no_agent_in_a_folder_that_is_not_the_setups(self):
        self.setup_run()
        seen = []
        with mock.patch.object(cli.Environment, "detect", side_effect=lambda *_: seen.append(os.environ.get("CLAUDE_CONFIG_DIR")) or self.environment()):
            self.setup_run("uninstall", CLAUDE_CONFIG_DIR=str(self.other))
        self.assertEqual(seen, [None])

    def test_an_agent_that_is_not_set_up_may_have_any_folder(self):
        self.setup_run()
        answers = {**json.loads(self.answers.read_text(encoding="utf-8")), "change": ["agents"], "agents": ["claude"]}
        self.answers.write_text(json.dumps(answers), encoding="utf-8")
        self.assertEqual(self.setup_run()[0], 0)
        self.assertEqual(self.setup_run(CODEX_HOME=str(self.other))[0], 0)

    def test_an_agent_dropped_in_a_run_that_stopped_is_cleaned_where_it_was(self):
        self.setup_run(CODEX_HOME=str(self.other))
        self.assertIn("task_gate.py", (self.other / "hooks.json").read_text(encoding="utf-8"))
        profile = Profile.load(self.layout.config_dir)  # the stopped run has kept the answers and changed nothing yet
        profile.agents = ["claude"]
        profile.save(self.layout.config_dir)
        self.assertEqual(self.setup_run("uninstall")[0], 0)
        self.assertNotIn("task_gate.py", (self.other / "hooks.json").read_text(encoding="utf-8"))

    def test_after_an_uninstall_that_had_no_servers_any_folder_will_do(self):
        answers = {**json.loads(self.answers.read_text(encoding="utf-8")), "mcp": []}
        self.answers.write_text(json.dumps(answers), encoding="utf-8")
        self.setup_run()
        ledger = Ledger.load(self.layout.config_dir)
        ledger.mcp = {"claude": [], "codex": []}
        ledger.save(self.layout.config_dir)
        self.setup_run("uninstall")
        self.assertEqual(self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))[0], 0)

    def test_servers_left_in_one_agent_do_not_hold_the_folder_of_the_other(self):
        self.setup_run()
        whole = self.environment

        def without_codex():
            environment = whole()
            environment.tools.pop("codex")
            return environment
        with mock.patch.object(self, "environment", without_codex):
            self.setup_run("uninstall")
        self.assertEqual(list(Ledger.load(self.layout.config_dir).agent_folders), ["codex"])
        code, said = self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        self.assertEqual(code, 0, said)

    def test_a_codex_session_without_the_variable_of_claude_code_says_nothing_of_its_folder(self):
        self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        self.assertEqual(self.setup_run("mode", "native", "--agent", "codex")[0], EXIT_STOPPED, "a person's terminal without the variable")
        code, said = self.setup_run("mode", "native", "--agent", "codex", CODEX_THREAD_ID="t")
        self.assertEqual(code, 0, said)
        self.assertNotIn("сейчас берет настройки", self.setup_run("status", CODEX_THREAD_ID="t")[1])
        self.assertEqual({path.name for path in (self.home / ".claude").iterdir()}, {"CLAUDE.md", "settings.json"})


class HooksFolderTest(FoldersBase):
    """The hooks both agents run: Codex does not hand CLAUDE_CONFIG_DIR over."""

    def ask(self, code: str) -> str:
        hooks = self.home / ".codex" / "hooks"
        environment = {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"), "PATH": os.environ["PATH"], "PYTHONUTF8": "1"}
        result = subprocess.run([sys.executable, "-B", "-c", f"import sys; sys.path.insert(0, {str(hooks)!r})\n{code}"], env=environment,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    @unittest.skipIf(sys.platform == "win32", "the environment of the child names a POSIX home")
    def test_they_find_the_folder_of_the_install(self):
        self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        self.assertEqual(self.ask("import review_evidence; print(review_evidence.gate_dir())"), str(self.other / "review-gate"))
        self.assertEqual(self.ask("import phase_context; print(phase_context.PHASES)"), str(self.other / "phases"))
        self.assertEqual(self.ask("import task_gate; from pathlib import Path; from hook_config import claude_dir\n"
                                  "print(task_gate.evidence_file(claude_dir() / 'review-gate' / 'receipts' / 'x.json'))"), "True")
        said = self.ask("import hook_text; print(hook_text.runnable('python3 ~/.claude/hooks/a.py, ~/.claude/statem/dev-task.yaml --run'))")
        self.assertNotIn("~/.claude", said)
        self.assertIn(f"'{self.other}/hooks/a.py'", said)
        self.assertIn(f"'{self.other}/statem/dev-task.yaml' --run", said)

    @unittest.skipIf(sys.platform == "win32", "the environment of the child names a POSIX home")
    def test_a_claude_started_to_review_is_the_one_that_is_signed_in(self):
        self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        code = ("import os, review_common as r, types\nos.environ['CLAUDE_CONFIG_DIR'] = ''\nfrom pathlib import Path\nseen = {}\n"
                "def run_tree(command, text, seconds, environment, cwd):\n    seen.update(environment)\n"
                "    return types.SimpleNamespace(stdout='{\"structured_output\": {}}', stderr='', returncode=0)\n"
                "r.run_tree = run_tree\nr.HeadlessClaude('m', 'low', '', Path('.')).ask('p', '{}')\nprint(seen.get('CLAUDE_CONFIG_DIR'))")
        self.assertEqual(self.ask(code), str(self.other))

    @unittest.skipIf(sys.platform == "win32", "the environment of the child names a POSIX home")
    def test_a_project_inside_the_folder_is_still_gated(self):
        self.setup_run(CLAUDE_CONFIG_DIR=str(self.other))
        for name in ("", "skills/own", "project"):
            (self.other / name).mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", str(self.other / name)], check=True, timeout=30)
        said = self.ask("import task_gate; from pathlib import Path; from hook_config import claude_dir\n"
                        "print([task_gate.gated_folder(claude_dir() / name / 'a.py', {}) is not None for name in ('', 'skills/own', 'project')])")
        self.assertEqual(said, "[False, False, True]")


if __name__ == "__main__":
    unittest.main()
