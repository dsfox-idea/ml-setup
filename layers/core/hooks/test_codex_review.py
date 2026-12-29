"""codex_review: Codex's review of a repository whose code it does not obey, and what it says when there was no review."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest, allow_other_vendor  # noqa: E402

import codex_review  # noqa: E402

CLEAN = "The change is sound. REVIEW COMPLETE."


class CodexReviewTest(HermeticTest):
    real_programs = ("git",)

    def setUp(self):
        self.repo = (self.test_home / "a repo").resolve()
        (self.repo / "pkg").mkdir(parents=True)
        for arguments in (("init", "-q", "-b", "main"), ("commit", "-q", "--allow-empty", "-m", "base")):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *arguments], cwd=self.repo, check=True)
        self.report = self.test_home / "report.md"
        self.commands: list[list[str]] = []
        allow_other_vendor()

    def review(self, *arguments: str, text: str = CLEAN, code: int = 0, stderr: str = "", available: bool = True,
               fails: Exception | None = None) -> tuple[int, str, str]:
        def run_tree(command, _text, _timeout, _environment, _cwd):
            self.commands.append(command)
            if fails:
                raise fails
            Path(command[command.index("-o") + 1]).write_text(text, encoding="utf-8")
            return subprocess.CompletedProcess(command, code, "", stderr)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(codex_review, "run_tree", run_tree), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(codex_review.CodexReviewer, "available", staticmethod(lambda: available)):
            result = codex_review.main(["--base", "main", "-o", str(self.report), "--repo", str(self.repo), *arguments])
        return result, out.getvalue(), err.getvalue()

    def test_the_report_is_printed_and_written(self):
        code, said, _ = self.review()
        self.assertEqual((code, said.strip(), self.report.read_text(encoding="utf-8").strip()), (0, CLEAN, CLEAN))
        command = self.commands[0]
        self.assertEqual(command[1:5], ["exec", "review", "--base", "main"])
        self.assertIn("sandbox_mode=read-only", command)

    def test_the_reviewed_code_gives_codex_no_settings(self):
        """Seen live: `codex exec review` in a trusted repository starts the MCP servers of its .codex/config.toml."""
        self.review("--repo", str(self.repo / "pkg"))
        given = [self.commands[0][index + 1] for index, word in enumerate(self.commands[0]) if word == "-c"]
        projects = next(tomllib.loads(setting)["projects"] for setting in given if setting.startswith("projects="))
        self.assertLessEqual({str(self.repo), str(self.repo / "pkg")}, set(projects))
        self.assertEqual({entry["trust_level"] for entry in projects.values()}, {"untrusted"})
        self.assertIn('approval_policy="never"', given, "without trust Codex would ask before it reads the diff")

    def test_no_review_says_why_and_writes_no_report(self):
        cases = {"не выполнен вход": dict(available=False), "30 мин": dict(fails=subprocess.TimeoutExpired("codex", 1800)),
                 "Лимит Codex": dict(code=1, stderr="You've hit your usage limit."), "boom": dict(code=1, stderr="boom"),
                 "did not read": dict(text="I did not read the diff.")}
        for expected, case in cases.items():
            with self.subTest(expected):
                code, said, reason = self.review(**case)
                self.assertEqual((code, said), (2, ""))
                self.assertIn(expected, reason)
                self.assertFalse(self.report.exists())

    def test_a_base_that_is_not_here_starts_no_review(self):
        for base in ("gone", "--upload-pack=x"):
            with self.subTest(base):
                code, _, reason = self.review(f"--base={base}")
                self.assertEqual((code, self.commands), (2, []))
                self.assertIn(base, reason)

    def test_after_a_no_the_code_goes_to_no_other_vendor(self):
        with mock.patch.object(codex_review, "other_vendor_review", return_value=False), mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            code, _, reason = self.review()
        self.assertEqual((code, self.commands), (2, []))
        self.assertIn("не разрешено", reason)


if __name__ == "__main__":
    unittest.main()
