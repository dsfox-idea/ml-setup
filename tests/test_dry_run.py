"""A dry run takes the path of a real run: it changes nothing and shows what the real run then does.

A dry run that branched off the real one crashed where the real run did not (a90ebc2), showed GitHub MCP as
skipped when the real run set it up (907fed9), told that the person's file had been saved to .bak (42c853e) and,
for uninstall, saved the ledger and deleted the profile. Both runs here start from the same machine; the dry one
must leave every byte as it was and list the same steps with the same outcome and the same kinds of change.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))

from test_installer import FakeRunner, InstallerBase  # noqa: E402
from test_resilience import ResilienceBase  # noqa: E402

from ml_setup import cli  # noqa: E402
from ml_setup.layers import Layer, LayerStack  # noqa: E402
from ml_setup.ledger import Ledger  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402

REPOSITORY = Path(__file__).resolve().parent.parent


def described(change) -> str:
    kind = getattr(change, "kind", None)
    return f"{kind.name if kind else ''} {change}"


class DryRunTest(ResilienceBase):
    ANSWERS = {"agents": ["claude", "codex"], "name": "Ann", "personal_email": "a@example.org", "github": "skip"}

    def snapshot(self) -> dict[str, bytes]:
        return {path.relative_to(self.home).as_posix(): path.read_bytes() for path in sorted(self.home.rglob("*"))
                if path.is_file() and path.name != "answers.json"}

    def run_cli(self, command: str, dry_run: bool, without: tuple[str, ...] = (), answers_extra: dict | None = None
                ) -> tuple[int, list[tuple[str, str, list[str]]], str]:
        """One command as a person runs it; the outcome of each step and the kinds of change it shows."""
        answers = self.home / "answers.json"
        answers.write_text(json.dumps({**self.ANSWERS, **(answers_extra or {})}), encoding="utf-8")
        environment = InstallerBase.environment(self)
        for tool in without:
            environment.tools.pop(tool, None)
        if "gh" in without:
            environment.gh_logged_in = False
        fake = FakeRunner(self.home)
        if dry_run:
            fake.dry_run = True
            real_run = fake.run
            fake.run = lambda argv, **kwargs: fake.planned.append(" ".join(map(str, argv))) or ""
            del real_run
        steps: list[tuple[str, str, list[str]]] = []
        shown: list[str] = []
        real_report = cli.Report

        def report(results, *args, **kwargs):
            steps[:] = [(step.key, result.status.value, sorted(map(described, result.changes))) for step, result in results]
            return real_report(results, *args, **kwargs)

        removed: list[tuple[str, str, list[str]]] = []
        real_report_changes = cli.SetupCommand.report

        def uninstall_report(command_self, title, changes, warnings):
            removed[:] = [("uninstall", "", sorted(map(described, changes)))]
            return real_report_changes(command_self, title, changes, warnings)

        argv = [command, "--answers", str(answers), "--yes"] + (["--dry-run"] if dry_run else [])
        with mock.patch.object(cli.OsLayout, "current", return_value=OsLayout(self.home, "linux")), \
                mock.patch.object(cli.Environment, "detect", return_value=environment), \
                mock.patch.object(cli, "CommandRunner", lambda dry_run=False: fake), \
                mock.patch.object(cli.SetupCommand, "_terminal", lambda command_self: False, create=True), \
                mock.patch.object(cli, "Report", report), \
                mock.patch.object(cli.SetupCommand, "report", uninstall_report), \
                mock.patch("builtins.print", lambda *args, **kwargs: shown.append(" ".join(map(str, args)))):
            code = cli.main(argv)
        return code, steps or removed, "\n".join(shown)

    def test_a_dry_install_changes_nothing_and_shows_what_the_install_does(self):
        self.fresh()
        before = self.snapshot()
        code, planned, text = self.run_cli("install", dry_run=True)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.snapshot(), before, "a dry install changed files")
        self.assertNotIn("Твой прежний", text, "a dry run tells of a .bak it did not make")
        self.assertIn("добавит", text, "a dry run tells what it will do, in the future tense")
        self.assertNotIn("создан:", text)
        code, done, text = self.run_cli("install", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertEqual(planned, done)

    def test_a_dry_install_without_the_github_cli_plans_github_mcp_too(self):
        self.fresh()
        options = {"without": ("gh",), "answers_extra": {"github": "login"}}
        code, planned, text = self.run_cli("install", dry_run=True, **options)
        real_code, done, text = self.run_cli("install", dry_run=False, **options)
        self.assertEqual((code, planned), (real_code, done))

    def test_a_dry_uninstall_changes_nothing_and_shows_what_the_uninstall_does(self):
        self.fresh()
        self.run_cli("install", dry_run=False)
        before = self.snapshot()
        code, planned, text = self.run_cli("uninstall", dry_run=True)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.snapshot(), before, "a dry uninstall changed files")
        code, done, text = self.run_cli("uninstall", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertEqual(planned, done)


if __name__ == "__main__":
    unittest.main()
