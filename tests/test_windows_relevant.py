"""A pushed change runs the Windows VM only when it may behave differently there: a change of text alone does not."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY / "layers" / "core" / "hooks"))

from test_support import HermeticTest  # noqa: E402

SCRIPT = REPOSITORY / ".githooks" / "windows_relevant.py"
HOOK = '''"""A hook."""
import subprocess


def refuse(path):
    """Refuses a path."""
    # the path is read as given
    subprocess.run(["git", "worktree", "add", path])
    return tr("Отказ: путь {path} занят", path=path)
'''


class WindowsRelevanceTest(HermeticTest):
    real_programs = ("git",)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")
        self.base = self.commit({"layers/core/hooks/hook.py": HOOK, "layers/core/hooks/hook_text_en.py": "ENGLISH = {}\n",
                                 "setup.sh": "echo setup\n", "docs/page.html": "<p>page</p>\n"})

    def git(self, *argv: str) -> str:
        return subprocess.run(["git", *argv], cwd=self.work, capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        for name, content in files.items():
            path = self.work / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        return self.git("rev-parse", "HEAD")

    def needs_windows(self, files: dict[str, str | None]) -> bool:
        commit = self.commit(files)
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), self.base, commit], cwd=self.work, capture_output=True, text=True)
        self.assertIn(result.returncode, (0, 10), result.stderr)
        return result.returncode != 10

    def test_a_change_of_text_alone_needs_no_vm(self):
        cases = {
            "a tr() string": HOOK.replace("Отказ: путь {path} занят", "Отказ: путь {path} уже занят"),
            "a docstring": HOOK.replace('"""Refuses a path."""', '"""Refuses a path that is taken."""'),
            "a module docstring": HOOK.replace('"""A hook."""', '"""The hook of paths."""'),
            "a comment": HOOK.replace("# the path is read as given", "# the path, as the person gave it"),
        }
        for case, content in cases.items():
            with self.subTest(case=case):
                self.assertFalse(self.needs_windows({"layers/core/hooks/hook.py": content}))
        self.assertFalse(self.needs_windows({"layers/core/hooks/hook_text_en.py": "ENGLISH = {'a': 'b'}\n"}))
        self.assertFalse(self.needs_windows({"layers/core/hooks/RULES.md": "a rule\n"}))
        self.assertFalse(self.needs_windows({"docs/page.html": "<p>another page</p>\n"}), "outside the Windows paths")

    def test_a_change_that_may_behave_differently_needs_the_vm(self):
        cases = {
            "a string outside tr()": {"layers/core/hooks/hook.py": HOOK.replace('"worktree", "add"', '"worktree", "add", "--detach"')},
            "logic": {"layers/core/hooks/hook.py": HOOK.replace("return tr(", "return path and tr(")},
            "a new file": {"layers/core/hooks/new.py": "x = 1\n"},
            "a deleted file": {"layers/core/hooks/hook.py": None},
            "a setup script": {"setup.sh": "echo setup again\n"},
            "the bench": {"bench/bench.py": "x = 1\n"},
            "a plugin": {"plugins/pane/hooks/register.tsx": "export {}\n"},
            "the native permissions": {"native/settings.json": "{}\n"},
            "the hook table": {"layers/core/layer.json": "{}\n"},
            "a file that does not parse": {"layers/core/hooks/hook.py": HOOK + "def broken(:\n"},
            "the catalog deleted": {"layers/core/hooks/hook_text_en.py": None},
            "a module renamed to a document": {"layers/core/hooks/hook.py": None, "layers/core/hooks/hook.md": HOOK},
        }
        for case, files in cases.items():
            with self.subTest(case=case):
                self.base = self.git("rev-parse", "HEAD")
                self.assertTrue(self.needs_windows(files))
                self.git("revert", "--no-edit", "HEAD")  # back to the base for the next case


    def test_a_python_that_fails_before_deciding_means_the_vm(self):
        result = subprocess.run([sys.executable, "-I", str(SCRIPT)], cwd=self.work, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 10, "no arguments: an error, never 'no VM'")
