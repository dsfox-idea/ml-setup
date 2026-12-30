"""MCP servers a layer brings (`mcp_servers` in layer.json): asked about, connected, checked and removed like the setup's
own, and the value of a token is never read, sent or written."""

from __future__ import annotations

import json
import os
import sys
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installer import REPOSITORY, InstallerBase  # noqa: E402

from ml_setup import cli  # noqa: E402
from ml_setup.layers import Layer, LayerError, LayerServer, LayerStack  # noqa: E402
from ml_setup.mcp import McpCatalog, McpServer  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.readiness import ReadinessCheck  # noqa: E402
from ml_setup.steps import SetupStopped  # noqa: E402
from ml_setup.wizard import Wizard  # noqa: E402

WIKI = {"name": "wiki", "url": "https://mcp.{{domain}}/wiki", "token_env": "WORK_TOKEN", "label": "wiki: the knowledge base"}
DEPLOY = {"name": "deploy", "command": ["python", "{{layer}}/deploy.py", "--for", "{{domain}}"], "choice": "auto"}
SECRET = "s3cret-value"


class LayerServersBase(InstallerBase):
    def layer(self, *servers: dict, name: str = "work") -> Path:
        root = self.home / name
        root.mkdir(exist_ok=True)
        (root / "layer.json").write_text(json.dumps({
            "name": name, "questions": [{"key": "domain", "text": "Domain", "default": "git.example"}], "mcp_servers": list(servers)}), encoding="utf-8")
        return root.resolve()

    def chosen(self, *servers: dict, agents=("claude", "codex"), **changes) -> Profile:
        profile = self.profile(list(agents), workplace=False)
        profile.mode = profile.codex_mode = "native"
        if servers:
            profile.layers = [str(self.layer(*servers))]
            profile.layer_answers = {"work": {"domain": "git.example"}}
        for name, value in changes.items():
            setattr(profile, name, value)
        return profile

    def claude(self) -> dict:
        return json.loads(self.read(".claude.json")).get("mcpServers", {})

    def codex(self) -> dict:
        return tomllib.loads(self.read(".codex/config.toml")).get("mcp_servers", {})

    def names(self) -> tuple[set[str], set[str]]:
        return set(self.claude()), set(self.runner.codex_servers)


class ParseTest(LayerServersBase):
    def test_a_server_is_read_with_its_defaults(self):
        layer = Layer.load(self.layer({"name": "a", "url": "https://git.example/mcp"}, DEPLOY))
        self.assertEqual(layer.mcp_servers, [LayerServer("a", "https://git.example/mcp"), LayerServer(
            "deploy", command=("python", "{{layer}}/deploy.py", "--for", "{{domain}}"), choice="auto")])

    def test_a_malformed_server_is_refused_and_the_file_is_named(self):
        url = "https://git.example/mcp"
        for bad in ("a", {"url": url}, {"name": "a"}, {"name": "a", "url": url, "command": ["x"]}, {"name": "a b", "url": url},
                    {"name": "a]\n[x", "url": url}, {"name": "--help", "url": url}, {"name": "a\n", "url": url}, {"name": "a", "command": "x"}, {"name": "a", "command": [""]},
                    {"name": "a", "command": ["x"], "token_env": "T"}, {"name": "a", "url": url, "token_env": "A B"},
                    {"name": "a", "url": url, "token_env": "T}"}, {"name": "a", "url": url, "choice": "github"},
                    {"name": "a", "url": url, "needs": "node"}, {"name": "a", "url": url, "token": SECRET}, {"name": "GitHub", "url": url}):
            with self.subTest(bad=bad), self.assertRaisesRegex(LayerError, r"work.layer\.json") as refused:
                Layer.load(self.layer(bad))
            self.assertNotIn(SECRET, str(refused.exception))

    def servers(self, *servers: dict, domain: str = "git.example", skipped=()) -> list[McpServer]:
        """The servers of the layer the setup would connect."""
        stack = LayerStack([Layer.load(self.layer(*servers))])
        found = McpCatalog(stack.mcp_servers(stack.renderer({}, {"work": {"domain": domain}}))).desired(
            self.environment(), False, Path("python3"), None, self.home, skipped)
        return [server for server in found if server.name not in ("context7", "playwright")]

    def test_an_address_is_checked_with_the_answers_in_it(self):
        self.assertEqual(self.servers(WIKI)[0].url, "https://mcp.git.example/wiki")
        for server, domain in ((WIKI, "git example"), ({"name": "a", "url": "file:///etc/{{domain}}"}, "x"), ({"name": "a", "url": "https://[{{domain}}"}, "x"),
                               ({**WIKI, "url": "http://{{domain}}/mcp"}, "git.example"), ({**WIKI, "url": "{{missing}}"}, "x"),
                               ({"name": "a", "url": "https://git.example:{{domain}}/"}, "port"),
                               ({**WIKI, "url": "http://{{domain}}\\@localhost/mcp"}, "evil.example"), ({"name": "a", "url": "https://{{domain}}@git.example/"}, "user:key"),
                               ({"name": "a", "url": "https://git.example/{{domain}}"}, "\U0001f600"), ({"name": "a", "command": ["{{domain}}"]}, "")):
            with self.subTest(server=server, domain=domain), self.assertRaisesRegex(LayerError, r"work.layer\.json.*(wiki|server a)"):
                self.servers(server, domain=domain)
        for url in ("http://localhost:8080/mcp", "http://127.0.0.1/mcp", "http://[::1]:1/mcp"):
            self.assertEqual(self.servers({**WIKI, "url": url})[0].url, url, "a token does not leave this machine")
        self.assertTrue(self.servers({"name": "a", "url": "http://git.example/mcp"}), "nothing to give away")

    def test_a_wrong_address_of_a_server_that_is_not_connected_stops_nothing(self):
        broken = {"name": "a", "url": "https://{{domain}}/"}
        self.assertEqual(self.servers(broken, domain="", skipped=["a"]), [])
        self.assertEqual(self.servers({**broken, "choice": "auto", "needs": ["no-such-tool"]}, domain=""), [])
        with self.assertRaisesRegex(LayerError, "server a"):
            self.servers(broken, domain="")


