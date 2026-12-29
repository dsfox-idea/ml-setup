"""A network where some of the setup's addresses are closed: what the setup can do without is skipped and named, what
a person unticked is not asked for, and the downloads follow the mirrors the person's tools already know."""

from __future__ import annotations

import dataclasses
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

from test_installer import REPOSITORY, FakeRunner, InstallerBase  # noqa: E402

from ml_setup import cli  # noqa: E402
from ml_setup.detect import Environment  # noqa: E402
from ml_setup.installer import Installer  # noqa: E402
from ml_setup.layers import Layer, LayerStack  # noqa: E402
from ml_setup.ledger import Ledger, digest  # noqa: E402
from ml_setup.mcp import McpCatalog  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402
from ml_setup.prompter import AnswersPrompter  # noqa: E402
from ml_setup.readiness import ReadinessCheck  # noqa: E402
from ml_setup.report import EXIT_DONE, EXIT_PARTIAL, Report  # noqa: E402
from ml_setup.runner import CommandError, CommandRunner  # noqa: E402
from ml_setup.statem import PINNED_COMMIT  # noqa: E402
from ml_setup.steps import SetupStopped, Status  # noqa: E402
from ml_setup.toolchain import NodeFromOfficial, Toolchain, ToolchainError  # noqa: E402
from ml_setup.wizard import Wizard  # noqa: E402

SKILL = "code-review-skill"


class ClosedRunner(FakeRunner):
    """github.com is out of reach: every download through git fails. The rest of the machine works."""

    closed = True

    def run(self, argv, **kwargs) -> str:
        if self.closed and Path(argv[0]).name == "git" and {"clone", "fetch", "checkout"} & set(argv):
            self.commands.append(list(argv))
            raise CommandError("no route", " ".join(argv), "Could not resolve host: github.com")
        return super().run(argv, **kwargs)


class ClosedBase(InstallerBase):
    def setUp(self):
        super().setUp()
        self.runner = ClosedRunner(self.home)

    def chosen(self, mode: str = "native", **changes) -> Profile:
        return dataclasses.replace(self.profile(["claude", "codex"], workplace=False), mode=mode, codex_mode=mode, **changes)

    def run_setup(self, profile: Profile) -> Report:
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")], profile.language)
        self.installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        stopped = None
        try:
            results = self.installer.install(profile, stack)
        except SetupStopped as stop:
            stopped, results = stop, stop.results
        self.results = {step.key: result for step, result in results}
        self.stopped_at = stopped.step.key if stopped else None
        return Report(results, self.home / "setup.log", stopped, warnings=self.installer.warnings)


FOR_STATEM = (".claude/skills/use-statem/SKILL.md", ".codex/skills/use-statem/SKILL.md", ".claude/agents/statem-runbook-reviewer.md")


