"""setup.sh / setup.ps1 started on their own, as from a download link: they clone the repository and run the wizard.
A clone of the launcher follows the stable channel, the newest release tag vX.Y.Z; a developer's copy on a branch
pulls its branch as before."""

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
# The wizard of the test repository: says which version of it runs.
MAIN = "import pathlib\nprint('usage', (pathlib.Path(__file__).parent.parent / 'VERSION').read_text().strip())\n"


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
        self.origin = self.work / "origin"
        self.origin.mkdir()
        for name in ("setup.sh", "setup.ps1"):
            shutil.copy(REPOSITORY / name, self.origin / name)
        (self.origin / "ml_setup").mkdir()
        (self.origin / "ml_setup" / "__init__.py").write_text("")
        (self.origin / "ml_setup" / "__main__.py").write_text(MAIN)
        self.git(self.origin, "init", "-q", "-b", "main")
        self.commit("main-1")
        self.environment = {**os.environ, "ML_SETUP_URL": str(self.origin), "ML_SETUP_HOME": str(self.clone)}

    @staticmethod
    def git(folder: Path, *argv: str) -> str:
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", "-C", str(folder), *argv],
                              check=True, capture_output=True, text=True, timeout=60).stdout.strip()

    def commit(self, version: str, tag: bool = False) -> None:
        (self.origin / "VERSION").write_text(f"{version}\n")
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-qm", version)
        if tag:
            self.git(self.origin, "tag", "-a", version, "-m", version)

    def launcher(self) -> Path:
        name = "setup.ps1" if sys.platform == "win32" else "setup.sh"
        copy = self.work / "download" / name
        copy.parent.mkdir(exist_ok=True)
        shutil.copy(REPOSITORY / name, copy)
        return copy

    def command(self, script: Path) -> list[str]:
        if sys.platform == "win32":
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "--help"]
        return ["sh", str(script), "--help"]

    def run_launcher(self, command: list[str], stdin: bytes | None = None) -> str:
        result = subprocess.run(command, cwd=self.work, env=self.environment, input=stdin, capture_output=True,
                                timeout=300, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout.decode(errors="replace")

    def test_a_downloaded_launcher_clones_the_newest_release_and_starts_its_wizard(self):
        self.commit("v0.1.0", tag=True)
        self.commit("v0.2.0", tag=True)
        self.commit("main-2")  # main runs ahead of the release
        launcher = self.launcher()
        self.assertIn("usage v0.2.0", self.run_launcher(self.command(launcher)))
        self.assertEqual(self.git(self.clone, "config", "--get", "ml-setup.channel"), "stable")
        # The second run updates to a newer release, and only to a release.
        self.commit("v0.3.0", tag=True)
        self.commit("main-3")
        self.assertIn("usage v0.3.0", self.run_launcher(self.command(launcher)))
        self.assertIn("usage v0.3.0", self.run_launcher(self.command(self.clone / launcher.name)))

    def test_without_a_release_the_clone_stays_on_main(self):
        self.assertIn("usage main-1", self.run_launcher(self.command(self.launcher())))
        self.commit("main-2")
        self.assertIn("usage main-2", self.run_launcher(self.command(self.launcher())))

    def test_a_copy_installed_from_main_moves_to_the_next_release_and_never_back(self):
        self.commit("v0.1.0", tag=True)
        self.commit("main-2")
        self.git(self.work, "clone", "-q", str(self.origin), str(self.clone))  # an install made before the channel
        script = self.clone / self.launcher().name
        self.assertIn("usage main-2", self.run_launcher(self.command(script)), "v0.1.0 is older: no step back")
        self.assertEqual(self.git(self.clone, "config", "--get", "ml-setup.channel"), "stable")
        self.commit("v0.2.0", tag=True)
        self.commit("main-3")
        self.assertIn("usage v0.2.0", self.run_launcher(self.command(script)))

    def test_the_main_channel_and_a_developer_copy_pull_their_branch(self):
        self.commit("v0.1.0", tag=True)
        self.git(self.work, "clone", "-q", str(self.origin), str(self.clone))
        self.git(self.clone, "config", "ml-setup.channel", "main")
        developer = self.work / "dev" / "ml-setup"
        self.git(self.work, "clone", "-q", str(self.origin), str(developer))
        self.commit("main-2")
        name = self.launcher().name
        self.assertIn("usage main-2", self.run_launcher(self.command(self.clone / name)))
        self.assertIn("usage main-2", self.run_launcher(self.command(developer / name)))
        self.assertEqual(subprocess.run(["git", "-C", str(developer), "config", "--get", "ml-setup.channel"],
                                        capture_output=True, timeout=60).returncode, 1, "a developer copy gets no channel")

    @unittest.skipIf(sys.platform == "win32", "sh only")
    def test_the_launcher_piped_into_sh_works(self):
        self.commit("v0.1.0", tag=True)
        script = (REPOSITORY / "setup.sh").read_bytes()
        self.assertIn("usage v0.1.0", self.run_launcher(["sh", "-s", "--", "--help"], stdin=script))


if __name__ == "__main__":
    unittest.main()
