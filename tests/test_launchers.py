"""setup.sh / setup.ps1 started on their own, as from a download link: they clone the repository and run the wizard."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

REPOSITORY = Path(__file__).resolve().parent.parent


@unittest.skipUnless(shutil.which("git") and shutil.which("uv"), "needs git and uv")
class StandaloneLauncherTest(HermeticTest):
    real_programs = ("git", "uv", "python3.12", "python3")
    # On Windows uv and git keep their caches and installs under the user's folders.
    real_variables = ("USERPROFILE", "APPDATA", "LOCALAPPDATA")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.clone = self.work / "ml-setup"
        self.environment = {**os.environ, "ML_SETUP_URL": str(REPOSITORY), "ML_SETUP_HOME": str(self.clone)}

    def launcher(self) -> Path:
        name = "setup.ps1" if sys.platform == "win32" else "setup.sh"
        copy = self.work / "download" / name
        copy.parent.mkdir()
        shutil.copy(REPOSITORY / name, copy)
        return copy

    def run_launcher(self, command: list[str], stdin: bytes | None = None) -> subprocess.CompletedProcess:
        result = subprocess.run(command, cwd=self.work, env=self.environment, input=stdin, capture_output=True,
                                timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result

    def test_a_downloaded_launcher_clones_the_repository_and_starts_the_wizard(self):
        launcher = self.launcher()
        if sys.platform == "win32":
            command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(launcher), "--help"]
        else:
            command = ["sh", str(launcher), "--help"]
        self.assertIn(b"usage", self.run_launcher(command).stdout)
        self.assertTrue((self.clone / "ml_setup").is_dir())
        # The second run uses the clone it made.
        self.assertIn(b"usage", self.run_launcher(command).stdout)

    @unittest.skipIf(sys.platform == "win32", "sh only")
    def test_the_launcher_piped_into_sh_works(self):
        script = (REPOSITORY / "setup.sh").read_bytes()
        self.assertIn(b"usage", self.run_launcher(["sh", "-s", "--", "--help"], stdin=script).stdout)
        self.assertTrue((self.clone / "ml_setup").is_dir())


if __name__ == "__main__":
    unittest.main()
