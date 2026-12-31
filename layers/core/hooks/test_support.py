"""The base of every test in this repository: a test sees nothing of the machine running it.

Tests that passed on the developer's machine and failed on a clean one (a program found on PATH, the real home
folder, Ctrl+C ignored by the shell that started them, REVIEW_CHILD set by a reviewer) all read something the test
did not set up. HermeticTest gives each test a temporary home, an empty program search path for shutil.which and
the default Ctrl+C handler; a test that needs a real program says so with `real_programs`.

Not installed with the hooks: the installer skips test_* files.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# The wizard runs with PYTHONUTF8 (setup.ps1) and the hooks set this themselves: a module run alone on Windows must not
# fail at printing an arrow into a pipe in the ANSI code page.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

HOME_VARIABLES = ("HOME", "USERPROFILE")
FOLDER_VARIABLES = {"APPDATA": "AppData/Roaming", "LOCALAPPDATA": "AppData/Local", "XDG_CONFIG_HOME": ".config",
                    "XDG_DATA_HOME": ".local/share", "XDG_STATE_HOME": ".local/state", "XDG_CACHE_HOME": ".cache",
                    "CODEX_HOME": ".codex"}
INHERITED = ("REVIEW_CHILD", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_ENTRYPOINT", "CLAUDECODE", "CODEX_THREAD_ID", "STATEM_STATE_DIR", "STATEM_RUN_ID",
             "PLAYWRIGHT_BROWSERS_PATH", "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL")


def allow_other_vendor() -> None:
    """The profile of a setup whose person said nothing against a review by the other vendor."""
    from hook_config import config_dir
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "profile.json").write_text("{}", encoding="utf-8")


class HermeticTest(unittest.TestCase):
    real_programs: tuple[str, ...] = ()  # found by shutil.which as on the machine: git for tests that clone
    real_variables: tuple[str, ...] = ()  # kept as on the machine: the folders a real installer works in

    def run(self, result=None):
        with self._hermetic():
            return super().run(result)

    @contextlib.contextmanager
    def _hermetic(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            self.test_home = Path(directory).resolve() / "home"
            self.test_home.mkdir()
            programs = Path(directory).resolve() / "bin"
            programs.mkdir()
            real_which = shutil.which
            # git puts its own git-core first on the PATH of a hook: a push runs the suites with it. Apple's git started
            # through a link to that one does not find its files (no hooks in a new repository, no clone).
            machine = os.pathsep.join(folder for folder in os.environ.get("PATH", os.defpath).split(os.pathsep)
                                      if Path(folder).name != "git-core")
            found = {name: real_which(name, path=machine) for name in self.real_programs}

            temp = Path(tempfile.gettempdir()).resolve()

            def which(command, mode=os.F_OK | os.X_OK, path=None):
                name = os.path.basename(str(command))
                if path is None and found.get(name):
                    return found[name]
                if path is None:
                    # PATH folders the test made (under the temp folder) count; the machine's do not.
                    own = [folder for folder in os.environ.get("PATH", "").split(os.pathsep)
                           if folder and Path(folder).resolve().is_relative_to(temp)]
                    path = os.pathsep.join([str(programs), *own])
                return real_which(command, mode, path=path)

            # Child processes too: the system's folders and the test's own, where real_programs are linked one by one
            # (their folder may hold the machine's agents too).
            for name, found_path in found.items():
                # Windows keeps the machine's PATH for child processes, and a link without .exe first on PATH would
                # be opened as a document instead of run.
                if found_path and os.name != "nt":
                    (programs / name).symlink_to(found_path)
            system = [folder for folder in ("/usr/bin", "/bin", "/usr/sbin", "/sbin") if Path(folder).is_dir()]
            path = [str(programs), *system] if os.name != "nt" else [str(programs), os.environ.get("PATH", "")]
            environment = {name: str(self.test_home) for name in HOME_VARIABLES}
            environment["PATH"] = os.pathsep.join(path)
            environment["PYTHONDONTWRITEBYTECODE"] = "1"  # bytecode of a file rewritten within a second can be stale
            # The wizard's language comes from the machine's locale otherwise; a test that wants English says so.
            environment["ML_SETUP_LANGUAGE"] = "ru"
            environment.update({name: str(self.test_home / folder) for name, folder in FOLDER_VARIABLES.items()})
            for name in self.real_variables:
                if name in os.environ:
                    environment[name] = os.environ[name]
            stack.enter_context(mock.patch.dict(os.environ, environment))
            for name in INHERITED:
                os.environ.pop(name, None)
            # A git hook (pre-push from a linked worktree) passes GIT_DIR and its kin: a test's git commands would
            # then work on the repository being pushed instead of the test's own.
            for name in [name for name in os.environ if name.startswith("GIT_")]:
                os.environ.pop(name)
            stack.enter_context(mock.patch("shutil.which", which))
            browsers = sys.modules.get("ml_setup.browsers")
            if browsers is not None:  # looked for by their full paths, not on PATH
                present = browsers.present
                stack.enter_context(mock.patch.object(browsers, "present", lambda path: path.resolve().is_relative_to(temp) and present(path)))
            # The language a run chose stays for the process: each test starts from the code's own.
            i18n = sys.modules.get("ml_setup.i18n")
            if i18n is not None:
                stack.enter_context(mock.patch.object(i18n.Language, "current", i18n.SOURCE))
            # The hooks read their language once per process: each test reads it from its own home again.
            hook_text = sys.modules.get("hook_text")
            if hook_text is not None:
                stack.enter_context(mock.patch.object(hook_text.HookLanguage, "current", None))
            if threading.current_thread() is threading.main_thread():
                previous = signal.signal(signal.SIGINT, signal.default_int_handler)
                stack.callback(signal.signal, signal.SIGINT, previous)
            yield
