"""The readiness check: real hooks, MCP servers and terminals started in a temporary home, what is said about the broken
ones, and nothing left running or changed."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installer import FakeRunner, InstallerBase  # noqa: E402

from ml_setup import cli, readiness  # noqa: E402
from ml_setup.detect import AgentLogin  # noqa: E402
from ml_setup.installer import Installer, package_digest  # noqa: E402
from ml_setup.layers import Layer, LayerStack  # noqa: E402
from ml_setup.mcp import McpServer  # noqa: E402
from ml_setup.readiness import Area, Problem, Readiness, ReadinessCheck  # noqa: E402
from ml_setup.report import EXIT_DONE  # noqa: E402
from ml_setup.runner import CommandError, CommandRunner, Trial  # noqa: E402
from test_support import HermeticTest  # noqa: E402

# Playwright: greets always, and opens a page only with a browser, a hidden one, in a folder it may write to.
PLAYWRIGHT = """
import json, os, sys
for line in sys.stdin:
    asked = json.loads(line)
    if asked.get("method") == "tools/call":
        assert asked["params"] == {"name": "browser_navigate", "arguments": {"url": "about:blank"}} and "--headless" in sys.argv
        assert not os.listdir() and os.getcwd().startswith(os.path.dirname(os.path.realpath(sys.argv[0])))  # under the home folder
        failed = sys.argv[1] != "works"
        text = "### Error\\nError: no browser\\nhere" if failed else "### Page"
        print(json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": {"content": [{"type": "text", "text": text}], "isError": failed}}), flush=True)
    elif "id" in asked:
        print(json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": {}}), flush=True)
"""

REPOSITORY = Path(__file__).resolve().parent.parent
# A server as the protocol has it: a line that is no answer first, then the answer; it runs on until its input ends.
SERVER = """
import json, sys
message = json.loads(sys.stdin.readline())
assert message["method"] == "initialize"
print("starting", flush=True)
print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"capabilities": {}}}), flush=True)
sys.stdin.read()
"""
# Says nothing and has a child: both must be gone when the time is over.
SILENT = """
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(60)
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False,
                          timeout=10).stdout.strip()[:1] not in ("", "Z")


class Mixed(FakeRunner):
    """The agents' command lines are simulated; hooks and MCP servers are real processes."""

    trial = CommandRunner.trial
    status, greeted = 200, True

    def post(self, url, text, **_options):
        return self.status, self.greeted