class OptionalStepTest(ClosedBase):
    @staticmethod
    def about_statem(found) -> list[str]:
        """The simulated new terminal also misses the simulated programs: only StateM is looked at."""
        return [problem.what for problem in found.problems if "statem" in problem.what]

    def test_native_and_fast_go_on_without_statem_and_the_skill_and_name_both(self):
        for mode in ("native", "fast"):
            with self.subTest(mode=mode):
                report = self.run_setup(self.chosen(mode))
                self.assertIsNone(self.stopped_at)
                self.assertEqual(report.exit_code, EXIT_PARTIAL)
                self.assertEqual(self.results["statem"].status, Status.SKIPPED_AFTER_FAILURE)
                self.assertIn("StateM нужен только режиму classic", report.text())
                self.assertRegex(report.text(), rf"Скилл {SKILL} не скачан.*github\.com")
        self.assertIn("ml-setup", self.read(".claude/CLAUDE.md"))

    def test_classic_for_either_agent_stops_at_statem(self):
        for modes in ({"mode": "classic"}, {"codex_mode": "classic"}):
            with self.subTest(modes=modes):
                self.run_setup(dataclasses.replace(self.chosen(skipped_steps=["statem"]), **modes))
                self.assertEqual(self.stopped_at, "statem", "an earlier choice to skip it does not hold in classic")

    def test_an_unticked_statem_is_neither_downloaded_nor_missed(self):
        profile = self.chosen(skipped_steps=["statem"])
        report = self.run_setup(profile)
        self.assertEqual((report.exit_code, self.results["statem"].status), (EXIT_DONE, Status.SKIPPED_BY_CHOICE))
        self.assertFalse(self.runner.ran("clone", "https://github.com/henryqin1997/statem"))
        self.assertNotIn("statem", self.read(".profile") if (self.home / ".profile").exists() else "")
        found = ReadinessCheck(self.installer, profile, LayerStack([Layer.load(REPOSITORY / "layers" / "core")])).run()
        self.assertEqual(self.about_statem(found), [], found.text())

    def test_a_statem_that_failed_is_left_and_a_new_terminal_is_not_asked_for_it(self):
        profile = self.chosen()
        self.run_setup(profile)
        found = ReadinessCheck(self.installer, profile, LayerStack([Layer.load(REPOSITORY / "layers" / "core")])).run()
        self.assertEqual(self.about_statem(found), ["statem не запускается"])

    def there(self) -> list[bool]:
        return [(self.home / name).is_file() for name in FOR_STATEM]

    def test_what_is_for_statem_only_comes_and_stays_with_it(self):
        self.run_setup(self.chosen())
        self.assertEqual(self.there(), [False] * 3, "its download failed")
        self.runner.closed = False
        self.run_setup(self.chosen(skipped_steps=["statem"]))
        self.assertEqual(self.there(), [False] * 3, "unticked")
        self.run_setup(self.chosen())
        self.assertEqual(self.there(), [True] * 3)
        self.run_setup(self.chosen(skipped_steps=["statem"]))
        self.assertEqual(self.there(), [True] * 3, "unticked later: StateM itself stays, and so do they")

    def test_an_install_from_before_loses_them_and_the_persons_edit_stays(self):
        self.runner.closed = False
        profile = self.chosen()
        self.run_setup(profile)
        (self.home / ".local/bin/statem").unlink()
        (self.home / FOR_STATEM[1]).write_text("mine", encoding="utf-8")
        self.runner.closed = True
        self.run_setup(profile)
        self.assertEqual(self.there(), [False, True, False])
        self.assertEqual(self.read(FOR_STATEM[1]), "mine")

    def test_the_plan_of_a_dry_run_names_them_by_the_step(self):
        for skipped, expected in ((["statem"], False), ([], True)):
            with self.subTest(skipped=skipped):
                self.runner.closed, self.runner.dry_run = False, True
                self.run_setup(self.chosen(skipped_steps=skipped))
                self.assertEqual("use-statem" in "\n".join(self.results["files"].changes), expected)

    def test_the_next_run_brings_what_the_closed_network_kept_back(self):
        profile = self.chosen()
        self.run_setup(profile)
        self.runner.closed = False
        report = self.run_setup(profile)
        self.assertEqual((report.exit_code, self.results["statem"].status), (EXIT_DONE, Status.DONE))
        self.assertNotIn(SKILL, report.text())

    def test_an_installed_skill_stays_when_its_repository_is_out_of_reach(self):
        path = self.home / ".codex" / "skills" / SKILL / "SKILL.md"
        gone = self.home / ".codex" / "skills" / "dropped-from-the-setup" / "SKILL.md"
        for file in (path, gone):
            file.parent.mkdir(parents=True)
            file.write_bytes(b"installed")
            self.ledger.files[str(file)] = digest(b"installed")
        self.run_setup(self.chosen())
        self.assertEqual(path.read_bytes(), b"installed")
        self.assertIn(str(path), self.ledger.files, "still the setup's")
        self.assertFalse(gone.exists())

    def test_a_github_server_that_cannot_be_downloaded_leaves_the_rest_in_place(self):
        self.runner.closed = False
        with mock.patch("ml_setup.toolchain.shutil.which", lambda name, path=None: None):
            report = self.run_setup(self.chosen(github_mcp=True))
        self.assertIsNone(self.stopped_at)
        self.assertEqual((report.exit_code, self.results["github_mcp"].status), (EXIT_PARTIAL, Status.SKIPPED_AFTER_FAILURE))


