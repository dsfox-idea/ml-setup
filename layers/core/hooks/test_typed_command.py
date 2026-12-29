"""typed_command: a turn does not end by asking the person to type a command."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_support import HermeticTest  # noqa: E402

import typed_command  # noqa: E402


class TypedCommandTest(HermeticTest):
    def answer(self, stdin: str) -> str:
        output = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()):
            typed_command.main()
        return output.getvalue()

    def asked(self, message: str, **more) -> bool:
        output = self.answer(json.dumps({"hook_event_name": "Stop", "last_assistant_message": message, **more}))
        return bool(output) and json.loads(output)["decision"] == "block"

    def test_a_request_to_type_a_command_goes_back(self):
        for message in ("**От вас нужна команда** `! git push -u origin main`. Без нее PR не открыть.",
                        "Вставьте ее прямо сюда:\n```\n! git push -u origin main\n```", "Run `!gcloud auth login` first.",
                        "Type `! ./deploy.sh`" + " now", "Please run:\n\n! gh auth login",
                        "Please run:\n! Get-Location", "`! .\\deploy.ps1`", "`! C:\\tools\\deploy.exe --all`", "`! Remove-Item x`"):
            with self.subTest(message=message):
                self.assertTrue(self.asked(message))

    def test_it_goes_back_once(self):
        self.assertFalse(self.asked("`! git push -u origin main`", stop_hook_active=True))

    def test_other_messages_end_the_turn(self):
        for message in ("Done! git push went through.", "`!important` wins", "`! <command>` runs a command", "![shot](a.png)", "`!user && redirect()` guards it", "`!isReady || x`",
                        "`! grep -q x f` fails", "```\n*.log\n!docs/keep me\n```", "Run `a`! then run `b`", "! Note that main moved",
                        "`git push -u origin main` is refused", "```sh\nif ! grep -q x file; then\n  exit 1\nfi\n```", "", "Готово!"):
            with self.subTest(message=message):
                self.assertFalse(self.asked(message))

    def test_an_input_it_cannot_read_ends_the_turn(self):
        for stdin in ("", "{", "[]", '{"last_assistant_message": null}'):
            with self.subTest(stdin=stdin):
                self.assertEqual(self.answer(stdin), "")


if __name__ == "__main__":
    unittest.main()
