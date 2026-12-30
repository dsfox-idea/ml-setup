"""The setup speaks Russian or English: the language is its first question, and English means every word of the
wizard and every rule it installs.

The wizard's texts are Russian in the code and English in ml_setup/locale_en.py; a text missing there would show
Russian to someone who chose English, a field renamed in one place would crash the run. The checks here read the
code itself, then run a whole install and uninstall in English and look for Russian in what the person sees and
in what the agents read.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import re
import string
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))

import test_dry_run  # noqa: E402 - the class by its module: imported by name its tests would run here again
from test_resilience import ResilienceBase  # noqa: E402
from test_support import HermeticTest  # noqa: E402

from ml_setup import cli, i18n  # noqa: E402
from ml_setup.i18n import Language, plural, tr  # noqa: E402
from ml_setup.locale_en import ENGLISH  # noqa: E402

REPOSITORY = Path(__file__).resolve().parent.parent
CYRILLIC = re.compile("[Ѐ-ӿ]")
# Russian on purpose: the name of the language in its own list, and the rule about the Russian form of address,
# which only a Russian setup installs.
RUSSIAN_ONLY = {("i18n.py", "Русский"), ("profile.py", "# D. О пользователе")}


def russian_texts() -> list[tuple[str, int, str, bool]]:
    """(file, line, text, is an f-string) for every Russian string in ml_setup except docstrings."""
    found = []
    for path in sorted((REPOSITORY / "ml_setup").glob("*.py")):
        if path.name == "locale_en.py":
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


class CatalogTest(HermeticTest):
    def test_every_russian_text_of_the_wizard_has_an_english_one(self):
        missing = [f"{name}:{line}: {text!r}" for name, line, text, formatted in russian_texts()
                   if not formatted and text not in ENGLISH
                   and not any(name == file and text.startswith(prefix) for file, prefix in RUSSIAN_ONLY)]
        self.assertEqual(missing, [])

    def test_no_russian_text_is_an_f_string(self):
        # An f-string bakes its values in before tr() sees it, so its English version could never be found.
        built = [f"{name}:{line}: {text}" for name, line, text, formatted in russian_texts() if formatted]
        self.assertEqual(built, [], "use tr(\"... {name} ...\", name=value)")

    def test_the_english_text_has_the_fields_of_the_russian_one(self):
        differ = {russian: english for russian, english in ENGLISH.items() if fields(russian) != fields(english)}
        self.assertEqual(differ, {})

    def test_the_catalog_keeps_no_text_the_code_dropped(self):
        used = {text for _name, _line, text, _formatted in russian_texts()}
        self.assertEqual(sorted(set(ENGLISH) - used), [])

    def test_english_has_no_russian_left(self):
        self.assertEqual([english for english in ENGLISH.values() if CYRILLIC.search(english)
                          and "ты сдела" not in english], [])  # the address options quote the Russian forms


class LanguageTest(HermeticTest):
    def test_the_language_follows_the_setting_then_the_locale(self):
        self.assertEqual(Language.detect({"ML_SETUP_LANGUAGE": "en", "LANG": "ru_RU.UTF-8"}), "en")
        self.assertEqual(Language.detect({"LANG": "ru_RU.UTF-8"}), "ru")
        self.assertEqual(Language.detect({"LC_ALL": "en_US.UTF-8", "LANG": "ru_RU.UTF-8"}), "en")
        self.assertEqual(Language.detect({"LANG": "C.UTF-8"}), "en")
        with mock.patch.object(i18n.locale, "getlocale", return_value=("Russian_Russia", "1251")):
            self.assertEqual(Language.detect({}), "ru")
        with mock.patch.object(i18n.locale, "getlocale", return_value=(None, None)):
            self.assertEqual(Language.detect({}), "en")

    def test_a_text_and_its_values(self):
        Language.use("en")
        self.assertEqual(tr("создан: {path}", path="/x"), "created: /x")
        self.assertEqual(tr("текст без перевода"), "текст без перевода")
        self.assertEqual([plural(count, ("файл", "файла", "файлов")) for count in (1, 2, 5)], ["file", "files", "files"])
        Language.use("ru")
        self.assertEqual(tr("создан: {path}", path="/x"), "создан: /x")
        self.assertEqual([plural(count, ("файл", "файла", "файлов")) for count in (1, 2, 5, 11, 21)],
                         ["файл", "файла", "файлов", "файлов", "файл"])
        with self.assertRaises(ValueError):
            Language.use("de")


class EnglishRunTest(ResilienceBase):
    """A person who answers English: the whole run, its files and a later run speak English."""

    ANSWERS = {**test_dry_run.DryRunTest.ANSWERS, "language": "en"}
    run_cli = test_dry_run.DryRunTest.run_cli
    snapshot = test_dry_run.DryRunTest.snapshot

    def agent_texts(self) -> dict[str, str]:
        files = [self.home / ".claude" / "CLAUDE.md", self.home / ".codex" / "AGENTS.md",
                 *sorted((self.home / ".claude" / "phases").glob("*.md"))]
        return {path.relative_to(self.home).as_posix(): path.read_text(encoding="utf-8") for path in files}

    def test_the_language_is_the_first_question(self):
        asked = []
        real = cli.AnswersPrompter.choose

        def choose(prompter, key, *args, **kwargs):
            asked.append(key)
            return real(prompter, key, *args, **kwargs)

        self.fresh()
        with mock.patch.object(cli.AnswersPrompter, "choose", choose):
            self.run_cli("install", dry_run=True)
        self.assertEqual(asked[0], "language")

    def test_an_english_install_shows_and_installs_english(self):
        self.fresh()
        code, _steps, text = self.run_cli("install", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertIsNone(CYRILLIC.search(text), text)
        for name, content in self.agent_texts().items():
            self.assertIsNone(CYRILLIC.search(content), name)
        config = self.home / ".config" / "ml-setup"
        self.assertEqual(json.loads((config / "hooks.json").read_text(encoding="utf-8"))["language"], "en")
        self.assertEqual(json.loads((config / "profile.json").read_text(encoding="utf-8"))["language"], "en")

    @unittest.skipIf(os.name == "nt", "the install is simulated with the Linux layout; a hook on Windows reads %APPDATA%")
    def test_the_installed_hooks_answer_in_english(self):
        import subprocess

        self.fresh()
        self.run_cli("install", dry_run=False)
        hook = self.home / ".claude" / "hooks" / "shell_quoting.py"
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": 'python3 -c "print(`date`)"'}}
        result = subprocess.run([sys.executable, "-I", str(hook)], input=json.dumps(payload), capture_output=True,
                                text=True, timeout=60, env={**os.environ, "HOME": str(self.home)})
        reason = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("backtick", reason)
        self.assertIsNone(CYRILLIC.search(reason), reason)
        phases = sorted((self.home / ".claude" / "phases").glob("*.md"))
        self.assertTrue(phases)
        self.assertFalse(any(CYRILLIC.search(path.read_text(encoding="utf-8")) for path in phases))

    def test_a_later_run_keeps_english_and_uninstall_speaks_it(self):
        self.fresh()
        self.run_cli("install", dry_run=False)
        # No answer to the language question now: the saved choice is the default.
        code, _steps, text = self.run_cli("install", dry_run=False, answers_extra={"language": None})
        self.assertEqual(code, 0, text)
        self.assertIsNone(CYRILLIC.search(text), text)
        code, _steps, text = self.run_cli("uninstall", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertIsNone(CYRILLIC.search(text), text)

    def test_a_run_stopped_in_russian_is_named_in_english_by_the_next_one(self):
        self.fresh()
        self.run_cli("install", dry_run=False, answers_extra={"language": "ru"})
        ledger_path = self.home / ".config" / "ml-setup" / "ledger.json"
        # The key this version keeps, and the Russian title an older one kept.
        for stopped_at in ("programs", "Программы"):
            with self.subTest(stopped_at=stopped_at):
                ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
                ledger["last_run"] = {"status": "stopped", "step": stopped_at}
                ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
                code, _steps, text = self.run_cli("install", dry_run=False)
                self.assertEqual(code, 0, text)
                self.assertIn('at the step "Programs"', text)
                # The summary of the earlier, Russian run names its language in that language.
                self.assertIsNone(CYRILLIC.search(text.replace("Русский", "")), text)

    def test_switching_the_language_replaces_the_rules_and_the_phases(self):
        self.fresh()
        self.run_cli("install", dry_run=False, answers_extra={"language": "ru"})
        self.assertTrue(all(CYRILLIC.search(content) for content in self.agent_texts().values()))
        code, _steps, text = self.run_cli("install", dry_run=False)
        self.assertEqual(code, 0, text)
        for name, content in self.agent_texts().items():
            self.assertIsNone(CYRILLIC.search(content), name)


class PluginTextsTest(HermeticTest):
    """The plugins cannot read the wizard's catalog: each keeps its texts in hooks/texts.ts, a table per language."""

    PLUGINS = sorted(path.parent for path in (REPOSITORY / "plugins").glob("*/hooks"))

    def test_only_the_russian_table_of_a_plugin_holds_russian(self):
        self.assertTrue(self.PLUGINS)
        for plugin in self.PLUGINS:
            for path in sorted((plugin / "hooks").glob("*.ts*")):
                text = path.read_text(encoding="utf-8")
                if path.name == "texts.ts":
                    text = re.sub(r"^  ru: \{.*?\},\n", "", text, flags=re.S | re.M)
                with self.subTest(file=f"{plugin.name}/{path.name}"):
                    self.assertEqual([line for line in text.splitlines() if CYRILLIC.search(line)], [])

    def test_the_tables_have_the_same_texts(self):
        for plugin in self.PLUGINS:
            text = (plugin / "hooks" / "texts.ts").read_text(encoding="utf-8")
            tables = {language: set(re.findall(r"(?:^|,)\s*(\w+): '", re.search(rf"^  {language}: \{{(.*?)\}},\n", text, re.S | re.M).group(1)))
                      for language in ("ru", "en")}
            with self.subTest(plugin=plugin.name):
                self.assertTrue(tables["ru"])
                self.assertEqual(tables["ru"], tables["en"])