class ServersTest(ClosedBase):
    def registered(self) -> tuple[set[str], set[str]]:
        return set(json.loads(self.read(".claude.json")).get("mcpServers", {})), set(self.runner.codex_servers)

    def test_an_unticked_server_is_not_connected_taken_away_later_and_not_missed(self):
        self.runner.closed = False
        self.run_setup(self.chosen())
        both = {"context7", "playwright"}
        self.assertEqual(self.registered(), (both, both))
        profile = self.chosen(skipped_mcp=["context7"])
        self.run_setup(profile)
        self.assertEqual(self.registered(), ({"playwright"}, {"playwright"}))
        found = ReadinessCheck(self.installer, profile, LayerStack([Layer.load(REPOSITORY / "layers" / "core")])).run()
        self.assertEqual(found.problems, [], found.text())
        self.run_setup(self.chosen(skipped_mcp=["context7", "playwright"]))
        self.assertEqual(self.registered(), (set(), set()))

    def test_a_server_of_the_persons_own_stays_when_it_is_unticked(self):
        self.runner.closed = False
        url = "https://mcp.context7.com/mcp"
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": {"context7": {"type": "http", "url": url}}}), encoding="utf-8")
        self.run_setup(self.chosen())
        self.run_setup(self.chosen(skipped_mcp=["context7"]))
        self.assertEqual(self.registered(), ({"context7", "playwright"}, {"playwright"}))

    def wizard(self, answers: dict, previous: Profile | None = None) -> Profile:
        base = {"name": "Ann", "personal_email": "a@example.org", "agents": ["claude"], "language": "ru", "github": "skip"}
        environment = self.environment()
        wizard = Wizard(environment, AnswersPrompter({**base, **answers}), previous)
        return wizard.build(wizard.sections(), [])

    def test_the_question_is_kept_in_the_profile_and_everything_is_on_by_default(self):
        self.assertEqual((self.wizard({}).skipped_mcp, self.wizard({}).skipped_steps), ([], []))
        chosen = self.wizard({"mcp_servers": ["playwright"]})
        self.assertEqual(chosen.skipped_mcp, ["context7"])
        self.assertEqual(self.wizard({"change": []}, chosen).skipped_mcp, ["context7"], "a run that changes nothing keeps it")
        chosen.save(self.home)
        self.assertEqual(Profile.load(self.home).skipped_mcp, ["context7"])
        path = self.home / Profile.FILE
        old = {key: value for key, value in json.loads(path.read_text(encoding="utf-8")).items() if key != "skipped_mcp"}
        path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(Profile.load(self.home).skipped_mcp, [])

    def test_statem_is_offered_only_where_nothing_needs_it(self):
        for modes, skipped in (({}, ["statem"]), ({"mode": "classic", "codex_mode": "classic"}, [])):
            with self.subTest(modes=modes):
                profile = self.wizard({"optional_steps": ["plugins", "logins", "gh"], **modes})
                self.assertEqual(profile.skipped_steps, skipped)

    def test_every_offered_server_has_its_own_line_in_the_question(self):
        from ml_setup.wizard import MCP_LABELS

        self.assertEqual(sorted(McpCatalog().offered()), sorted(MCP_LABELS))