class InstallTest(LayerServersBase):
    def test_both_agents_get_the_servers_a_rerun_changes_nothing_and_uninstall_takes_them_away(self):
        self.runner._mcp_add("claude", ["claude", "mcp", "add", "--scope", "user", "mine", "--", "my-server"])
        with mock.patch.dict(os.environ, {"WORK_TOKEN": SECRET}), self.assertLogs("ml_setup", "INFO") as logged:
            installer = self.install(self.chosen(WIKI, DEPLOY))
            self.assertIn("claude: MCP wiki добавлен", installer.changes)
            again = self.install(self.chosen(WIKI, DEPLOY))
        self.assertEqual([change for change in again.changes if "MCP" in change], [])
        self.assertEqual(self.claude()["wiki"], {"type": "http", "url": "https://mcp.git.example/wiki",
                                                 "headers": {"Authorization": "Bearer ${WORK_TOKEN}"}})
        self.assertEqual(self.codex()["wiki"], {"url": "https://mcp.git.example/wiki", "bearer_token_env_var": "WORK_TOKEN"})
        script = f"{(self.home / 'work').as_posix()}/deploy.py"
        self.assertEqual(self.claude()["deploy"], {"command": str(installer.hook_python), "args": [script, "--for", "git.example"]})
        self.assertEqual(self.runner.codex_servers["deploy"], f"{installer.hook_python} {script} --for git.example")
        written = [path for path in self.home.rglob("*") if path.is_file() and SECRET.encode() in path.read_bytes()]
        self.assertEqual((written, [line for line in logged.output + list(map(str, self.runner.commands)) if SECRET in line]), ([], []))
        self.uninstall()
        self.assertEqual(self.names(), ({"mine"}, set()))

    def test_an_empty_answer_stays_a_word_of_its_own_and_a_rerun_changes_nothing(self):
        """Without it --for would take --now for its value."""
        profile = self.chosen({**DEPLOY, "command": ["python", "deploy.py", "--for", "{{domain}}", "--now"]}, layer_answers={"work": {"domain": ""}})
        self.install(profile)
        self.assertEqual(self.claude()["deploy"]["args"], ["deploy.py", "--for", "", "--now"])
        self.assertEqual([change for change in self.install(profile).changes if "MCP" in change], [])

    def test_a_server_left_out_or_without_its_layer_is_removed(self):
        self.install(self.chosen(WIKI, DEPLOY))
        self.install(self.chosen(WIKI, DEPLOY, skipped_mcp=["wiki"]))
        own = {"context7", "playwright"}
        self.assertEqual(self.names(), (own | {"deploy"}, own | {"deploy"}))
        self.install(self.chosen())
        self.assertEqual(self.names(), (own, own))

    def test_another_variable_of_the_token_is_written_to_both(self):
        self.install(self.chosen(WIKI))
        self.install(self.chosen({**WIKI, "token_env": "OTHER"}))
        self.assertEqual((self.claude()["wiki"]["headers"]["Authorization"], self.codex()["wiki"]["bearer_token_env_var"]),
                         ("Bearer ${OTHER}", "OTHER"))

    def test_a_token_the_person_gave_a_server_of_the_setup_stays(self):
        self.install(self.chosen())
        path, config = self.home / ".claude.json", self.home / ".codex" / "config.toml"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["mcpServers"]["context7"]["headers"] = {"Authorization": "Bearer ${MY_KEY}"}
        path.write_text(json.dumps(data), encoding="utf-8")
        address = 'url = "https://mcp.context7.com/mcp"\n'
        text = config.read_text(encoding="utf-8")
        self.assertIn(address, text)
        config.write_text(text.replace(address, address + 'bearer_token_env_var = "MY_KEY"\n'), encoding="utf-8")
        self.assertEqual([change for change in self.install(self.chosen()).changes if "MCP" in change], [])
        self.assertEqual((self.claude()["context7"]["headers"], self.codex()["context7"]["bearer_token_env_var"]),
                         ({"Authorization": "Bearer ${MY_KEY}"}, "MY_KEY"))

    def test_a_layer_replaces_a_server_of_the_catalogue(self):
        mirror = "https://mirror.example/context7"
        self.install(self.chosen())
        self.install(self.chosen({"name": "context7", "url": mirror}))
        self.assertEqual((self.claude()["context7"]["url"], self.codex()["context7"]["url"]), (mirror, mirror))

    def test_the_persons_own_server_is_replaced_only_with_a_yes(self):
        """Their context7 at the usual address was found by the first run; a layer's mirror comes later."""
        self.runner._mcp_add("claude", ["claude", "mcp", "add", "--scope", "user", "--transport", "http", "context7", "https://mcp.context7.com/mcp"])
        profile = self.chosen(agents=("claude",))
        self.install(profile)
        profile = self.chosen({"name": "context7", "url": "https://mirror.example/mcp"}, agents=("claude",))
        self.assertIn("claude: MCP context7 оставлен твой", self.install(profile).changes)
        self.assertEqual(self.claude()["context7"]["url"], "https://mcp.context7.com/mcp")
        self.assertNotIn("context7", self.ledger.mcp["claude"] + self.ledger.mcp_adopted["claude"])
        self.install(profile, {"mcp_conflict:context7": "yes"})
        self.assertEqual(self.claude()["context7"]["url"], "https://mirror.example/mcp")

    def test_a_table_codex_did_not_list_is_not_written_twice(self):
        config = self.home / ".codex" / "config.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text('[mcp_servers.wiki]\nurl = "https://mcp.git.example/wiki"\n', encoding="utf-8")
        probe = self.runner.probe
        self.runner.probe = lambda argv, *arguments, **options: None if argv[1:3] == ["mcp", "list"] else probe(argv, *arguments, **options)
        with self.assertRaises(SetupStopped) as stopped, self.assertLogs("ml_setup", "INFO") as logged:
            self.install(self.chosen(WIKI))
        self.assertEqual(stopped.exception.step.key, "mcp")
        self.assertIn("[mcp_servers.wiki]", "\n".join(logged.output))
        self.assertEqual(self.codex()["wiki"], {"url": "https://mcp.git.example/wiki"})
        self.assertNotIn("wiki", self.ledger.mcp["codex"])

    def test_a_server_that_needs_a_program_waits_for_it(self):
        needing = {**DEPLOY, "needs": ["work-tool"]}
        self.install(self.chosen(needing))
        self.assertNotIn("deploy", self.claude())
        with mock.patch("ml_setup.mcp.shutil.which", lambda name, **_options: "/opt/work-tool" if name == "work-tool" else None):
            self.install(self.chosen(needing))
        self.assertIn("deploy", self.claude())

    def test_a_wrong_address_stops_before_anything_changes(self):
        folder = self.layer({**WIKI, "url": "http://{{domain}}/wiki"})
        (self.home / "answers.json").write_text(json.dumps({"name": "Ann", "personal_email": "a@example.org", "agents": ["claude"],
                                                            "language": "en", "github": "skip", "work.domain": "git.example"}), encoding="utf-8")
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        self.addCleanup(cli.close_logging)
        with mock.patch.object(cli.OsLayout, "current", return_value=self.layout), \
                mock.patch.object(cli.Environment, "detect", return_value=self.environment()), \
                mock.patch.object(cli, "CommandRunner", return_value=self.runner), mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            code = cli.main(["install", "--yes", "--layer", str(folder), "--answers", str(self.home / "answers.json")])
        after = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file() and path.suffix != ".log"}
        self.assertNotEqual(code, 0)
        self.assertEqual((after, self.runner.commands), (before, []))