class PluginLanguageTest(ResilienceBase):
    """The setup tells its plugins its language through their option in settings.json."""

    def languages(self) -> dict[str, str]:
        return {name: value["options"]["language"] for name, value in self.settings().get("pluginConfigs", {}).items()}

    def pick(self, plugin: str, language: str) -> None:
        data = self.settings()
        data.setdefault("pluginConfigs", {})[plugin] = {"options": {"language": language}}
        (self.home / ".claude/settings.json").write_text(json.dumps(data), encoding="utf-8")

    def test_the_plugins_of_the_mode_get_the_language_and_uninstall_takes_it_back(self):
        before = self.read(".claude/settings.json")
        for mode, language, expected in (("native", "en", {"task-pane@ml-setup": "en"}),
                                         ("classic", "ru", {"bg-watch@ml-setup": "ru", "task-pane@ml-setup": "ru"})):
            profile = dataclasses.replace(self.profile(["claude"], workplace=False), mode=mode, language=language)
            self.install(profile)
            with self.subTest(mode=mode):
                self.assertEqual(self.languages(), expected)
        self.uninstall()
        self.assertEqual(json.loads(self.read(".claude/settings.json")), json.loads(before))

    def test_without_the_plugins_nothing_is_set(self):
        self.install(dataclasses.replace(self.profile(["claude"], workplace=False), skipped_steps=["plugins"]))
        self.assertEqual(self.languages(), {})

    def test_the_language_picked_by_hand_stays(self):
        profile = self.profile(["claude"], workplace=False)
        self.install(profile)
        self.pick("task-pane@ml-setup", "en")
        self.pick("other@place", "de")
        # Also after the setup spoke that language for a while: it does not take the key back.
        for language in ("ru", "ru", "en", "ru"):
            self.install(dataclasses.replace(profile, language=language))
            self.assertEqual(self.languages(), {"bg-watch@ml-setup": language, "task-pane@ml-setup": "en", "other@place": "de"})
        self.uninstall()
        self.assertEqual(self.languages(), {"task-pane@ml-setup": "en", "other@place": "de"})

    def test_a_language_picked_before_the_setup_came_stays(self):
        self.pick("task-pane@ml-setup", "en")
        self.install(self.profile(["claude"], workplace=False))
        self.assertEqual(self.languages(), {"bg-watch@ml-setup": "ru", "task-pane@ml-setup": "en"})


if __name__ == "__main__":
    unittest.main()
