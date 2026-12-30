"""The hooks speak the language the setup was installed in: `language` in hooks.json, Russian without it.

The hooks keep their Russian texts in the code and the English ones in hook_text_en.py; a text missing there would
answer an English-speaking person in Russian, a field renamed on one side would crash the hook. Marks the hooks
search in their own earlier messages (TRANSIENT) must be found in either language.
"""

from __future__ import annotations

import ast
import json
import os
import re
import string
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hook_config  # noqa: E402
import hook_text  # noqa: E402
import review_common  # noqa: E402
import shell_quoting  # noqa: E402
from hook_text import HookLanguage, both, tr  # noqa: E402
from hook_text_en import ENGLISH  # noqa: E402
from test_support import HermeticTest  # noqa: E402

HOOKS = Path(__file__).resolve().parent
CYRILLIC = re.compile("[Ѐ-ӿ]")


def russian_texts() -> list[tuple[str, int, str, bool]]:
    """(file, line, text, is an f-string) for every Russian string of the installed hooks except docstrings."""
    found = []
    for path in sorted(HOOKS.glob("*.py")):
        if path.name.startswith("test_") or path.name == "hook_text_en.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skipped = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and node.body \
                    and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                skipped.add(id(node.body[0].value))
            if isinstance(node, ast.JoinedStr):
                skipped.update(id(part) for part in ast.walk(node) if part is not node)
        for node in ast.walk(tree):
            if id(node) in skipped:
                continue
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and CYRILLIC.search(node.value):
                found.append((path.name, node.lineno, node.value, False))
            elif isinstance(node, ast.JoinedStr) and CYRILLIC.search(ast.unparse(node)):
                found.append((path.name, node.lineno, ast.unparse(node), True))
    return found


def fields(text: str) -> set[str]:
    return {name for _literal, name, _spec, _conversion in string.Formatter().parse(text) if name}


class HookCatalogTest(HermeticTest):
    def test_every_russian_text_of_the_hooks_has_an_english_one(self):
        missing = [f"{name}:{line}: {text!r}" for name, line, text, formatted in russian_texts()
                   if not formatted and text not in ENGLISH]
        self.assertEqual(missing, [])

    def test_no_russian_text_is_an_f_string(self):
        built = [f"{name}:{line}: {text}" for name, line, text, formatted in russian_texts() if formatted]
        self.assertEqual(built, [], "use tr(\"... {name} ...\", name=value)")

    def test_the_english_text_has_the_fields_of_the_russian_one(self):
        self.assertEqual({russian: english for russian, english in ENGLISH.items() if fields(russian) != fields(english)}, {})

    def test_the_catalog_keeps_no_text_the_code_dropped(self):
        used = {text for _name, _line, text, _formatted in russian_texts()}
        self.assertEqual(sorted(set(ENGLISH) - used), [])

    def test_a_transient_mark_stays_inside_the_messages_that_carry_it(self):
        # settled() finds a mark in a warning written earlier: its English form must be part of the English texts.
        for mark in review_common.TRANSIENT:
            carriers = [russian for russian in ENGLISH if mark in russian and russian != mark]
            self.assertTrue(carriers, mark)
            for russian in carriers:
                self.assertIn(ENGLISH[mark], ENGLISH[russian], russian)


