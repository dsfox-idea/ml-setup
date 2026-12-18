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

    def test_a_missing_file_says_so(self):
        result = self.run_on(None)
        self.assertEqual(result.returncode, 1)
        self.assertIn(".env", result.stdout + result.stderr)