class SwitchToClassicTest(ClosedBase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(cli.OsLayout, "current", return_value=self.layout))
        self.enterContext(mock.patch.object(cli.Environment, "detect", return_value=self.environment()))
        self.enterContext(mock.patch.object(cli, "CommandRunner", return_value=self.runner))
        self.addCleanup(cli.close_logging)
        profile = self.chosen(skipped_steps=["statem"])
        self.run_setup(profile)
        profile.save(self.layout.config_dir)
        self.ledger.save(self.layout.config_dir)

    def files(self) -> dict[str, bytes]:
        kept = {self.layout.config_dir / "setup.log", self.layout.config_dir / Ledger.FILE}
        return {str(path): path.read_bytes() for path in self.home.rglob("*") if path.is_file() and path not in kept}

    def mode(self, *arguments: str) -> tuple[int, str]:
        said = io.StringIO()
        with mock.patch.object(cli.ConsolePrompter, "show"), mock.patch("sys.stderr", said):
            return cli.main(["mode", *arguments]), said.getvalue()

    def test_without_statem_the_mode_and_the_files_stay_and_the_reason_is_named(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent):
                before = self.files()
                code, said = self.mode("classic", "--agent", agent)
                self.assertNotEqual(code, 0)
                self.assertRegex(said, r"режим не переключен.*StateM.*github\.com")
                self.assertEqual(self.files(), before)
                self.assertEqual(Ledger.load(self.layout.config_dir).pending_modes, {})

    def test_the_switch_installs_statem_first(self):
        self.runner.closed = False
        self.assertEqual(self.mode("classic")[0], 0)
        self.assertTrue((self.home / ".local/bin/statem").is_file())
        self.assertEqual(Profile.load(self.layout.config_dir).mode, "classic")
        for name in FOR_STATEM:
            self.assertIn(b"statem", (self.home / name).read_bytes(), name)
            self.assertIn(str(self.home / name), Ledger.load(self.layout.config_dir).files)
        before = self.files()
        self.assertEqual((self.mode("classic")[0], self.files()), (0, before))
        self.assertEqual(self.mode("native")[0], 0)
        self.assertTrue(all((self.home / name).is_file() for name in FOR_STATEM), "StateM stays too")

    def test_the_switch_adds_the_part_of_a_shared_file_and_leaves_an_edited_one(self):
        layer = self.home / "team"
        layer.mkdir()
        for name in ("own.md", "for-statem.md"):
            (layer / name).write_text(f"{name}\n", encoding="utf-8")
        (layer / "layer.json").write_text(json.dumps({"name": "team", "files": [
            {"from": name, "to": f"claude:{target}.md", **extra} for target in ("shared", "edited")
            for name, extra in (("own.md", {}), ("for-statem.md", {"requires_statem": True}))]}), encoding="utf-8")
        profile = self.chosen(skipped_steps=["statem"], layers=[str(layer)])
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core"), Layer.load(layer)], profile.language)
        installer = Installer(self.environment(), self.runner, AnswersPrompter({}), self.ledger)
        installer.install(profile, stack)
        profile.save(self.layout.config_dir)
        self.ledger.save(self.layout.config_dir)
        self.assertEqual(self.read(".claude/shared.md"), "own.md\n")
        (self.home / ".claude/edited.md").write_text("mine", encoding="utf-8")
        kept = self.home / FOR_STATEM[0]  # the person's, or edited and kept in an earlier run: on no record
        kept.parent.mkdir(parents=True)
        kept.write_text("mine", encoding="utf-8")
        self.runner.closed = False
        self.assertEqual(self.mode("classic")[0], 0)
        self.assertEqual(self.read(".claude/shared.md"), "own.md\n\nfor-statem.md\n")
        self.assertEqual((self.read(".claude/edited.md"), self.read(FOR_STATEM[0])), ("mine", "mine"))

    def test_a_statem_that_does_not_start_is_no_statem(self):
        wrapper = self.home / ".local/bin/statem"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text("#!/bin/sh\nexec /gone/python\n", encoding="utf-8")
        probe = self.runner.probe
        with mock.patch.object(self.runner, "probe", lambda argv, **options: None if argv[0] == str(wrapper) else probe(argv, **options)):
            code, said = self.mode("classic")
        self.assertNotEqual(code, 0)
        self.assertIn("режим не переключен", said)
        self.assertEqual(Profile.load(self.layout.config_dir).mode, "native")

    def test_a_statem_of_an_earlier_version_is_brought_to_this_one_or_refused(self):
        self.runner.closed = False
        self.assertEqual(self.mode("classic")[0], 0)
        self.assertEqual(self.mode("native")[0], 0)
        self.runner.commands.clear()
        probe = self.runner.probe
        old = mock.Mock(returncode=0, stdout="0" * 40 + "\n", stderr="")
        with mock.patch.object(self.runner, "probe", lambda argv, **options: old if "rev-parse" in argv else probe(argv, **options)):
            self.runner.closed = True
            self.assertIn("режим не переключен", self.mode("classic")[1])
            self.runner.closed = False
            self.assertEqual(self.mode("classic")[0], 0)
        self.assertTrue(self.runner.ran("checkout", PINNED_COMMIT))

    @unittest.skipIf(os.name == "nt", "a shell profile is a matter of macOS and Linux")
    def test_a_switch_that_was_killed_after_statem_is_finished_by_the_next_one(self):
        self.runner.closed = False
        with mock.patch.dict(os.environ, {"SHELL": "/bin/sh"}):
            with mock.patch("ml_setup.installer.ShellPath.apply", side_effect=KeyboardInterrupt):
                self.mode("classic")
            self.assertTrue((self.home / ".local/bin/statem").is_file())
            self.assertEqual(Profile.load(self.layout.config_dir).mode, "native")
            self.assertEqual(self.mode("classic")[0], 0)
        self.assertIn(".local/bin", self.read(".profile"))

    @unittest.skipIf(os.name == "nt", "a shell profile is a matter of macOS and Linux")
    def test_a_new_terminal_finds_the_statem_the_switch_installed(self):
        self.runner.closed = False
        with mock.patch.dict(os.environ, {"SHELL": "/bin/sh"}):
            self.assertFalse((self.home / ".profile").exists(), "nothing of the setup's was in its own folder so far")
            self.assertEqual(self.mode("classic")[0], 0)
        self.assertIn(".local/bin", self.read(".profile"))

    def test_a_switch_between_the_other_modes_needs_no_network(self):
        self.assertEqual(self.mode("fast")[0], 0)


