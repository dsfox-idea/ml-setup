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
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "topic")
        self.git("commit", "-q", "--allow-empty", "-m", "change")
        self.report = self.test_home / "report.md"
        self.commands: list[list[str]] = []
        self.addCleanup(os.chdir, os.getcwd())  # the command leaves the reviewed repository
        allow_other_vendor()

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *arguments], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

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
        self.assertEqual(command[1:5], ["exec", "review", "--base", self.base])
        self.assertIn("sandbox_mode=read-only", command)

    def test_the_reviewed_code_gives_codex_no_settings(self):
        """Seen live: `codex exec review` in a trusted repository starts the MCP servers of its .codex/config.toml."""
        self.review("--repo", str(self.repo / "pkg"))
        given = [self.commands[0][index + 1] for index, word in enumerate(self.commands[0]) if word == "-c"]
        projects = next(tomllib.loads(setting)["projects"] for setting in given if setting.startswith("projects="))
        self.assertLessEqual({str(self.repo), str(self.repo / "pkg")}, set(projects))
        self.assertEqual({entry["trust_level"] for entry in projects.values()}, {"untrusted"})
        self.assertIn('approval_policy="never"', given, "without trust Codex would ask before it reads the diff")
        self.assertTrue(any("CLAUDE.md, AGENTS.md" in setting for setting in given), "and it reads no AGENTS.md there by itself")

    @unittest.skipUnless(sys.platform == "darwin", "a path in another letter case")
    def test_another_spelling_of_the_folder_is_not_trusted_either(self):
        """Seen live with `codex mcp list`: Codex compares the path as the disk has it, and the saved trust stayed in force."""
        other = self.repo.with_name("A REPO")
        if not other.is_dir():
            self.skipTest("a disk that tells the letter case")
        self.review("--repo", str(other))
        said = next(word for word in self.commands[0] if word.startswith("projects="))
        self.assertIn(str(self.repo), tomllib.loads(said)["projects"])

    def test_a_review_that_stopped_short_counts_as_none_and_shows_its_findings(self):
        for priority in ("P1", "P2"):
            with self.subTest(priority):
                code, said, reason = self.review(text=f"- [{priority}] It loses data — a.py:1")
                self.assertEqual(code, 2)
                self.assertIn("It loses data", said)
                self.assertIn("не весь", reason)

    def test_a_report_with_nowhere_to_go_is_told_before_the_review(self):
        code, _, reason = self.review("-o", str(self.test_home / "gone" / "r.md"))
        self.assertEqual((code, self.commands), (2, []))
        self.assertIn("gone", reason)

    def test_the_change_is_compared_with_the_branch_of_origin(self):
        """A local main that was not pulled lacks what is merged: the review would cover it again."""
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        merged = self.git("rev-parse", "HEAD")
        self.git("commit", "-q", "--allow-empty", "-m", "own")
        self.review()
        self.git("branch", "-D", "main")
        self.review()
        self.assertEqual([command[command.index("--base") + 1] for command in self.commands], [merged, merged])

    def test_a_tag_named_like_the_base_does_not_hide_the_commits(self):
        self.git("tag", "main")
        self.assertEqual(self.review()[0], 0)
        self.assertIn(self.base, self.commands[0])

    def test_commits_of_the_base_made_later_are_not_the_change(self):
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "later")
        self.git("checkout", "-q", "topic")
        self.review()
        self.assertIn(self.base, self.commands[0])

    def test_nothing_to_review_is_no_clean_review(self):
        code, _, reason = self.review("--base", "topic")
        self.assertEqual((code, self.commands), (2, []))
        self.assertIn("нет коммитов", reason)

    def test_no_review_says_why_and_writes_no_report(self):
        cases = {"не выполнен вход": dict(available=False), "30 мин": dict(fails=subprocess.TimeoutExpired("codex", 1800)),
                 "exit 0": dict(text="", stderr="no answer"),
                 "Лимит Codex": dict(code=1, stderr="You've hit your usage limit."), "boom": dict(code=1, stderr="boom")}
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