class QuestionTest(LayerServersBase):
    def build(self, answers: dict, previous: Profile | None = None, layers: tuple[Path, ...] = ()) -> tuple[Profile, dict]:
        asked = {}

        class Prompter(AnswersPrompter):
            def choose_many(self, key, text, options, defaults):
                asked[key] = options
                return super().choose_many(key, text, options, defaults)

        base = {"name": "Ann", "personal_email": "a@example.org", "agents": ["claude"], "language": "ru", "github": "skip"}
        wizard = Wizard(self.environment(), Prompter({**base, **answers}), previous)
        return wizard.build(wizard.sections(), list(layers)), asked

    def test_the_servers_of_a_layer_are_in_the_question_and_a_choice_is_kept(self):
        folder = self.layer(WIKI, DEPLOY, {"name": "context7", "url": "https://mirror.example/mcp"})
        profile, asked = self.build({"mcp_servers": ["playwright"]}, layers=(folder,))
        offered = dict(asked["mcp_servers"])
        self.assertEqual((set(offered), offered["wiki"], offered["context7"]),
                         ({"context7", "playwright", "wiki"}, "wiki: the knowledge base", "context7"), "what the catalogue says of its own is not true of a mirror")
        self.assertEqual(profile.skipped_mcp, ["context7", "wiki"])

    def test_a_layer_added_later_asks_about_its_servers_once(self):
        first, _asked = self.build({})
        folder = self.layer(WIKI)
        added, asked = self.build({"change": [], "mcp_servers": ["context7", "playwright"]}, first, (folder,))
        self.assertIn("mcp_servers", asked)
        self.assertEqual(added.skipped_mcp, ["wiki"])
        self.assertNotIn("mcp_servers", self.build({"change": []}, added)[1])
        self.assertNotIn("mcp_servers", self.build({"change": []}, first, (self.layer(DEPLOY, name="other"),))[1], "nothing to choose")

    def test_a_server_an_update_of_the_layer_brings_is_asked_about(self):
        profile, _asked = self.build({}, layers=(self.layer(WIKI),))
        self.layer(WIKI, {"name": "tickets", "url": "https://git.example/tickets"})
        updated, asked = self.build({"change": [], "mcp_servers": ["context7", "playwright", "wiki"]}, profile)
        self.assertIn("tickets", dict(asked["mcp_servers"]))
        self.assertEqual(updated.skipped_mcp, ["tickets"])
        self.assertNotIn("mcp_servers", self.build({"change": []}, updated)[1])


