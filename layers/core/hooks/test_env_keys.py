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

    def test_it_stops_at_a_value_over_several_lines(self):
        result = self.run_on('PORT=80\nBANNER="first line\nU2FtcGxlIQ==\nlast line"\nTOKEN=x\n')
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout.splitlines()[:2], ["PORT", "BANNER"])
        self.assertNotIn("U2Ft", result.stdout)
        self.assertNotIn("TOKEN", result.stdout)
        self.assertEqual(self.run_on("QUOTED='one line'\nEMPTY=\"\"\n").stdout.split(), ["QUOTED", "EMPTY"])
        self.assertEqual(self.run_on('ESCAPED="ends with \\\\"\nnext=s3cret\n"\n').returncode, 3)

    def test_a_comment_after_a_quoted_value_does_not_make_it_a_long_one(self):
        result = self.run_on('PORT="8080" # local\nHOST=\'x\'# "it\'s"\nEMPTY="" #\nHASH="a # b"\nTOKEN=x\n')
        self.assertEqual((result.returncode, result.stdout.split()), (0, ["PORT", "HOST", "EMPTY", "HASH", "TOKEN"]))
        for opened in ('KEY="first # line', 'KEY="', 'KEY="a \\" # b', "KEY='a\\' # b", 'KEY="a" b', 'KEY="""', 'KEY="""# x',
                       "KEY='''"):
            with self.subTest(opened=opened):
                result = self.run_on(f'{opened}\nPART=s3cret\n"\nTOKEN=x\n')
                self.assertEqual((result.returncode, result.stdout.splitlines()[0]), (3, "KEY"))
                self.assertNotIn("PART", result.stdout)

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

    def test_add_leaves_a_file_with_a_value_over_several_lines_to_the_person(self):
        initial = "TEMPLATE='it\\'s a sample\nAPI_TOKEN=example\nend'\n"
        result, text = self.add(initial, "API_TOKEN")
        self.assertEqual((result.returncode, text), (3, initial))

    def test_add_refuses_a_name_that_is_not_a_key(self):
        result, text = self.add("PORT=80\n", "BAD NAME=x")
        self.assertEqual((result.returncode, text), (2, "PORT=80\n"))

    def test_a_bad_name_is_not_echoed(self):
        result, _text = self.add("PORT=80\n", "API_TOKEN=s3cret-value")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("s3cret-value", result.stdout + result.stderr)
        self.assertIn("[A-Za-z_]", result.stdout + result.stderr)

    def test_a_file_with_a_byte_order_mark_keeps_its_first_key(self):
        result = self.run_on("\ufeffAPI_TOKEN=x\nPORT=80\n")
        self.assertEqual(result.stdout.split(), ["API_TOKEN", "PORT"])
        result, text = self.add("\ufeffAPI_TOKEN=x\n", "API_TOKEN")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(text.count("API_TOKEN"), 1)

    def test_a_missing_file_says_so(self):
        result = self.run_on(None)
        self.assertEqual(result.returncode, 1)
        self.assertIn(".env", result.stdout + result.stderr)