class NpmRunner(CommandRunner):
    """Every official installer is closed; `npm pack` puts a package into the folder it runs in."""

    def __init__(self, content: dict[str, bytes] | None):
        super().__init__()
        self.content, self.commands, self.folders = content, [], []

    def run(self, argv, *, cwd=None, **_options) -> str:
        self.commands.append(list(argv))
        if Path(argv[0]).stem != "npm":
            raise CommandError("curl: (22) 403", " ".join(argv), "error 403")
        self.folders.append(cwd)
        if self.content is None:
            raise CommandError("npm failed", " ".join(argv), "EINTEGRITY sha512-AAAA")
        with tarfile.open(cwd / "anthropic-ai-claude-code-1.0.0.tgz", "w:gz") as archive:
            for name, data in self.content.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        return ""


class ClaudeFromNpmTest(HermeticTest):
    """downloads.claude.ai answers 403 in some networks: the binary then comes from its npm platform package."""

    npm: str | None = "/usr/bin/npm"

    def install(self, content: dict[str, bytes] | None) -> NpmRunner:
        environment = Environment(OsLayout(self.test_home, "linux"), tools={"curl": "/usr/bin/curl", "bash": "/bin/bash"})
        runner = NpmRunner(content)
        self.binary = self.test_home / ".local" / "bin" / "claude"
        self.packages = mock.Mock()
        toolchain = Toolchain(environment, runner, AnswersPrompter({}))
        toolchain.packages = self.packages
        with mock.patch("ml_setup.toolchain.shutil.which", lambda name, path=None: self.npm if name == "npm" else None):
            toolchain._install("claude")
        return runner

    def test_npm_downloads_the_package_so_the_persons_registry_and_proxy_are_used(self):
        runner = self.install({"package/package.json": b"{}", "package/claude": b"claude binary"})
        self.assertEqual(self.binary.read_bytes(), b"claude binary")
        self.assertTrue(os.access(self.binary, os.X_OK))
        self.assertIn("claude.ai/install.sh", " ".join(runner.commands[0]), "the official installer is tried first")
        command = runner.commands[-1]
        self.assertEqual(command[1], "pack")
        self.assertRegex(command[-1], r"^@anthropic-ai/claude-code-linux-[\w-]+@stable$")
        self.assertNotIn("registry", " ".join(command), "npm takes it from .npmrc")

    def test_an_npmrc_above_the_download_folder_does_not_name_the_registry(self):
        runner = self.install({"package/claude": b"claude binary"})
        folder = runner.folders[0]
        self.assertTrue(folder.is_relative_to(self.test_home), "npm looks for a project in the folders above: all are the person's")
        self.assertFalse(folder.exists())
        self.assertNotIn("--prefix", runner.commands[-1], "it would hide npm's machine-wide settings")

    def test_a_node_packaged_without_npm_gets_it(self):
        self.install({"package/claude": b"claude binary"})
        self.packages.install.assert_not_called()
        self.npm = None
        self.install({"package/claude": b"claude binary"})
        self.packages.install.assert_called_once_with("node")

    def test_when_npm_fails_or_gives_another_package_the_error_names_both_ways(self):
        for content, said in ((None, "EINTEGRITY"), ({"package/package.json": b"{}"}, "package/claude"), ({}, "package/claude")):
            with self.subTest(content=content), self.assertRaises(ToolchainError) as caught:
                self.install(content)
            self.assertIn("403", str(caught.exception))
            self.assertIn(said, str(caught.exception))
            self.assertFalse(self.binary.exists())