class CheckTest(LayerServersBase):
    def check(self, profile: Profile) -> list[tuple[str, str]]:
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), *[Layer.load(Path(path)) for path in profile.layers]], profile.language)
        installer = self.install(profile)
        self.changed()
        found = ReadinessCheck(installer, profile, stack).run()
        self.assertNotIn(SECRET, found.text())
        return [(problem.what, problem.fix) for problem in found.problems if "MCP" in problem.what]

    def changed(self) -> None:
        pass

    def test_a_token_that_is_not_set_is_named_and_one_that_is_set_is_not_sent(self):
        sent = []
        self.runner.post = lambda url, text, **options: sent.append((url, text, options)) or ((403, False) if "wiki" in url else (200, True))
        self.assertEqual(self.check(self.chosen(WIKI)), [("MCP wiki: не задана переменная WORK_TOKEN с токеном",
                                                          "задай WORK_TOKEN там, откуда запускаешь агента, и повтори проверку")])
        with mock.patch.dict(os.environ, {"WORK_TOKEN": SECRET}):
            self.assertEqual(self.check(self.chosen(WIKI)), [], "403: it is there and wants its token")
        self.assertTrue([url for url, _text, _options in sent if "wiki" in url])
        self.assertNotIn(SECRET, str(sent))

    def test_a_server_that_is_gone_is_missed_and_can_be_left_out(self):
        self.changed = lambda: self.runner._mcp_remove("claude", "wiki")
        with mock.patch.dict(os.environ, {"WORK_TOKEN": SECRET}):
            self.assertEqual(self.check(self.chosen(WIKI)), [("MCP wiki не подключен к Claude Code", "запусти setup")])

    def test_an_address_that_became_none_does_not_stop_the_check(self):
        profile = self.chosen(WIKI)
        self.changed = lambda: profile.layer_answers["work"].update(domain="git example")
        with mock.patch.dict(os.environ, {"WORK_TOKEN": SECRET}):
            self.assertEqual(self.check(profile), [])

    def test_what_a_server_of_a_layer_prints_is_not_shown(self):
        def trial(argv, text, **_options):
            said = mock.Mock(answered=False)
            said.reason = lambda limit, quote=True: f"код 1: {SECRET}" if quote and "deploy.py" in str(argv) else "код 1"
            said.answered = "deploy.py" not in str(argv)
            return said

        self.runner.trial = trial
        self.assertEqual([what for what, _fix in self.check(self.chosen(DEPLOY))], ["MCP deploy: код 1"])


if __name__ == "__main__":
    unittest.main()
