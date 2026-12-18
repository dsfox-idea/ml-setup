"""env_keys.py prints the names of the keys in a .env file and never a value."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from test_support import HermeticTest

SCRIPT = Path(__file__).resolve().parent / "env_keys.py"


class EnvKeysTest(HermeticTest):
    def run_on(self, text: str | None) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            if text is not None:
                path.write_text(text, encoding="utf-8")
            return subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True, timeout=30)

    def test_it_prints_the_names_and_no_value(self):
        values = ("s3cret-value", "with=equals", "quoted value")
        result = self.run_on(f"# a comment\n\nAPI_TOKEN={values[0]}\nexport DB_URL={values[1]}\n  SPACED = \"{values[2]}\"\nEMPTY=\n")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.split(), ["API_TOKEN", "DB_URL", "SPACED", "EMPTY"])
        for value in values:
            self.assertNotIn(value, result.stdout + result.stderr)

    def test_a_line_without_a_key_is_skipped_whole(self):
        result = self.run_on("not a key line with s3cret\n=s3cret\nOK=1\n")
        self.assertEqual(result.stdout.split(), ["OK"])
        self.assertNotIn("s3cret", result.stdout + result.stderr)

    def test_lines_inside_a_quoted_value_are_not_names(self):
        result = self.run_on('BANNER="first line\nU2FtcGxlIQ==\nlast line"\nKEY=\'one\ntwo=2\'\nPORT=80\n')
        self.assertEqual(result.stdout.split(), ["BANNER", "KEY", "PORT"])
        self.assertNotIn("U2Ft", result.stdout)

    def add(self, initial: str | None, *arguments: str) -> tuple[subprocess.CompletedProcess, str]:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            if initial is not None:
                path.write_text(initial, encoding="utf-8")
            result = subprocess.run([sys.executable, str(SCRIPT), "--add", *arguments, str(path)], capture_output=True,
                                    text=True, timeout=30)
            return result, path.read_text(encoding="utf-8") if path.exists() else ""

    def test_add_puts_the_key_on_its_own_line_once(self):
        result, text = self.add("PORT=80", "API_TOKEN")
        self.assertEqual((result.returncode, text), (0, "PORT=80\nAPI_TOKEN=\n"))
        result, text = self.add("API_TOKEN=s3cret\n", "API_TOKEN")
        self.assertEqual((result.returncode, text), (0, "API_TOKEN=s3cret\n"))
        self.assertNotIn("s3cret", result.stdout + result.stderr)
        result, text = self.add(None, "NEW_KEY")
        self.assertEqual((result.returncode, text), (0, "NEW_KEY=\n"))

    def test_add_refuses_a_name_that_is_not_a_key(self):
        result, text = self.add("PORT=80\n", "BAD NAME=x")
        self.assertEqual((result.returncode, text), (2, "PORT=80\n"))

    def test_a_missing_file_says_so(self):
        result = self.run_on(None)
        self.assertEqual(result.returncode, 1)
        self.assertIn(".env", result.stdout + result.stderr)
