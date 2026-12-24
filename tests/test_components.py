"""Behaviour of the wizard's parts on their own: parsing, merging, conflicts and the questions it asks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from datetime import datetime
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

from ml_setup import files  # noqa: E402
from ml_setup.detect import AgentLogin, Environment  # noqa: E402
from ml_setup.files import BLOCK_END, BLOCK_START, Backups, FileWriter, ManagedBlock  # noqa: E402
from ml_setup.layers import Layer, LayerError, LayerStack, Question, Renderer  # noqa: E402
from ml_setup.ledger import Ledger  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.runner import CommandError, CommandRunner  # noqa: E402
from ml_setup.toolchain import ToolchainError  # noqa: E402
from ml_setup.skills import ExternalSkills  # noqa: E402
from ml_setup.settings import HookEntry, HookTable, JsonDocument, SettingKeys  # noqa: E402
from ml_setup.wizard import Wizard  # noqa: E402

REPOSITORY = Path(__file__).resolve().parent.parent


class TempDirTest(HermeticTest):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()


class CommandRunnerTest(HermeticTest):
    """Commands the setup runs on its own: no hidden waiting for input, a sign of life, a time limit."""

    def python(self, code: str) -> list[str]:
        return [sys.executable, "-I", "-c", code]

    def test_a_command_waiting_for_input_gets_end_of_input_at_once(self):
        output = CommandRunner().run(self.python("import sys; print(repr(sys.stdin.read()))"), timeout=20)
        self.assertEqual(output.strip(), "''")

    def test_a_hung_command_is_reported_while_it_runs_and_killed_at_the_limit(self):
        runner = CommandRunner(heartbeat=0.2)
        with mock.patch("sys.stderr") as stderr, self.assertRaisesRegex(CommandError, "не ответила за 1 с"):
            runner.run(self.python("import time; time.sleep(30)"), timeout=1)
        lines = "".join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn("еще идет:", lines)

    def test_a_hung_command_with_a_secret_output_does_not_show_it(self):
        code = "import time; print('hunter2', flush=True); time.sleep(30)"
        with self.assertLogs("ml_setup", "DEBUG") as logged, self.assertRaisesRegex(CommandError, "не ответила за 1 с") as caught:
            CommandRunner().run([sys.executable, "-I", self.script(code)], timeout=1, secret_output=True)
        self.assertNotIn("hunter2", f"{caught.exception} {caught.exception.reason} {logged.output}")

    def script(self, code: str) -> str:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "program.py"
        path.write_text(code, encoding="utf-8")
        return str(path)

    @unittest.skipIf(os.name == "nt", "Windows gives no output with the timeout")
    def test_what_a_hung_command_printed_is_kept_when_a_child_holds_the_pipe(self):
        child = "import time; time.sleep(8)"
        code = ("import subprocess, sys, time; print('first line', flush=True); "
                f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True); time.sleep(30)")
        with self.assertRaises(CommandError) as caught:
            CommandRunner().run([sys.executable, "-I", self.script(code)], timeout=1)
        self.assertIn("first line", caught.exception.reason)

    def test_a_failing_command_says_its_exit_code_and_output(self):
        with self.assertRaisesRegex(CommandError, "завершилась с кодом 3: boom"):
            CommandRunner().run(self.python("import sys; print('boom'); sys.exit(3)"), timeout=20)


class ProcessTreeTest(HermeticTest):
    @unittest.skipIf(os.name == "nt", "process groups are POSIX; Windows uses taskkill /T")
    def test_a_command_past_its_limit_is_stopped_with_its_children(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            code = ("import subprocess, sys, time; "
                    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                    f"open({str(pid_file)!r}, 'w').write(str(child.pid)); time.sleep(60)")
            with self.assertRaises(CommandError):
                CommandRunner(heartbeat=0.2).run([sys.executable, "-I", "-c", code], timeout=2)
            child = int(pid_file.read_text())
            for _attempt in range(50):
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    break
                except PermissionError:
                    break
                time.sleep(0.1)
            else:
                os.kill(child, 9)
                self.fail("the child of a stopped command is still running")


class AgentLoginTest(HermeticTest):
    def test_claude_status_json(self):
        logged = AgentLogin.from_claude_status(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}), False)
        self.assertEqual((logged.logged_in, logged.method, logged.plan), (True, "claude.ai", "max"))
        self.assertFalse(AgentLogin.from_claude_status(json.dumps({"loggedIn": False}), False).logged_in)

    def test_claude_key_in_environment_counts_and_garbage_does_not(self):
        self.assertTrue(AgentLogin.from_claude_status("not json", True).logged_in)
        self.assertFalse(AgentLogin.from_claude_status("", False).logged_in)
        self.assertFalse(AgentLogin.from_claude_status("[1, 2]", False).logged_in)

    def test_codex_status_lines(self):
        self.assertEqual(AgentLogin.from_codex_status("Logged in using ChatGPT\n").method, "ChatGPT")
        self.assertEqual(AgentLogin.from_codex_status("Logged in using an API key - sk-***").method, "API-ключ")
        self.assertFalse(AgentLogin.from_codex_status("Not logged in").logged_in)
        self.assertFalse(AgentLogin.from_codex_status("").logged_in)


class DetectionTest(TempDirTest):
    @unittest.skipIf(sys.platform == "win32", "a shell script stands in for the program")
    def test_a_program_installed_outside_this_shells_path_is_found_on_a_later_run(self):
        codex = self.root / ".local" / "bin" / "codex"
        codex.parent.mkdir(parents=True)
        codex.write_text("#!/bin/sh\necho 'Logged in using ChatGPT'\n", encoding="utf-8")
        codex.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            environment = Environment.detect(OsLayout(self.root, sys.platform), CommandRunner())
        self.assertEqual(environment.tools.get("codex"), str(codex))
        self.assertTrue(environment.codex.logged_in)



@unittest.skipUnless(shutil.which("git"), "needs git")
class ExternalSkillsTest(TempDirTest):
    def test_a_skill_comes_from_its_repository_at_the_pinned_commit_for_its_agents_only(self):
        upstream = self.root / "upstream"
        (upstream / "reference").mkdir(parents=True)
        (upstream / "SKILL.md").write_text("pinned", encoding="utf-8")
        (upstream / "reference" / "go.md").write_text("go", encoding="utf-8")
        git = ["git", "-C", str(upstream), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "one"], check=True)
        pinned = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        (upstream / "SKILL.md").write_text("newer", encoding="utf-8")
        subprocess.run([*git, "commit", "-qam", "two"], check=True)
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps([{"name": "review", "repo": str(upstream), "commit": pinned, "agents": ["codex"]}]))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "home" / ".codex")}):
            layout = OsLayout(self.root / "home", sys.platform)
            skills = ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog)
            self.assertEqual(skills.contents(["claude"]), {})
            contents = skills.contents(["claude", "codex"])
            base = layout.codex_dir / "skills" / "review"
        self.assertEqual(contents, {base / "SKILL.md": b"pinned", base / "reference" / "go.md": b"go"})

    def test_a_clone_takes_file_contents_only_of_the_commits_it_checks_out(self):
        upstream, first = self.upstream({"SKILL.md": "first"})
        git = ["git", "-C", str(upstream), "-c", "user.name=t", "-c", "user.email=t@t"]
        commits = [first]
        for text in ("pinned", "newer"):
            (upstream / "SKILL.md").write_text(text, encoding="utf-8")
            subprocess.run([*git, "commit", "-qam", text], check=True)
            commits.append(subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip())
        subprocess.run([*git, "config", "uploadpack.allowFilter", "true"], check=True)  # as GitHub serves
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps([{"name": "review", "repo": upstream.as_uri(), "commit": commits[1], "agents": ["codex"]}]))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "home" / ".codex")}):
            layout = OsLayout(self.root / "home", sys.platform)
            contents = ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog).contents(["codex"])
            skill = layout.codex_dir / "skills" / "review" / "SKILL.md"
        self.assertEqual(contents, {skill: b"pinned"})
        objects = subprocess.run(["git", "-C", str(layout.data_dir / "skills" / "pack"), "rev-list", "--objects", "--missing=print", "--all"],
                                 capture_output=True, text=True, check=True).stdout
        self.assertIn("?", objects, "the first commit's file stays upstream")
        # A clone pinned at the branch tip is checked out too, though HEAD is at the commit before any checkout.
        catalog.write_text(json.dumps([{"name": "review", "repo": upstream.as_uri(), "commit": commits[2], "agents": ["codex"]}]))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "tip" / ".codex")}):
            tip = OsLayout(self.root / "tip", sys.platform)
            self.assertEqual(ExternalSkills(tip, CommandRunner(), Ledger(), "git", catalog).contents(["codex"]),
                             {tip.codex_dir / "skills" / "review" / "SKILL.md": b"newer"})
        clone = layout.data_dir / "skills" / "pack"
        catalog.write_text(json.dumps([{"name": "review", "repo": upstream.as_uri(), "commit": commits[1], "agents": ["codex"]}]))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "home" / ".codex")}):
            # An edit in the clone stays.
            (clone / "SKILL.md").write_text("edited", encoding="utf-8")
            self.assertEqual(ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog).contents(["codex"]), {skill: b"edited"})


    def upstream(self, files: dict[str, str]) -> tuple[Path, str]:
        upstream = self.root / "upstream" / "pack"
        for name, text in files.items():
            (upstream / name).parent.mkdir(parents=True, exist_ok=True)
            (upstream / name).write_text(text, encoding="utf-8")
        git = ["git", "-C", str(upstream), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "one"], check=True)
        return upstream, subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    def test_skills_from_folders_of_one_repository_share_its_clone_and_carry_its_license(self):
        upstream, pinned = self.upstream({"LICENSE": "CC", "README.md": "pack", "plugins/a/skills/a/SKILL.md": "a",
                                          "plugins/a/skills/a/patterns.md": "p", "plugins/b/skills/b/SKILL.md": "b"})
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps([
            {"name": "alpha", "repo": str(upstream), "commit": pinned, "path": "plugins/a/skills/a", "license": "LICENSE", "agents": ["codex"]},
            {"name": "beta", "repo": str(upstream), "commit": pinned, "path": "plugins/b/skills/b", "agents": ["codex"]}]))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "home" / ".codex")}):
            layout = OsLayout(self.root / "home", sys.platform)
            contents = ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog).contents(["codex"])
            skills = layout.codex_dir / "skills"
        self.assertEqual(contents, {skills / "alpha" / "SKILL.md": b"a", skills / "alpha" / "patterns.md": b"p",
                                    skills / "alpha" / "LICENSE": b"CC", skills / "beta" / "SKILL.md": b"b"})
        self.assertEqual([path.name for path in (layout.data_dir / "skills").iterdir()], ["pack"])

    def test_a_catalog_that_cannot_be_installed_as_written_is_refused(self):
        upstream, pinned = self.upstream({"SKILL.md": "x"})
        catalog = self.root / "catalog.json"
        layout = OsLayout(self.root / "home", sys.platform)
        catalog.write_text(json.dumps([{"name": "a", "repo": str(upstream), "commit": pinned, "agents": ["codex"]},
                                       {"name": "b", "repo": str(upstream), "commit": "0" * 40, "agents": ["codex"]}]))
        with self.assertRaises(ValueError):
            ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog)
        catalog.write_text(json.dumps([{"name": "a", "repo": str(upstream), "commit": pinned, "path": "missing", "agents": ["codex"]}]))
        with self.assertRaises(ValueError):
            ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog).contents(["codex"])

    def test_the_clone_is_named_after_the_repository_on_any_os(self):
        for repo in ("https://github.com/o/pack.git", "git@github.com:o/pack.git", "C:\\tmp\\upstream\\pack", "/tmp/upstream/pack/"):
            with self.subTest(repo=repo):
                self.assertEqual(ExternalSkills.clone_name({"repo": repo}), "pack")

    def test_the_catalog_license_wins_and_nothing_outside_the_clone_is_read(self):
        upstream, pinned = self.upstream({"LICENSE": "repository license", "skill/LICENSE": "folder license", "skill/SKILL.md": "ok"})
        outside = self.root / "secret.txt"
        outside.write_text("private", encoding="utf-8")
        catalog = self.root / "catalog.json"
        layout = OsLayout(self.root / "home", sys.platform)

        def install(**entry):
            catalog.write_text(json.dumps([{"name": "sample", "repo": str(upstream), "commit": pinned, "agents": ["codex"], **entry}]))
            return ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog).contents(["codex"])

        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "home" / ".codex")}):
            contents = install(path="skill", license="LICENSE")
            self.assertEqual(contents[layout.codex_dir / "skills" / "sample" / "LICENSE"], b"repository license")
            for entry in ({"path": "../../secret.txt"}, {"path": str(self.root)}, {"path": "skill", "license": "../../../secret.txt"}):
                with self.subTest(entry=entry), self.assertRaises(ValueError):
                    install(**entry)

    def test_a_dry_run_plans_a_shared_clone_once_and_a_moved_repository_is_fetched_from_its_new_place(self):
        upstream, pinned = self.upstream({"a/SKILL.md": "a", "b/SKILL.md": "b"})
        catalog = self.root / "catalog.json"
        layout = OsLayout(self.root / "home", sys.platform)
        entries = [{"name": name, "repo": str(upstream), "commit": pinned, "path": name, "agents": ["codex"]} for name in ("a", "b")]
        catalog.write_text(json.dumps(entries))
        planner = CommandRunner(dry_run=True)
        ExternalSkills(layout, planner, Ledger(), "git", catalog).contents(["codex"])
        self.assertEqual(sum(" clone " in step for step in planner.planned), 1)
        ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog).contents(["codex"])
        moved = self.root / "moved" / "pack"
        shutil.copytree(upstream, moved)
        catalog.write_text(json.dumps([{**entries[0], "repo": str(moved)}]))
        ExternalSkills(layout, CommandRunner(), Ledger(), "git", catalog).contents(["codex"])
        origin = subprocess.run(["git", "-C", str(layout.data_dir / "skills" / "pack"), "remote", "get-url", "origin"],
                                capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(origin, str(moved))
        catalog.write_text(json.dumps([{**entries[0], "path": "added-later"}]))
        self.assertEqual(ExternalSkills(layout, CommandRunner(dry_run=True), Ledger(), "git", catalog).contents(["codex"]), {})

    def test_the_shipped_catalog_names_one_commit_per_repository_and_a_license_for_each_folder_skill(self):
        entries = json.loads((REPOSITORY / "skills" / "catalog.json").read_text(encoding="utf-8"))
        ExternalSkills(OsLayout(self.root / "home", sys.platform), CommandRunner(), Ledger(), "git")
        for entry in entries:
            with self.subTest(skill=entry["name"]):
                self.assertRegex(entry["commit"], r"^[0-9a-f]{40}$")
                if entry.get("path"):
                    self.assertTrue(entry.get("license"), "a skill taken from a folder carries the repository's license")

class ProfileTest(TempDirTest):
    def valid(self, **changes) -> Profile:
        data = {"agents": ["claude"], "name": "Ann", "personal_email": "a@example.org", **changes}
        return Profile(**data)

    def test_a_saved_choice_of_a_step_the_setup_dropped_still_loads(self):
        (self.root / Profile.FILE).write_text(json.dumps({"agents": ["codex"], "name": "Ann", "personal_email": "a@example.org",
                                                          "skipped_steps": ["logins", "codex_security"]}))
        profile = Profile.load(self.root)
        profile.validate()
        self.assertEqual(profile.skipped_steps, ["logins"])

    def test_validation_rejects_bad_answers(self):
        self.valid().validate()
        for changes in ({"agents": []}, {"agents": ["cursor"]}, {"personal_email": "nope"}, {"name": " "},
                        {"work_email": "nope"}, {"address_form": "x"}, {"permission_mode": "yolo"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.valid(**changes).validate()

    def test_round_trip_and_unknown_answer_fields(self):
        profile = self.valid(github_mcp=False)
        profile.save(self.root)
        self.assertEqual(Profile.load(self.root), profile)
        self.assertIsNone(Profile.load(self.root / "absent"))
        with self.assertRaises(ValueError):
            Profile.from_answers({"agents": ["claude"], "colour": "red"})


class DroppedOptionalServersTest(HermeticTest):
    """Profiles and answers files written while the setup still offered optional MCP servers."""

    def test_a_saved_profile_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            saved = {"agents": ["claude"], "name": "Ann", "personal_email": "a@example.org", "optional_mcp": ["figma"]}
            (Path(directory) / Profile.FILE).write_text(json.dumps(saved), encoding="utf-8")
            profile = Profile.load(Path(directory))
        profile.validate()
        self.assertEqual((profile.name, profile.agents), ("Ann", ["claude"]))

    def test_an_answers_file_is_accepted(self):
        environment = Environment(OsLayout(Path("/tmp"), "linux"))
        environment.claude, environment.codex, environment.gh_logged_in = AgentLogin(True, True), AgentLogin(False, False), False
        answers = {"agents": ["claude"], "name": "Ann", "personal_email": "a@example.org", "github": "skip", "optional_mcp": ["figma"]}
        wizard = Wizard(environment, AnswersPrompter(answers), None)
        self.assertEqual(wizard.build(wizard.sections(), []).agents, ["claude"])


class RendererTest(HermeticTest):
    def test_unknown_variable_is_an_error(self):
        self.assertEqual(Renderer({"a": "1"}).render("x{{a}}y", "t"), "x1y")
        with self.assertRaises(LayerError):
            Renderer({}).render("{{missing}}", "t")

    def test_later_layer_appends_to_the_same_file(self):
        core = Layer.load(REPOSITORY / "layers" / "core")
        workplace = Layer.load(REPOSITORY / "tests" / "fixtures" / "workplace-layer")
        profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org", layer_answers={"sample-workplace": {"login": "ann"}})
        stack = LayerStack([core, workplace])
        layout = OsLayout(Path(tempfile.gettempdir()).resolve(), "linux")
        files = stack.files(layout, stack.renderer(profile.template_vars(), profile.layer_answers))
        publish = files[layout.resolve("claude:phases/publish.md")].decode()
        self.assertLess(publish.index("PUB-3."), publish.index("PUB-4."))
        self.assertNotIn(layout.resolve("claude:hooks/test_phase_context.py"), files)

    def test_pstack_layer_installs_its_skills_unchanged_next_to_their_license(self):
        pstack = Layer.load(REPOSITORY / "layers" / "pstack")
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), pstack])
        profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org")
        layout = OsLayout(Path(tempfile.gettempdir()).resolve(), "linux")
        files = stack.files(layout, stack.renderer(profile.template_vars(), profile.layer_answers), profile.agents)
        pairs = pstack.expand_files(layout, profile.agents)
        # An explicit list: a file dropped from the repository or from the expansion is caught.
        self.assertEqual(sorted(destination for _source, destination in pairs), sorted(
            layout.resolve(f"claude:skills/{name}") for name in (
                "LICENSE-pstack", "benchmark-checklist/SKILL.md", "blast-radius/SKILL.md", "correct/SKILL.md",
                "create-verification-skill/SKILL.md",
                "create-verification-skill/references/feature-map-example/README.md",
                "create-verification-skill/references/feature-map-example/create-note.md",
                "create-verification-skill/references/feature-map-example/search.md")))
        for source, destination in pairs:
            with self.subTest(source=source.name):
                self.assertEqual(files[destination], source.read_bytes())
        for name in ("benchmark-checklist", "blast-radius", "correct", "create-verification-skill"):
            skill = files[layout.resolve(f"claude:skills/{name}/SKILL.md")].decode().replace("\r\n", "\n")
            self.assertTrue(skill.startswith(f"---\nname: {name}\n"))
            # Started by hand only: `correct` commits on the current branch.
            self.assertIn("\ndisable-model-invocation: true\n", skill.split("\n---\n", 1)[0] + "\n")
            self.assertIn("../LICENSE-pstack", skill)
        self.assertIn(layout.resolve("claude:skills/LICENSE-pstack"), files)
        # Agents run commands without a terminal: interactive top waits for one.
        checklist = files[layout.resolve("claude:skills/benchmark-checklist/SKILL.md")].decode()
        self.assertRegex(checklist, r"Linux: [^.]*`top -bn1`")
        self.assertNotIn("`top`", checklist)
        self.assertEqual(pstack.expand_files(layout, ["codex"]), [])

    def test_answers_with_backslashes_and_quotes_stay_text(self):
        workplace = Layer.load(REPOSITORY / "tests" / "fixtures" / "workplace-layer")
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), workplace])
        profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org",
                          layer_answers={"sample-workplace": {"login": 'C:\\src "x"'}})
        config = stack.hook_config(stack.renderer(profile.template_vars(), profile.layer_answers))
        self.assertEqual(config["workplace_roots"], ['~/work/C:\\src "x"'])

    def test_a_list_answer_becomes_list_items_and_its_first_value_in_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "rules.md").write_text("Main copy: {{roots}}.", encoding="utf-8")
            (root / "layer.json").write_text(json.dumps({
                "name": "multi", "rules": "rules.md",
                "questions": [{"key": "roots", "text": "Copies, comma-separated", "list": True},
                              {"key": "login", "text": "Login"}],
                "hook_config": {"workplace_roots": ["{{roots}}", "~/work/{{login}}"], "mount_roots": ["{{roots}}"],
                                "note": "{{roots}} and more"}}), encoding="utf-8")
            stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), Layer.load(root)])
            for answer, roots, first in ((" ~/a , /mnt/b,,", ["~/a", "/mnt/b"], "~/a"), ("~/a", ["~/a"], "~/a"), ("", [], "")):
                with self.subTest(answer=answer):
                    profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org",
                                      layer_answers={"multi": {"roots": answer, "login": "a,b"}})
                    renderer = stack.renderer(profile.template_vars(), profile.layer_answers)
                    config = stack.hook_config(renderer)
                    self.assertEqual(config["workplace_roots"], roots + ["~/work/a,b"])
                    self.assertEqual(config["mount_roots"], roots)
                    self.assertEqual(config["note"], f"{first} and more")
                    self.assertIn(f"Main copy: {first}.", stack.rules_text(renderer, "claude"))
            (root / "layer.json").write_text(json.dumps({"name": "multi", "questions": [
                {"key": "roots", "text": "x", "list": "yes"}]}), encoding="utf-8")
            with self.assertRaises(LayerError):
                Layer.load(root)

    def test_a_later_plain_answer_or_var_with_the_same_name_is_text(self):
        first = Layer(Path("."), "first", questions=[Question("x", "Copies", many=True)])
        plain = Layer(Path("."), "plain", questions=[Question("x", "Label")], hook_config={"labels": ["{{x}}"], "label": "{{x}}"})
        stack = LayerStack([first, plain])
        config = stack.hook_config(stack.renderer({}, {"first": {"x": "one,two"}, "plain": {"x": "Smith, Jr."}}))
        self.assertEqual(config, {"labels": ["Smith, Jr."], "label": "Smith, Jr."})
        overridden = Layer(Path("."), "var", vars={"x": "a,b"}, hook_config={"labels": ["{{x}}"]})
        stack = LayerStack([first, overridden])
        self.assertEqual(stack.hook_config(stack.renderer({}, {"first": {"x": "one,two"}}))["labels"], ["a,b"])

    def test_the_wizard_takes_an_empty_list_and_a_list_default_gives_its_first_value(self):
        layer = Layer(Path("."), "work", questions=[Question("roots", "Roots", many=True),
                                                    Question("config", "Config", "{{roots}}/config")])
        profile = Profile()
        Wizard(None, AnswersPrompter({"work.roots": "/a, /b"}), None).layer_answers(profile, [layer], set())
        self.assertEqual(profile.layer_answers["work"], {"roots": "/a, /b", "config": "/a/config"})
        profile = Profile()
        Wizard(None, AnswersPrompter({"work.roots": ""}), None).layer_answers(profile, [layer], set())
        self.assertEqual(profile.layer_answers["work"]["roots"], "")

    def test_duplicate_layer_names_and_bad_manifests_are_refused(self):
        core = Layer.load(REPOSITORY / "layers" / "core")
        with self.assertRaises(LayerError):
            LayerStack([core, core])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(LayerError):
                Layer.load(Path(directory))
            (Path(directory) / "layer.json").write_text(json.dumps({"name": "x", "colour": 1}), encoding="utf-8")
            with self.assertRaises(LayerError):
                Layer.load(Path(directory))

    def test_targets_cannot_leave_their_root(self):
        layout = OsLayout(Path(tempfile.gettempdir()).resolve(), "linux")
        for target in ("claude:../escape", "nowhere:x", "claude:"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                layout.resolve(target)


class ManagedBlockTest(TempDirTest):
    def test_insert_replace_and_remove_keep_foreign_text(self):
        path = self.root / "CLAUDE.md"
        foreign = "<!-- other:start -->\nTheir block\n<!-- other:end -->\n"
        path.write_text(foreign, encoding="utf-8")
        block = ManagedBlock(path)
        path.write_text(block.merged("Rule one"), encoding="utf-8")
        self.assertTrue(path.read_text().startswith(BLOCK_START))
        path.write_text(block.merged("Rule two"), encoding="utf-8")
        text = path.read_text()
        self.assertIn("Rule two", text)
        self.assertNotIn("Rule one", text)
        self.assertEqual(text.count(BLOCK_START), 1)
        self.assertEqual(block.without_block(), foreign)

    def test_rules_installed_by_hand_are_wrapped_not_duplicated(self):
        path = self.root / "CLAUDE.md"
        path.write_text("Rule one\n\nTheir notes\n", encoding="utf-8")
        merged = ManagedBlock(path).merged("Rule one")
        self.assertEqual(merged.count("Rule one"), 1)
        self.assertIn(f"{BLOCK_END}\nTheir notes", merged)

    def test_file_without_block_has_nothing_to_remove(self):
        path = self.root / "AGENTS.md"
        path.write_text("plain", encoding="utf-8")
        self.assertIsNone(ManagedBlock(path).without_block())
        self.assertIsNone(ManagedBlock(self.root / "absent.md").without_block())


class SettingsTest(TempDirTest):
    def document(self, data: dict) -> JsonDocument:
        path = self.root / "settings.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return JsonDocument(path)

    def test_keys_are_set_and_previous_values_come_back(self):
        document = self.document({"permissions": {"defaultMode": "default", "allow": ["Bash(ls)"]}, "theme": "light"})
        record: dict = {}
        SettingKeys(document, record).apply({"permissions": {"defaultMode": "auto", "allow": ["Read", "Bash(ls)"]}, "new": 1})
        self.assertEqual(document.data["permissions"], {"defaultMode": "auto", "allow": ["Bash(ls)", "Read"]})
        self.assertEqual(document.data["new"], 1)
        SettingKeys(document, record).remove_all()
        self.assertEqual(document.data, {"permissions": {"defaultMode": "default", "allow": ["Bash(ls)"]}, "theme": "light"})

    def test_a_key_dropped_from_the_setup_is_restored_and_hand_edits_survive(self):
        document = self.document({})
        record: dict = {}
        SettingKeys(document, record).apply({"a": {"b": 1}, "c": 2})
        document.data["c"] = 99
        SettingKeys(document, record).apply({"a": {"b": 1}})
        self.assertEqual(document.data, {"a": {"b": 1}, "c": 99})
        SettingKeys(document, record).remove_all()
        self.assertEqual(document.data, {"c": 99})

    def test_list_items_a_layer_no_longer_adds_are_taken_out(self):
        document = self.document({"permissions": {"allow": ["Mine"]}})
        record: dict = {}
        SettingKeys(document, record).apply({"permissions": {"allow": ["Read", "Layer"]}})
        SettingKeys(document, record).apply({"permissions": {"allow": ["Read"]}})
        self.assertEqual(document.data["permissions"]["allow"], ["Mine", "Read"])
        SettingKeys(document, record).remove_all()
        self.assertEqual(document.data["permissions"]["allow"], ["Mine"])

    def test_hook_table_is_idempotent_and_leaves_foreign_hooks(self):
        foreign = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "their-hook"}]}]}}
        document = self.document(foreign)
        entries = [HookEntry("Stop", "", "ours", 30), HookEntry("PreToolUse", "Bash", "gate", 900)]
        table = HookTable(document)
        table.add(entries)
        table.add(entries)
        self.assertEqual(len(document.data["hooks"]["Stop"][0]["hooks"]), 2)
        self.assertEqual(document.data["hooks"]["PreToolUse"], [{"matcher": "Bash", "hooks": [{"type": "command", "command": "gate", "timeout": 900}]}])
        table.remove(entries)
        self.assertEqual(document.data, foreign)

    def test_broken_json_is_reported_not_overwritten(self):
        path = self.root / "settings.json"
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            JsonDocument(path)


class FileWriterTest(TempDirTest):
    def writer(self, answers: dict, ledger: Ledger | None = None) -> FileWriter:
        return FileWriter(ledger or Ledger(), AnswersPrompter(answers), Backups(self.root / "backups"), self.root, dry_run=False)

    def test_a_file_kept_after_a_killed_write_is_the_persons_again(self):
        path = self.root / "a.md"
        path.write_text("mine", encoding="utf-8")
        ledger = Ledger(pending=[str(path)])
        self.writer({"conflict:a.md": "keep"}, ledger).write(path, b"setup's")
        self.assertEqual(ledger.pending, [])
        self.writer({}, ledger).remove_unowned(set())
        self.assertEqual(path.read_text(encoding="utf-8"), "mine")

    def test_folders_a_removal_empties_go_but_not_near_home(self):
        skills = self.root / ".codex" / "skills"
        dropped, kept = skills / "dropped" / "references" / "a.md", skills / "kept" / "SKILL.md"
        theirs = skills / "dropped-too" / "notes.md"
        ledger = Ledger()
        writer = self.writer({}, ledger)
        for path in (dropped, kept, skills / "dropped" / "SKILL.md", skills / "dropped-too" / "SKILL.md"):
            writer.write(path, b"skill")
        theirs.write_text("the person's", encoding="utf-8")
        self.writer({}, ledger).remove_unowned({kept})
        self.assertFalse((skills / "dropped").exists(), "a folder the removal emptied goes, nested ones too")
        self.assertTrue(theirs.is_file(), "a folder with the person's file stays")
        self.assertTrue(kept.is_file())
        self.writer({}, ledger).remove_unowned(set())
        self.assertTrue(skills.is_dir(), "~/.codex/skills stays even when empty: the agent owns it")

    def test_an_update_cut_short_is_still_the_setups_file_on_uninstall(self):
        from ml_setup.ledger import digest

        path = self.root / "hook.py"
        path.write_bytes(b"new version")  # replaced on disk, the ledger not told yet
        ledger = Ledger(files={str(path): digest(b"old version")}, pending=[str(path)])
        self.writer({}, ledger).remove_unowned(set())
        self.assertFalse(path.exists())
        self.assertEqual((ledger.files, ledger.pending), ({}, []))

    def test_two_runs_in_one_second_keep_their_own_backups(self):
        path = self.root / "config.toml"
        path.write_text("first run's", encoding="utf-8")
        first = Backups(self.root / "backups").save(path, self.root)
        path.write_text("second run's", encoding="utf-8")
        second = Backups(self.root / "backups").save(path, self.root)
        self.assertNotEqual(first, second)
        self.assertEqual(second.read_text(encoding="utf-8"), "second run's")

    def test_two_runs_on_one_tick_of_a_coarse_clock_keep_their_own_backups(self):
        # The Windows clock can give two runs the same microseconds.
        path = self.root / "config.toml"
        path.write_text("first run's", encoding="utf-8")
        with mock.patch.object(files, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 6, 7, 3, 16, 467828)
            first = Backups(self.root / "backups").save(path, self.root)
            path.write_text("second run's", encoding="utf-8")
            second = Backups(self.root / "backups").save(path, self.root)
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_text(encoding="utf-8"), "first run's")
        self.assertEqual(second.read_text(encoding="utf-8"), "second run's")

    def test_a_file_saved_twice_in_one_run_keeps_its_first_backup(self):
        backups = Backups(self.root / "backups")
        path = self.root / "config.toml"
        path.write_text("mine", encoding="utf-8")
        first = backups.save(path, self.root)
        path.write_text("mine and the setup's", encoding="utf-8")
        self.assertEqual(backups.save(path, self.root), first)
        self.assertEqual(first.read_text(encoding="utf-8"), "mine")

    def test_same_content_is_taken_over_and_changed_own_file_is_replaced(self):
        path = self.root / "a.md"
        path.write_text("v1", encoding="utf-8")
        writer = self.writer({})
        writer.write(path, b"v1")
        self.assertEqual(writer.changes, [])
        writer.write(path, b"v2")
        self.assertEqual(path.read_bytes(), b"v2")
        self.assertEqual([item.read_text() for item in (self.root / "backups").rglob("a.md")], ["v1"])

    def test_persons_file_is_kept_or_backed_up_as_answered(self):
        path = self.root / "b.md"
        path.write_text("mine", encoding="utf-8")
        self.writer({"conflict": "keep"}).write(path, b"setup")
        self.assertEqual(path.read_text(), "mine")
        self.writer({"conflict": "backup"}).write(path, b"setup")
        self.assertEqual(path.read_text(), "setup")
        self.assertEqual([item.read_text() for item in (self.root / "backups").rglob("b.md")], ["mine"])

    def test_taken_over_file_comes_back_after_the_setup_version_changed(self):
        ledger = Ledger()
        writer = self.writer({}, ledger)
        path = self.root / "same.md"
        path.write_text("v1", encoding="utf-8")
        writer.write(path, b"v1")
        writer.write(path, b"v2")
        writer.remove_unowned(set())
        self.assertEqual(path.read_text(), "v1")

    def test_old_ledger_with_a_list_of_blocks_loads(self):
        (self.root / "ledger.json").write_text(json.dumps({"blocks": ["/x/CLAUDE.md"], "files": {}}), encoding="utf-8")
        self.assertEqual(Ledger.load(self.root).blocks, {"/x/CLAUDE.md": {"created": False, "wrapped": None, "digest": None}})

    def test_dropped_files_are_removed_only_when_unchanged(self):
        ledger = Ledger()
        writer = self.writer({}, ledger)
        kept, edited = self.root / "kept.md", self.root / "edited.md"
        writer.write(kept, b"k")
        writer.write(edited, b"e")
        edited.write_text("edited by hand", encoding="utf-8")
        writer.remove_unowned(set())
        self.assertFalse(kept.exists())
        self.assertTrue(edited.exists())
        self.assertEqual(ledger.files, {})


class WizardTest(HermeticTest):
    def environment(self, claude: AgentLogin, codex: AgentLogin, gh: bool = True) -> Environment:
        environment = Environment(OsLayout(Path("/tmp"), "linux"))
        environment.claude, environment.codex, environment.gh_logged_in = claude, codex, gh
        environment.git_name, environment.git_email = "Ann", "a@example.org"
        return environment

    def wizard(self, environment: Environment, answers: dict, previous: Profile | None = None) -> Wizard:
        return Wizard(environment, AnswersPrompter(answers), previous)

    def test_both_logged_in_asks_nothing_about_agents(self):
        both = self.environment(AgentLogin(True, True), AgentLogin(True, True))
        self.assertEqual(self.wizard(both, {"agents": ["codex"]}).agents(), ["claude", "codex"])

    def test_missing_login_asks_with_logged_in_agent_as_default(self):
        only_codex = self.environment(AgentLogin(True, False), AgentLogin(True, True))
        self.assertEqual(self.wizard(only_codex, {}).agents(), ["codex"])
        self.assertEqual(self.wizard(only_codex, {"agents": ["claude", "codex"]}).agents(), ["claude", "codex"])
        nothing = self.environment(AgentLogin(False, False), AgentLogin(False, False))
        self.assertEqual(self.wizard(nothing, {}).agents(), ["claude"])

    def test_first_run_profile_uses_git_identity_defaults(self):
        environment = self.environment(AgentLogin(True, True), AgentLogin(False, False), gh=False)
        wizard = self.wizard(environment, {"agents": ["claude"], "github": "skip"})
        profile = wizard.build(wizard.sections(), [])
        self.assertEqual((profile.name, profile.personal_email), ("Ann", "a@example.org"))
        self.assertFalse(profile.github_mcp)

    def test_a_first_run_takes_the_modes_of_an_answers_file_and_is_native_without_them(self):
        environment = self.environment(AgentLogin(True, True), AgentLogin(True, True), gh=False)
        for answers, expected in (({}, ("native", "native")),
                                  ({"mode": "classic", "codex_mode": "classic"}, ("classic", "classic"))):
            with self.subTest(answers=answers):
                wizard = self.wizard(environment, {"agents": ["claude", "codex"], "github": "skip", **answers})
                profile = wizard.build(wizard.sections(), [])
                self.assertEqual((profile.mode, profile.codex_mode), expected)

    def test_unticked_optional_steps_are_kept_and_only_the_relevant_ones_are_offered(self):
        environment = self.environment(AgentLogin(True, False), AgentLogin(True, True), gh=False)
        wizard = self.wizard(environment, {"agents": ["codex"], "github": "skip", "optional_steps": []})
        profile = wizard.build(wizard.sections(), [])
        self.assertEqual(profile.skipped_steps, ["logins"], "plugins need Claude, gh GitHub MCP, layer commands a layer")
        later = self.wizard(environment, {"change": []}, previous=profile)
        self.assertEqual(later.build(later.sections(), []).skipped_steps, ["logins"])
        full = Profile(agents=["claude"], name="Ann", personal_email="a@example.org", github_mcp=True)
        chosen = self.wizard(environment, {"optional_steps": ["plugins"]}).optional_steps(full)
        self.assertEqual(chosen, ["logins", "gh"])

    def test_layer_commands_are_offered_only_for_a_layer_with_a_command_for_the_chosen_agents(self):
        environment = self.environment(AgentLogin(True, True), AgentLogin(True, False), gh=False)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name, commands in (("plain", []), ("codex-only", [{"title": "T", "run": ["x"], "requires_agents": ["codex"]}]),
                               ("tool", [{"title": "T", "run": ["x"]}])):
            (Path(folder.name) / name).mkdir()
            (Path(folder.name) / name / "layer.json").write_text(json.dumps({"name": name, "commands": commands}),
                                                                 encoding="utf-8")
        for layers, offered in ((["plain"], False), (["codex-only"], False), (["plain", "tool"], True)):
            with self.subTest(layers=layers):
                wizard = self.wizard(environment, {"agents": ["claude"], "github": "skip", "optional_steps": []})
                profile = wizard.build(wizard.sections(), [Path(folder.name) / name for name in layers])
                self.assertEqual("layer_commands" in profile.skipped_steps, offered)

    def test_a_skip_of_a_step_hidden_for_now_is_kept(self):
        environment = self.environment(AgentLogin(True, True), AgentLogin(True, True), gh=False)
        previous = Profile(agents=["claude"], name="Ann", personal_email="a@example.org", skipped_steps=["layer_commands"])
        wizard = self.wizard(environment, {"change": ["steps"], "optional_steps": ["logins", "plugins", "gh"]}, previous)
        self.assertEqual(wizard.build(wizard.sections(), []).skipped_steps, ["layer_commands"])

    def test_changing_agents_on_a_later_run_asks_even_when_both_are_signed_in(self):
        previous = Profile(agents=["claude", "codex"], name="Ann", personal_email="a@example.org")
        environment = self.environment(AgentLogin(True, True), AgentLogin(True, True))
        wizard = self.wizard(environment, {"change": ["agents"], "agents": ["claude"]}, previous)
        self.assertEqual(wizard.build(wizard.sections(), []).agents, ["claude"])

    def test_layer_question_default_uses_earlier_answers(self):
        workplace = Layer.load(REPOSITORY / "tests" / "fixtures" / "workplace-layer")
        workplace.questions.append(type(workplace.questions[0])("area", "Area", "junk/{{login}}"))
        profile = Profile(agents=["claude"], name="Ann", personal_email="a@example.org")
        environment = self.environment(AgentLogin(True, True), AgentLogin(True, True))
        self.wizard(environment, {"sample-workplace.login": "ann"}).layer_answers(profile, [workplace], set())
        self.assertEqual(profile.layer_answers["sample-workplace"]["area"], "junk/ann")

    def test_second_run_changes_only_chosen_sections(self):
        previous = Profile(agents=["claude"], name="Ann", personal_email="a@example.org")
        environment = self.environment(AgentLogin(True, True), AgentLogin(True, True))
        wizard = self.wizard(environment, {"change": ["personal"], "name": "Anna"}, previous)
        profile = wizard.build(wizard.sections(), [])
        self.assertEqual((profile.name, profile.agents), ("Anna", ["claude"]))


class WindowsPowershellTest(HermeticTest):
    def test_inherited_module_path_is_dropped_for_the_installers(self):
        import os
        from unittest import mock

        from ml_setup.toolchain import windows_powershell_env

        with mock.patch.dict(os.environ, {"PSModulePath": "C:/pwsh7/Modules", "KEEP": "1"}):
            environment = windows_powershell_env()
        self.assertNotIn("PSModulePath", environment)
        self.assertEqual(environment["KEEP"], "1")


class WindowsInstallerTest(HermeticTest):
    def test_agent_installers_run_without_the_inherited_module_path(self):
        import os
        from unittest import mock

        from ml_setup.runner import CommandRunner
        from ml_setup.toolchain import Toolchain

        environment = Environment(OsLayout(Path("C:/Users/ann"), "win32"))
        environment.refresh = lambda runner: None
        runner = CommandRunner()
        calls = []
        runner.run = lambda argv, **kwargs: calls.append((argv, kwargs.get("env"))) or ""
        toolchain = Toolchain(environment, runner, AnswersPrompter({}))
        with mock.patch.dict(os.environ, {"PSModulePath": "C:/pwsh7/Modules"}):
            toolchain._install("claude")
            toolchain._install("codex")
        self.assertEqual(len(calls), 2)
        for argv, env in calls:
            self.assertEqual(argv[0], "powershell")
            self.assertIsNotNone(env)
            self.assertNotIn("PSModulePath", env)


class GithubMcpPathTest(TempDirTest):
    @unittest.skipUnless(sys.platform == "win32", "only Windows finds a program under another spelling of its suffix")
    def test_the_server_keeps_the_path_it_was_registered_with(self):
        from ml_setup.runner import CommandRunner
        from ml_setup.toolchain import Toolchain

        toolchain = Toolchain(Environment(OsLayout(self.root, "win32")), CommandRunner(), AnswersPrompter({}))
        target = self.root / ".local/share/ml-setup/bin/github-mcp-server.exe"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"MZ")
        self.assertEqual(str(toolchain.github_mcp_server(None)), str(target))


class ClaudeFromNpmTest(TempDirTest):
    """downloads.claude.ai answers 403 in some networks: the binary then comes from its npm platform package."""

    BINARY = b"claude binary"

    def package(self, integrity: str | None = None):
        import base64
        import hashlib
        import io
        import tarfile

        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo("package/claude")
            info.size = len(self.BINARY)
            archive.addfile(info, io.BytesIO(self.BINARY))
        tarball = buffer.getvalue()
        digest = integrity or "sha512-" + base64.b64encode(hashlib.sha512(tarball).digest()).decode()
        meta = json.dumps({"dist": {"tarball": "https://registry.example/claude.tgz", "integrity": digest}}).encode()
        self.urls = []

        def opener(url, timeout):
            self.urls.append(url)
            return io.BytesIO(tarball if url.endswith(".tgz") else meta)
        return opener

    def toolchain(self, official_fails: bool, opener):
        from ml_setup.toolchain import ClaudeFromNpm, Toolchain

        environment = Environment(OsLayout(self.root, "linux"))
        environment.refresh = lambda runner: None
        runner = CommandRunner()

        def run(argv, **kwargs):
            if official_fails:
                raise CommandError("curl: (22) The requested URL returned error: 403", " ".join(argv), "403")
            return ""
        runner.run = run
        toolchain = Toolchain(environment, runner, AnswersPrompter({}))
        toolchain.claude_npm = ClaudeFromNpm(environment.layout, opener)
        return toolchain

    def test_the_official_installer_is_tried_first(self):
        self.toolchain(False, self.package())._install("claude")
        self.assertEqual(self.urls, [])
        self.assertFalse((self.root / ".local" / "bin" / "claude").exists())

    def test_a_blocked_official_installer_falls_back_to_the_npm_registry(self):
        self.toolchain(True, self.package())._install("claude")
        binary = self.root / ".local" / "bin" / "claude"
        self.assertEqual(binary.read_bytes(), self.BINARY)
        self.assertTrue(os.access(binary, os.X_OK))
        self.assertIn("/@anthropic-ai/claude-code-linux-", self.urls[0])
        self.assertTrue(self.urls[0].endswith("/stable"))

    def test_a_package_that_does_not_match_its_checksum_is_not_installed(self):
        from ml_setup.toolchain import ToolchainError

        with self.assertRaises(ToolchainError) as caught:
            self.toolchain(True, self.package(integrity="sha512-AAAA"))._install("claude")
        self.assertIn("контрольная сумма", str(caught.exception))
        self.assertIn("403", str(caught.exception), "the official installer's failure is named too")
        self.assertFalse((self.root / ".local" / "bin" / "claude").exists())

    def test_a_registry_answer_cut_short_names_both_sources(self):
        import http.client

        from ml_setup.toolchain import ToolchainError

        def cut(url, timeout):
            raise http.client.IncompleteRead(b"partial")
        with self.assertRaises(ToolchainError) as caught:
            self.toolchain(True, cut)._install("claude")
        self.assertIn("403", str(caught.exception))

    def test_when_both_sources_fail_the_error_names_both(self):
        from ml_setup.toolchain import ToolchainError

        def offline(url, timeout):
            raise OSError("Name or service not known")
        with self.assertRaises(ToolchainError) as caught:
            self.toolchain(True, offline)._install("claude")
        self.assertIn("403", str(caught.exception))
        self.assertIn("Name or service not known", str(caught.exception))


class NodeTest(HermeticTest):
    def toolchain(self, version: str, managed: bool):
        from unittest import mock

        from ml_setup.runner import CommandRunner
        from ml_setup.toolchain import Toolchain

        environment = Environment(OsLayout(Path("/tmp"), "darwin"))
        node = "/opt/homebrew/bin/node" if managed else "/tmp/nvm-sample/versions/node/v18/bin/node"
        environment.tools = {"node": node, "brew": "/opt/homebrew/bin/brew"}
        environment.refresh = lambda runner: None
        runner = CommandRunner()
        runner.commands = []
        runner.probe = lambda argv, timeout=30: (
            mock.Mock(returncode=0, stdout=version, stderr="") if argv[-1] == "--version"
            else mock.Mock(returncode=0, stdout="/opt/homebrew\n", stderr=""))
        runner.run = lambda argv, **kwargs: runner.commands.append(argv) or ""
        return Toolchain(environment, runner, AnswersPrompter({})), runner

    def test_current_node_is_left_alone(self):
        toolchain, runner = self.toolchain("v20.19.1\n", managed=False)
        self.assertIsNone(toolchain.ensure_node())
        self.assertEqual(runner.commands, [])

    def test_old_node_from_nvm_gets_a_warning_not_an_upgrade(self):
        toolchain, runner = self.toolchain("v18.20.0\n", managed=False)
        self.assertIn("nvm", toolchain.ensure_node())
        self.assertEqual(runner.commands, [])

    def test_old_node_from_homebrew_is_upgraded(self):
        toolchain, runner = self.toolchain("v18.20.0\n", managed=True)
        warning = toolchain.ensure_node()
        self.assertEqual(runner.commands, [["/opt/homebrew/bin/brew", "upgrade", "node"]])
        self.assertIn("PATH", warning)


class GithubMcpWrapperTest(HermeticTest):
    """mcp/github_mcp.py: the server starts with the gh token and without the tools that write code or merge."""

    WRITE_TOOLS = {"push_files", "create_or_update_file", "delete_file", "delete_repository", "merge_pull_request"}

    def start(self, environment: dict) -> dict:
        import importlib.util

        spec = importlib.util.spec_from_file_location("github_mcp", Path(__file__).resolve().parent.parent / "mcp" / "github_mcp.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        started = {}

        def execve(program, argv, env):
            started.update(argv=argv, env=env)
            raise SystemExit(0)

        with mock.patch.dict(os.environ, environment, clear=False), mock.patch.object(sys, "argv", ["github_mcp.py", "/bin/server"]), \
                mock.patch.object(module.shutil, "which", lambda name: "/usr/bin/gh"), \
                mock.patch.object(module.subprocess, "run", lambda *args, **kwargs: mock.Mock(stdout="token-1\n")), \
                mock.patch.object(module.os, "name", "posix"), mock.patch.object(module.os, "execve", execve):
            with self.assertRaises(SystemExit):
                module.main()
        return started

    def test_write_tools_are_excluded_and_the_token_is_passed(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GITHUB_EXCLUDE_TOOLS", None)
            started = self.start({})
        self.assertEqual(started["argv"], ["/bin/server", "stdio"])
        self.assertEqual(started["env"]["GITHUB_PERSONAL_ACCESS_TOKEN"], "token-1")
        self.assertEqual(set(started["env"]["GITHUB_EXCLUDE_TOOLS"].split(",")), self.WRITE_TOOLS)

    def test_the_persons_own_exclusions_are_kept(self):
        started = self.start({"GITHUB_EXCLUDE_TOOLS": "fork_repository,"})
        self.assertEqual(set(started["env"]["GITHUB_EXCLUDE_TOOLS"].split(",")), self.WRITE_TOOLS | {"fork_repository"})


if __name__ == "__main__":
    unittest.main()