class HookLanguageTest(HermeticTest):
    def english(self) -> None:
        directory = hook_config.config_dir()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "hooks.json").write_text(json.dumps({"language": "en"}), encoding="utf-8")
        HookLanguage.current = None

    def test_without_the_setting_the_hooks_speak_russian(self):
        self.assertEqual(hook_config.HookConfig().language(), "ru")
        self.assertEqual(tr("в этом каталоге"), "в этом каталоге")

    def test_a_refusal_speaks_the_setup_language(self):
        self.english()
        answer = shell_quoting.refusal('python3 -c "print(`date`)"')
        reason = answer["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("backtick", reason)
        self.assertIsNone(CYRILLIC.search(reason), reason)

    def test_the_reviewer_is_asked_in_english_and_answers_in_english(self):
        self.english()
        prompt = review_common.ReviewPrompt.inline().render("the description", "the diff", runs=True)
        self.assertIn("summary (1–3 sentences in English)", prompt)
        self.assertIsNone(CYRILLIC.search(prompt), prompt)
        self.assertIn("the description", prompt)

    def test_a_transient_warning_is_found_in_either_language(self):
        self.english()
        warning = tr("находки не подтверждались запуском: {reason}", reason=tr("перепроверка не прошла"))
        self.assertFalse(review_common.settled([warning]))
        self.assertFalse(review_common.settled(["находки не подтверждались запуском: перепроверка не прошла"]))
        self.assertTrue(review_common.settled([tr("на Windows у Claude Code нет песочницы для команд")]))
        self.assertEqual(both("перепроверка не прошла"), ("перепроверка не прошла", "the rerun failed"))


class HookCommandTest(HermeticTest):
    TEXT = "нет успешного прогона тестов на HEAD {head}: python3 ~/.claude/hooks/review_evidence.py test --repo {root} -- <go test ... | pytest ... | npm test>"

    def test_a_message_names_a_python_that_runs(self):
        with mock.patch.object(hook_text, "python3_runs", return_value=True):
            message = tr(self.TEXT, head="abc", root="repo")
        if os.name == "nt":
            self.assertNotIn("python3 ~", message)
            self.assertIn(Path(sys.executable).as_posix(), message)
            self.assertIn((Path.home() / ".claude/hooks/review_evidence.py").as_posix(), message)
        else:
            self.assertIn("python3 ~/.claude/hooks/review_evidence.py test", message)

    def test_a_path_of_a_windows_message_is_not_expanded_by_powershell(self):
        for path, spelled in (("C:/Users/Ann Lee/x.py", '"C:/Users/Ann Lee/x.py"'), ("C:/Users/Ann$Lee/x.py", "'C:/Users/Ann$Lee/x.py'"),
                              ("C:/Users/O'Brien `x/x.py", "'C:/Users/O''Brien `x/x.py'")):
            with self.subTest(path=path):
                self.assertEqual(hook_text.quoted(path), spelled)

    @unittest.skipIf(os.name == "nt", "Windows never takes python3")
    def test_without_python3_a_message_names_the_python_of_the_hooks(self):
        with mock.patch.object(hook_text, "python3_runs", return_value=False), mock.patch.object(sys, "executable", "/opt/a b/python"):
            self.assertIn(": '/opt/a b/python' ~/.claude/hooks/review_evidence.py test --repo repo -- ", tr(self.TEXT, head="abc", root="repo"))

    @unittest.skipIf(os.name == "nt", "Windows never takes python3")
    def test_a_stub_of_python3_is_no_python(self):
        ask = hook_text.python3_runs.__wrapped__
        for platform, found, tools, runs in (("darwin", "/usr/bin/python3", 0, True), ("darwin", "/usr/bin/python3", 2, False),
                                             ("darwin", "/opt/homebrew/bin/python3", 2, True), ("linux", "/usr/bin/python3", 2, True),
                                             ("linux", None, 0, False)):
            with self.subTest(platform=platform, found=found, tools=tools), mock.patch.object(sys, "platform", platform), \
                    mock.patch.object(hook_text.shutil, "which", return_value=found), \
                    mock.patch.object(hook_text.subprocess, "run", return_value=mock.Mock(returncode=tools)):
                self.assertIs(ask(), runs)


class Utf8OutputTest(HermeticTest):
    """On Windows a pipe is written in the ANSI code page: a hook printing Russian crashed, and the agent ran the
    command the hook could not stop."""

    def test_a_hook_writes_utf8_into_a_pipe_of_another_code_page(self):
        code = "import json, hook_text; print(json.dumps({'reason': 'отказ'}, ensure_ascii=False))"
        environment = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
        result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parent, capture_output=True,
                                env=environment, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(result.stdout.decode("utf-8"))["reason"], "отказ")

    def test_tool_output_is_read_as_utf8(self):
        code = "import sys; sys.stdout.buffer.write('отказ'.encode() + b' \\xff')"
        self.assertEqual(review_common.run([sys.executable, "-c", code], Path(".")).stdout, "отказ \ufffd")

    def test_a_lone_carriage_return_of_a_program_is_no_new_line(self):
        code = "import sys; sys.stdout.buffer.write(b'one\\rtwo\\n')"
        self.assertEqual(review_common.run([sys.executable, "-c", code], Path(".")).stdout, "one\rtwo\n")


if __name__ == "__main__":
    unittest.main()