class NodeMirrorTest(HermeticTest):
    def test_node_comes_from_the_mirror_nvm_knows(self):
        for mirror, address in ((None, "https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt"),
                                ("https://mirror.example/node/", "https://mirror.example/node/latest-v22.x/SHASUMS256.txt")):
            asked = []

            def opener(url, timeout, asked=asked):
                asked.append(url)
                raise OSError("closed")

            with self.subTest(mirror=mirror), mock.patch.dict(os.environ, {"NVM_NODEJS_ORG_MIRROR": mirror} if mirror else {}):
                if mirror is None:
                    os.environ.pop("NVM_NODEJS_ORG_MIRROR", None)
                with self.assertRaises(OSError):
                    NodeFromOfficial(OsLayout(self.test_home, "linux"), opener).install(None)
            self.assertEqual(asked, [address])

    def test_a_password_in_the_mirror_address_is_refused_and_not_shown(self):
        environment = Environment(OsLayout(self.test_home, "linux"), tools={})
        with mock.patch.dict(os.environ, {"NVM_NODEJS_ORG_MIRROR": "https://ann:secret@mirror.example/node"}):
            for dry_run in (True, False):
                toolchain = Toolchain(environment, CommandRunner(dry_run=dry_run), AnswersPrompter({}))
                toolchain.packages = mock.Mock(manager="", allowed=False)
                with self.subTest(dry_run=dry_run), self.assertRaises(ToolchainError) as caught:
                    toolchain._linux_node(upgrade=False)
                self.assertIn("NVM_NODEJS_ORG_MIRROR", str(caught.exception))
                self.assertNotIn("secret", str(caught.exception) + str(toolchain.runner.planned))


@unittest.skipIf(sys.platform == "win32", "PowerShell does not take the proxy of the environment: it would download uv")
class NoUvTest(HermeticTest):
    def test_the_launcher_says_what_is_missing_and_how_to_get_it(self):
        programs = self.test_home / "programs"
        programs.mkdir()
        for name in ("sh", "curl", "dirname", "uname", "cat", "env"):
            (programs / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))
        copy = self.test_home / "copy"
        (copy / "ml_setup").mkdir(parents=True)
        shutil.copy(REPOSITORY / "setup.sh", copy)
        closed = {"https_proxy": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}
        result = subprocess.run(["sh", str(copy / "setup.sh"), "--help"], env={**os.environ, **closed, "PATH": str(programs)},
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Could not install uv from https://astral.sh", result.stderr)
        self.assertIn("pipx install uv", result.stderr)
        self.assertNotIn("not found", result.stderr)


if __name__ == "__main__":
    unittest.main()