@unittest.skipIf(os.name == "nt", "the process groups of macOS and Linux")
class TrialTest(HermeticTest):
    def script(self, code: str, *arguments: str) -> list[str]:
        path = self.test_home / "program.py"
        path.write_text(code, encoding="utf-8")
        return [sys.executable, "-I", str(path), *arguments]

    def test_a_program_that_ends_gives_its_code_and_last_error_line(self):
        trial = CommandRunner().trial(self.script("import sys; print(sys.stdin.read()); print('first\\nlast', file=sys.stderr); sys.exit(3)"),
                                      "hello", timeout=20)
        self.assertEqual((trial.code, trial.reason(20)), (3, "код 3: last"))
        self.assertEqual(trial.reason(20, quote=False), "код 3")

    def test_a_silent_program_is_stopped_with_its_children(self):
        child = self.test_home / "child.pid"
        started = time.monotonic()
        trial = CommandRunner().trial(self.script(SILENT, str(child)), "{}\n", timeout=2, until=lambda line: True)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual((trial.code, trial.answered, trial.reason(2)), (None, False, "не ответил за 2 с"))
        self.assertFalse(alive(int(child.read_text())), "a child of the stopped program still runs")

    def test_a_program_that_never_stops_printing_has_the_same_limit(self):
        for until in (None, lambda line: False):
            started = time.monotonic()
            trial = CommandRunner().trial(self.script("while True: print('busy', flush=True)"), "{}\n", timeout=1, until=until)
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual((trial.code, trial.answered), (None, False))
            self.assertFalse([thread for thread in threading.enumerate() if thread.name.endswith("(read)")], "its reader still runs")

    def test_an_interrupted_check_leaves_nothing_running(self):
        child, runner = self.test_home / "child.pid", CommandRunner()
        trials = []
        worker = threading.Thread(target=lambda: trials.append(runner.trial(self.script(SILENT, str(child)), "", timeout=60)))
        worker.start()
        deadline = time.monotonic() + 20
        while not (child.is_file() and child.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        runner.stop_trials()
        worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertFalse(alive(int(child.read_text())))
        self.assertIsNotNone(runner.trial(self.script("import time; time.sleep(60)"), "", timeout=30).code, "a program started after Ctrl+C ran on")

    def test_a_program_that_is_not_there_is_named(self):
        with self.assertRaisesRegex(CommandError, "no-such-program"):
            CommandRunner().trial(["/no-such-program", "secret-argument"], "", timeout=5)


ANSWERS = {"/json": b'{"id": 1}', "/events": b'event: message\ndata: {"id": 1}\n\n', "/page": b"<html>\nSign in\n</html>"}


class PostTest(HermeticTest):
    def test_the_request_names_the_program_and_nothing_about_the_person(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the name http.server calls
                seen.append((dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(401 if self.path == "/private" else 200)
                self.end_headers()
                self.wfile.write(ANSWERS.get(self.path, b""))

            def log_message(self, *_arguments):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        address = f"http://127.0.0.1:{server.server_port}"
        with mock.patch.dict(os.environ, {"no_proxy": "*"}):
            for path, expected in {"/json": (200, True), "/events": (200, True), "/page": (200, False), "/private": (401, False)}.items():
                with self.subTest(path=path):
                    self.assertEqual(CommandRunner.post(address + path, "{}", timeout=10, until=lambda line: line.strip() == '{"id": 1}'), expected)
        self.assertEqual({name.lower() for name in seen[0][0]},
                         {"accept", "accept-encoding", "connection", "content-length", "content-type", "host", "user-agent"})
        self.assertEqual(seen[0][0]["User-Agent"], "ml-setup")


@unittest.skipIf(os.name == "nt", "a simulated Linux machine")
class ReadinessTest(InstallerBase):
    def setUp(self):
        super().setUp()
        self.runner = Mixed(self.home)
        python = mock.patch.object(Installer, "hook_python", Path(sys.executable))
        python.start()
        self.addCleanup(python.stop)
        self.server = self.home / "server.py"
        self.server.write_text(SERVER, encoding="utf-8")

    def ready(self, agents=("claude",), workplace: bool = False, **changes):
        """An installed setup whose playwright is a small server of ours: a test downloads nothing."""
        self.chosen = self.profile(list(agents), workplace)
        for name, value in changes.items():
            setattr(self.chosen, name, value)
        self.stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in self.chosen.layers]],
                                self.chosen.language)
        self.installer = self.install(self.chosen)
        self.playwright(sys.executable, "-I", str(self.server))
        return self

    def playwright(self, *command: str, **entry) -> None:
        path = self.home / ".claude.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["mcpServers"]["playwright"] = {"command": command[0], "args": list(command[1:]), **entry}
        path.write_text(json.dumps(data), encoding="utf-8")

    def check(self) -> Readiness:
        return ReadinessCheck(self.installer, self.chosen, self.stack).run()

    def left(self) -> list[tuple[str, str]]:
        return [(problem.what, problem.fix) for problem in self.check().problems]

    def files(self) -> dict[str, bytes]:
        return {str(path): path.read_bytes() for path in sorted(self.home.rglob("*")) if path.is_file()}

    def test_an_installed_setup_is_ready_and_the_check_changes_nothing(self):
        self.ready()
        before, record = self.files(), json.dumps(self.ledger.__dict__, default=str)
        found = self.check()
        self.assertEqual((found.problems, found.verdict()), ([], "✔ Готово к работе"), found.text())
        after = self.files()
        self.assertEqual([path for path in {**before, **after} if before.get(path) != after.get(path)], [])
        self.assertEqual(json.dumps(self.ledger.__dict__, default=str), record)

    def hook(self) -> tuple[Path, str]:
        """A hook of the core and how the report names it."""
        entries = self.installer._hook_entries(self.chosen, self.stack, "claude")
        script = next(Path(self.installer.script_paths([entry])[0]) for entry in entries if entry.event == "UserPromptSubmit")
        events = dict.fromkeys(entry.event for entry in entries if entry.command.endswith(f'/{script.name}"'))
        return script, f"хук {script.name} ({', '.join(events)})"

    def test_a_hook_that_fails_is_named_with_its_last_line(self):
        self.ready()
        script, named = self.hook()
        script.write_text("import sys\nprint('no such thing', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
        self.assertEqual(self.left(), [(f"{named}: код 1: no such thing", "запусти setup")])

    def test_a_hook_that_breaks_inside_and_lets_the_agent_on_is_named(self):
        self.ready()
        script, named = self.hook()
        for code in ("print('phase_context failed open: KeyError: x', file=sys.stderr)", "print(json.dumps({'systemMessage': 'phase_context failed open: KeyError: x'}))"):
            with self.subTest(code=code):
                script.write_text(f"import json, sys\n{code}\n", encoding="utf-8")
                self.assertEqual(self.left(), [(f"{named}: phase_context failed open: KeyError: x", "запусти setup")])

    def test_a_missing_python_of_the_hooks_is_named_once(self):
        self.ready(mode="native", workplace=True)  # nothing of the core is started here
        with mock.patch.object(Installer, "hook_python", self.home / "gone"), mock.patch.object(self.runner, "probe", self.no_python(self.runner.probe)):
            self.assertEqual(self.left(), [("Python для хуков не запускается", f"удали {self.layout.venv} и запусти setup")])

    @staticmethod
    def no_python(probe):
        return lambda argv, *arguments, **options: None if argv[1:] == ["-c", ""] else probe(argv, *arguments, **options)

    def test_a_hook_that_hangs_is_stopped_at_its_own_limit(self):
        self.ready()
        script, named = self.hook()
        script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        for item in self.ledger.claude_hooks:
            item["timeout"] = 2 if item["command"].endswith(f'{script.name}"') else item["timeout"]
        settings = self.home / ".claude" / "settings.json"
        data = json.loads(settings.read_text(encoding="utf-8"))
        for groups in data["hooks"].values():
            for hook in (hook for group in groups for hook in group["hooks"]):
                if hook["command"].endswith(f'{script.name}"'):
                    hook["timeout"] = 2
        settings.write_text(json.dumps(data), encoding="utf-8")
        started = time.monotonic()
        self.assertEqual(self.left(), [(f"{named}: не ответил за 2 с", "запусти setup")])
        self.assertLess(time.monotonic() - started, 30)

    def test_a_deleted_hook_and_one_taken_out_of_the_settings_are_missing(self):
        self.ready()
        script, named = self.hook()
        script.unlink()
        self.assertEqual(self.left(), [(f"{named}: пропал", "запусти setup")])
        settings = self.home / ".claude" / "settings.json"
        data = json.loads(settings.read_text(encoding="utf-8"))
        del data["hooks"]["Stop"]
        settings.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(any(what.endswith("(Stop): пропал") for what, _fix in self.left()), self.left())

    def test_a_hook_of_another_layer_is_looked_for_and_not_started(self):
        self.ready(workplace=True)
        core = {hook.script for layer, hook in self.stack.hooks(["claude"]) if layer.name == "core"}
        foreign = {hook.script for layer, hook in self.stack.hooks(["claude"]) if layer.name != "core"} - core
        self.assertTrue(foreign, "the sample layer has no hook of its own")
        for script in foreign:
            (self.home / ".claude" / "hooks" / script).write_text("raise SystemExit(1)\n", encoding="utf-8")
        self.assertEqual(self.left(), [])

    def test_a_hook_of_another_layer_with_a_name_of_the_core_is_not_started(self):
        self.ready()
        script, _named = self.hook()
        script.write_text("raise SystemExit(1)\n", encoding="utf-8")
        core = self.stack.layers[0]
        foreign = mock.Mock(hooks=core.hooks, mcp_servers=[], questions=[], vars={})
        foreign.name = "workplace"
        self.stack.layers.append(foreign)
        self.assertEqual(self.left(), [])

    def test_a_language_plugin_on_record_is_looked_for_without_its_program(self):
        self.ready()
        self.ledger.plugins.append("gopls-lsp@claude-plugins-official")
        self.assertEqual(self.left(), [("нет плагина gopls-lsp@claude-plugins-official", "claude plugin install gopls-lsp@claude-plugins-official")])

    def test_a_server_that_is_silent_ends_or_is_not_there_is_left(self):
        self.ready()
        own = mock.patch.object(ReadinessCheck, "_as_installed", return_value=True)
        own.start()
        self.addCleanup(own.stop)
        advice = "проверь сеть и повтори проверку; не поможет — поставь Chrome или Chromium и запусти setup или сними playwright в разделе «MCP-серверы»"
        broken = self.home / "broken.py"
        with mock.patch.object(readiness, "FIRST_START", 2):
            broken.write_text(SILENT, encoding="utf-8")
            self.playwright(sys.executable, "-I", str(broken), str(self.home / "child.pid"))
            self.assertEqual(self.left(), [("MCP playwright: не ответил за 2 с", advice)])
            self.assertFalse(alive(int((self.home / "child.pid").read_text())))
        broken.write_text("import sys; sys.exit('no browser')", encoding="utf-8")
        self.playwright(sys.executable, "-I", str(broken))
        self.assertEqual(self.left(), [("MCP playwright: код 1: no browser", advice)])
        self.playwright("/no-such-program", "secret-argument")
        what = self.left()[0][0]
        self.assertIn("no-such-program", what)
        self.assertNotIn("secret-argument", what)

    def test_playwright_that_opens_no_page_is_left_with_its_reason(self):
        self.ready()
        path = self.home / "browser.py"
        path.write_text(PLAYWRIGHT, encoding="utf-8")
        self.playwright(sys.executable, "-I", str(path), "no browser")
        self.assertEqual(self.left(), [], "a server the person changed is greeted only")
        with mock.patch.object(ReadinessCheck, "_as_installed", return_value=True):
            self.assertEqual(self.left()[0][0], "MCP playwright: Error: no browser here")
            for said, reason in ((f"spawn {path} ENOENT", "в системе нет библиотеки glibc"),
                                 ("closed. [err] /chrome: error while loading shared libraries: libnss3.so: cannot open", "в системе нет библиотеки libnss3.so"),
                                 ("closed. Chromium sandboxing failed!", "система не дает работать его песочнице")):
                path.write_text(PLAYWRIGHT.replace("no browser", said), encoding="utf-8")
                what, hint = self.left()[0]
                self.assertEqual(what, f"MCP playwright: браузер не запускается, {reason}")
                self.assertIn("поставь Chrome или Chromium и запусти setup", hint)
            self.playwright(sys.executable, "-I", str(path), "works")
            self.assertEqual(self.left(), [])

    def test_a_browser_that_is_gone_since_the_install_leaves_the_server_the_setups(self):
        self.ready()
        check = ReadinessCheck(self.installer, self.chosen, self.stack)
        package = ("npx", "@playwright/mcp@latest")
        for arguments, own in (((), True), (("--browser", "msedge"), True), (("--executable-path", "/opt/gone"), True), (("--browser", "firefox"), False)):
            with mock.patch("ml_setup.mcp.browser_arguments", return_value=None):
                self.assertEqual(check._as_installed(McpServer("playwright", command=(*package, *arguments)), "claude"), own, arguments)

    def test_a_server_with_time_to_end_clears_away_what_it_made(self):
        script, left = self.home / "server.py", self.home / "profile"
        script.write_text("import pathlib, sys\nleft = pathlib.Path(sys.argv[1])\nleft.touch()\nprint('ready', flush=True)\n"
                          "sys.stdin.read()\nleft.unlink()\n", encoding="utf-8")
        for grace, stays in ((0, True), (30, False)):
            trial = CommandRunner().trial([sys.executable, "-I", str(script), str(left)], "\n", timeout=30, until="ready\n".__eq__, grace=grace)
            self.assertEqual((trial.answered, left.exists()), (True, stays))

    def test_what_a_server_of_the_person_prints_is_not_shown(self):
        """Changed by hand under the setup's name: with a key among its arguments, its variables or in its address."""
        self.ready()
        broken = self.home / "broken.py"
        broken.write_text("import os, sys; sys.exit('token ' + os.environ.get('KEY', '') + ' '.join(sys.argv))", encoding="utf-8")
        for arguments, entry in ((["s3cret"], {}), ([], {"env": {"KEY": "s3cret"}})):
            self.playwright(sys.executable, "-I", str(broken), *arguments, **entry)
            found = self.check()
            self.assertEqual([problem.what for problem in found.problems], ["MCP playwright: код 1"])
            self.assertNotIn("s3cret", found.text())
        path = self.home / ".claude.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["mcpServers"]["playwright"] = {"type": "http", "url": "127.0.0.1/mcp?key=s3cret"}
        path.write_text(json.dumps(data), encoding="utf-8")
        with mock.patch.object(Mixed, "post", staticmethod(lambda url, *_arguments, **_options: (200, True) if "context7" in url else
                                                           CommandRunner.post(url, "{}", timeout=5, until=bool))):
            self.assertEqual(self.left()[0][0], "MCP playwright: ValueError")

    def test_only_a_server_as_the_setup_registers_it_is_quoted(self):
        self.ready()
        check = ReadinessCheck(self.installer, self.chosen, self.stack)
        registered = {server.name: server for server in readiness.McpCatalog().desired(
            self.installer.environment, True, self.installer.hook_python, Path("/opt/github-mcp-server"), self.layout.data_dir / "mcp")}
        self.assertLessEqual({"context7", "playwright", "github"}, set(registered))
        for server in registered.values():
            self.assertTrue(check._as_installed(server, "claude"), server.name)
        playwright = registered["playwright"]
        self.assertFalse(check._as_installed(dataclasses.replace(playwright, env={"KEY": "value"}), "claude"))
        self.assertFalse(check._as_installed(dataclasses.replace(playwright, command=(*playwright.command, "--key=value")), "claude"))
        self.ledger.mcp_adopted["claude"] = ["playwright"]
        self.assertFalse(check._as_installed(playwright, "claude"))

    def test_a_server_gets_the_variables_it_is_registered_with(self):
        self.ready()
        self.server.write_text("import os\nassert os.environ['KEY'] == 'value'\n" + SERVER, encoding="utf-8")
        self.playwright(sys.executable, "-I", str(self.server), env={"KEY": "value"})
        self.assertEqual(self.left(), [])

    def test_a_reference_to_a_variable_is_filled_in_as_claude_code_does(self):
        self.ready()
        self.server.write_text("import os, sys\nassert (os.environ['KEY'], *sys.argv[1:]) == ('value', 'value', 'other', '${MISSING}')\n" + SERVER,
                               encoding="utf-8")
        with mock.patch.dict(os.environ, {"MY_KEY": "value"}):
            self.playwright(sys.executable, "-I", str(self.server), "${MY_KEY}", "${MISSING:-other}", "${MISSING}", env={"KEY": "${MY_KEY}"})
            self.assertEqual(self.left(), [])

    def test_a_server_that_breaks_the_check_hides_neither_the_others_nor_shows_its_command(self):
        self.ready()
        self.runner.status, self.runner.greeted = 503, False
        with mock.patch.object(self.runner, "trial", side_effect=subprocess.TimeoutExpired(["npx", "--token=s3cret"], 5)):
            check = ReadinessCheck(self.installer, self.chosen, self.stack)
            area = Area("MCP")
            with readiness.ThreadPoolExecutor(2) as check._pool:
                check._servers(area)
        self.assertEqual([problem.what for problem in area.problems], ["MCP context7: HTTP 503", "MCP playwright: TimeoutExpired"])

    def test_a_server_behind_an_address_answers_or_is_left(self):
        self.ready()
        for status, greeted, expected in ((200, True, []), (200, False, ["MCP context7: ответ не по протоколу MCP"]), (401, False, []),
                                          (503, False, ["MCP context7: HTTP 503"])):
            with self.subTest(status=status, greeted=greeted):
                self.runner.status, self.runner.greeted = status, greeted
                self.assertEqual([what for what, _fix in self.left()], expected)
        with mock.patch.object(Mixed, "post", side_effect=OSError("no route")):
            self.assertEqual([what for what, _fix in self.left()], ["MCP context7: no route"])

    def test_a_server_that_is_no_longer_registered_is_left_and_one_the_person_kept_is_not_ours(self):
        self.ready()
        path = self.home / ".claude.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        kept = data["mcpServers"].pop("playwright")
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.left(), [("MCP playwright не подключен к Claude Code", "запусти setup")])
        data["mcpServers"]["playwright"] = {**kept, "command": "/no-such-program"}
        path.write_text(json.dumps(data), encoding="utf-8")
        self.ledger.mcp["claude"].remove("playwright")
        self.assertEqual(self.left(), [])

    def test_the_github_server_is_expected_once_the_sign_in_is_there(self):
        self.ready()
        self.chosen.github_mcp = True
        self.installer.environment.gh_logged_in = False
        self.assertEqual(self.left(), [("вход в GitHub CLI", "gh auth login")])
        self.installer.environment.gh_logged_in = True
        self.assertEqual(self.left(), [("MCP github не подключен к Claude Code", "запусти setup")])

    def test_plugins_removed_turned_off_or_broken_are_left(self):
        self.ready(mode="native")
        name = "task-pane@ml-setup"
        for listed, expected in (
                ([], ("нет плагина " + name, "claude plugin install " + name)),
                ([{"id": name, "enabled": False}], (f"плагин {name} выключен", "claude plugin enable " + name)),
                ([{"id": name, "enabled": True, "errors": ["bad manifest"]}], (f"плагин {name}: ['bad manifest']", "запусти setup")),
                ([{"id": "task-pane@elsewhere", "enabled": True}], None),
                ([{"id": "task-pane@elsewhere", "enabled": False}], ("плагин task-pane@elsewhere выключен", "claude plugin enable task-pane@elsewhere")),
                ([{"id": name, "enabled": True, "scope": "user"}, {"id": name, "enabled": False, "scope": "project"}], None),
                ([{"id": name, "enabled": False, "scope": "user"}, {"id": name, "enabled": True, "scope": "local"}],
                 (f"плагин {name} выключен", "claude plugin enable " + name)),
                ([{"id": "task-pane@a", "enabled": False}, {"id": "task-pane@b", "enabled": True}], None),
                ("not a list of plugins", ("список плагинов Claude не читается", "запусти setup"))):
            with self.subTest(listed=listed):
                real = self.runner.probe

                def probe(argv, *arguments, listed=listed, real=real, **options):
                    if argv[1:4] == ["plugin", "list", "--json"]:
                        return mock.Mock(returncode=0, stdout=json.dumps(listed), stderr="")
                    return real(argv, *arguments, **options)
                with mock.patch.object(self.runner, "probe", probe):
                    self.assertEqual(self.left(), [expected] if expected else [])

    def test_a_folder_lost_from_the_path_is_left(self):
        self.ready()
        profile = self.home / ".profile"
        record = self.ledger.shell_profiles[str(profile)]
        profile.unlink()
        what, fix = self.left()[0]
        self.assertTrue(what.startswith("новый терминал не находит "), what)
        self.assertTrue(fix.startswith("добавь в профиль оболочки: case "), fix)  # the block is not put back once deleted
        self.assertFalse(profile.exists())
        self.assertIs(self.ledger.shell_profiles[str(profile)], record)

    def test_programs_that_are_missing_broken_or_old_are_left(self):
        self.ready()
        real = self.runner.probe

        def probe(argv, *arguments, **options):
            if argv[1:] == ["--version"] and Path(argv[0]).name in ("node", "uv"):
                return mock.Mock(returncode=0, stdout="v18.1.0\n") if argv[0].endswith("node") else None
            return real(argv, *arguments, **options)
        del self.installer.environment.tools["git"]
        with mock.patch.object(self.runner, "probe", probe):
            left = self.left()
        self.assertEqual([what for what, _fix in left], ["нет git", "Node.js 18.1.0 старше 20.19", "uv не запускается"])
        self.assertEqual(left[2][1], "удали или переустанови /usr/bin/uv и запусти setup")
        self.assertIn("nvm install 22", left[1][1])

    def test_a_statem_that_does_not_start_is_left(self):
        self.ready()
        (self.home / ".local" / "bin" / "statem").unlink()
        self.assertEqual(self.left()[0], ("statem не запускается", "запусти setup"))

    def test_the_settings_of_an_agent_that_is_not_used_are_not_read(self):
        self.ready()
        (self.home / ".codex").mkdir(exist_ok=True)
        (self.home / ".codex" / "hooks.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.left(), [])

    def test_an_agent_that_is_not_there_is_named_once(self):
        self.ready()
        del self.installer.environment.tools["claude"]
        self.installer.environment.claude = AgentLogin(False, False)
        found = self.check()
        self.assertEqual([problem.what for problem in found.problems], ["нет claude"])
        self.assertNotIn("пропущены тобой", found.text())

    def test_sign_ins_are_left_unless_the_person_skipped_them(self):
        self.ready()
        self.installer.environment.claude = AgentLogin(False, False)
        self.assertEqual(self.left(), [("вход в Claude Code", "claude auth login")])
        self.chosen.skipped_steps = ["logins"]
        self.assertEqual(self.left(), [])

    def test_the_sandbox_is_a_note(self):
        self.ready()
        with mock.patch.object(type(self.installer.toolchain), "sandbox_refusal", return_value="see the page"):
            found = self.check()
        self.assertEqual((found.problems, found.notes), ([], ["see the page"]))

    def test_a_check_that_breaks_is_a_line_of_the_report(self):
        self.ready()
        with mock.patch.object(ReadinessCheck, "_logins", side_effect=TypeError("a bug")):
            self.assertEqual(self.left(), [("Входы: a bug", "запусти setup")])

    def test_both_agents_are_checked_and_a_shared_server_once(self):
        self.assertEqual(self.codex_lists({}), ([], 1))

    def test_one_command_with_other_variables_is_another_server(self):
        self.assertEqual(self.codex_lists({"env": {"KEY": "value"}}), ([], 2))

    def test_a_server_turned_off_in_codex_is_left(self):
        left, started = self.codex_lists({}, enabled=False)
        self.assertEqual((left, started), ([("MCP playwright выключен в Codex", "включи его в Codex: playwright")], 1))

    def codex_lists(self, transport: dict, **listed) -> tuple[list[tuple[str, str]], int]:
        """What is left when Codex has playwright so, and how many times that server was started."""
        self.ready(agents=("claude", "codex"))
        command = [sys.executable, "-I", str(self.server)]
        real, started = self.runner.probe, []

        def probe(argv, *arguments, **options):
            if argv[1:4] == ["mcp", "list", "--json"]:
                servers = [{"name": "playwright", "transport": {"command": command[0], "args": command[1:], **transport}, **listed},
                           {"name": "context7", "transport": {"url": "https://mcp.context7.com/mcp"}}]
                return mock.Mock(returncode=0, stdout=json.dumps(servers), stderr="")
            return real(argv, *arguments, **options)

        def trial(argv, _text, **_options):
            started.append(argv)
            return Trial(0, answered=True)
        with mock.patch.object(self.runner, "trial", trial), mock.patch.object(self.runner, "probe", probe):
            return self.left(), started.count(command)


@unittest.skipIf(os.name == "nt", "a simulated Linux machine")
class CheckCommandTest(InstallerBase):
    """`setup.sh check` and the end of an install through cli.main."""

    def run_cli(self, *arguments: str, signed_in: bool = True) -> tuple[int, str]:
        environment, shown = self.environment(), []
        if not signed_in:
            environment.claude = AgentLogin(False, False)
        with mock.patch.object(cli.OsLayout, "current", return_value=self.layout), \
                mock.patch.object(cli.Environment, "detect", return_value=environment), \
                mock.patch.object(cli, "CommandRunner", lambda dry_run=False: self.runner), \
                mock.patch("ml_setup.toolchain.shutil.which",
                           lambda name, path=None: "/usr/bin/github-mcp-server" if name == "github-mcp-server" else None), \
                mock.patch("builtins.print", lambda *texts, **_options: shown.append(" ".join(map(str, texts)))):
            code = cli.main(list(arguments))
        return code, "\n".join(shown)

    def installed(self, **options) -> tuple[int, str]:
        answers = self.home / "answers.json"
        answers.write_text(json.dumps({"agents": ["claude"], "name": "Ann", "personal_email": "a@example.org", "github": "skip"}), encoding="utf-8")
        return self.run_cli("install", "--answers", str(answers), "--yes", **options)

    def test_the_install_ends_with_the_verdict_and_keeps_its_exit_code(self):
        code, text = self.installed()
        self.assertEqual(code, EXIT_DONE, text)
        self.assertLess(text.index("→ Проверка готовности…"), text.index("✔ Сетап установлен"))
        self.assertRegex(text, r"✔ Сетап установлен: \d+ из \d+ шагов\n✔ Готово к работе\n")
        code, text = self.installed(signed_in=False)
        self.assertEqual(code, EXIT_DONE, text)
        self.assertIn("\n⚠ Осталось: вход в Claude Code\n", text)
        self.assertEqual(text.count("claude auth login"), 1, text)

    def test_check_exits_with_1_while_something_is_left(self):
        def files():
            return {str(path): path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        before = files()
        self.assertEqual(self.run_cli("check")[0], 1, "nothing is installed yet")
        self.assertEqual(files(), before)
        self.installed()
        before = files()
        code, text = self.run_cli("check")
        self.assertEqual([path for path in {**before, **files()} if before.get(path) != files().get(path)], [])
        self.assertEqual((code, "✔ Готово к работе" in text), (0, True), text)
        code, text = self.run_cli("check", signed_in=False)
        self.assertEqual(code, 1)
        self.assertIn("- claude auth login", text)

    def test_check_names_an_unfinished_install_and_a_newer_package(self):
        self.installed()
        path = self.home / ".config" / "ml-setup" / "ledger.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**record, "package": "older"}), encoding="utf-8")
        code, text = self.run_cli("check")
        self.assertEqual(code, 0)
        self.assertIn("! Пакет сетапа новее установленного: запусти setup", text)
        path.write_text(json.dumps({**record, "last_run": {"status": "stopped", "step": "mcp"}}), encoding="utf-8")
        code, text = self.run_cli("check")
        self.assertEqual(code, 1)
        self.assertIn("⚠ Осталось: установка не дошла до конца", text)

    def test_check_has_no_dry_run(self):
        with mock.patch.object(sys, "stderr"), self.assertRaises(SystemExit):
            cli.main(["check", "--dry-run"])

    def test_ctrl_c_in_the_check_leaves_the_install_done(self):
        with mock.patch.object(cli.ReadinessCheck, "run", side_effect=KeyboardInterrupt):
            code, text = self.installed()
        self.assertEqual(code, EXIT_DONE, text)
        self.assertIn("✔ Сетап установлен", text)
        self.assertIn("Проверка готовности прервана", text)

    def test_a_dry_run_says_that_it_checks_nothing(self):
        self.runner.dry_run = True
        with mock.patch.object(cli.ReadinessCheck, "run", side_effect=AssertionError("a dry run checked")):
            answers = self.home / "answers.json"
            answers.write_text(json.dumps({"agents": ["claude"], "name": "Ann", "personal_email": "a@example.org", "github": "skip"}), encoding="utf-8")
            code, text = self.run_cli("install", "--dry-run", "--yes", "--answers", str(answers))
        self.assertEqual(code, 0, text)
        self.assertRegex(text, r"· Проверка готовности +после установки")


class ReadinessTextTest(HermeticTest):
    def test_the_same_fix_is_said_once(self):
        found = Readiness([Area("One", problems=[Problem("a", "do it"), Problem("b", "do it")]), Area("Other", "fine")], ["look"])
        self.assertEqual(found.text(), "⚠ Осталось: a; b\n\n  ⚠ One    a; b\n  ✔ Other  fine\nСделай вручную:\n  - do it\nОбрати внимание:\n  ! look")


if __name__ == "__main__":
    unittest.main()
