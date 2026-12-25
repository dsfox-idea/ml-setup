"""setup.sh / setup.ps1 started on their own, as from a download link: they clone the repository and run the wizard.
A clone of the launcher follows the stable channel, the newest release tag vX.Y.Z; a developer's copy on a branch
pulls its branch as before."""

from __future__ import annotations

import http.server
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))
from test_support import HermeticTest  # noqa: E402

REPOSITORY = Path(__file__).resolve().parent.parent
MARK = ".ml-setup-archive"  # what the launcher leaves in a copy it downloaded without git
# The wizard of the test repository: says which version of it runs.
MAIN = "import pathlib\nprint('usage', (pathlib.Path(__file__).parent.parent / 'VERSION').read_text().strip())\n"

# A launcher from before the channel: it only pulls its branch.
OLD_SH = """#!/usr/bin/env sh
set -eu
repo=$(cd "$(dirname "$0")" && pwd)
git -C "$repo" pull --ff-only --quiet || true
cd "$repo"
exec uv run --no-project --python 3.12 python -m ml_setup "$@"
"""
OLD_PS1 = """$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
git -C $repo pull --ff-only --quiet *> $null
Set-Location $repo
uv run --no-project --python 3.12 python -m ml_setup @args
exit $LASTEXITCODE
"""


class LauncherBase(HermeticTest):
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


@unittest.skipUnless(shutil.which("git") and shutil.which("uv"), "needs git and uv")
class StandaloneLauncherTest(LauncherBase):
    def test_a_downloaded_launcher_clones_the_newest_release_and_starts_its_wizard(self):
        self.commit("v0.2.0", tag=True)
        self.commit("v0.3.0", tag=True)
        self.commit("main-2")  # main runs ahead of the release
        launcher = self.launcher()
        self.assertIn("usage v0.3.0", self.run_launcher(self.command(launcher)))
        self.assertEqual(self.git(self.clone, "config", "--get", "ml-setup.channel"), "stable")
        # The second run updates to a newer release, and only to a release.
        self.commit("v0.4.0", tag=True)
        self.commit("main-3")
        self.assertIn("usage v0.4.0", self.run_launcher(self.command(launcher)))
        self.assertIn("usage v0.4.0", self.run_launcher(self.command(self.clone / launcher.name)))

    def test_without_a_release_the_clone_stays_on_main(self):
        self.assertIn("usage main-1", self.run_launcher(self.command(self.launcher())))
        self.commit("main-2")
        self.assertIn("usage main-2", self.run_launcher(self.command(self.launcher())))

    def test_a_copy_installed_from_main_moves_to_the_next_release_and_never_back(self):
        self.commit("v0.2.0", tag=True)
        self.commit("main-2")
        self.git(self.work, "clone", "-q", str(self.origin), str(self.clone))  # an install made before the channel
        script = self.clone / self.launcher().name
        self.assertIn("usage main-2", self.run_launcher(self.command(script)), "v0.2.0 is older: no step back")
        self.assertEqual(self.git(self.clone, "config", "--get", "ml-setup.channel"), "stable")
        self.commit("v0.3.0", tag=True)
        self.commit("main-3")
        self.assertIn("usage v0.3.0", self.run_launcher(self.command(script)))

    def test_the_main_channel_and_a_developer_copy_pull_their_branch(self):
        self.commit("v0.2.0", tag=True)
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

    def test_an_old_copy_is_moved_forward_by_a_new_launcher_before_its_own_script_runs(self):
        old = (OLD_PS1 if sys.platform == "win32" else OLD_SH).encode()
        current = (self.origin / self.launcher().name).read_bytes()
        (self.origin / self.launcher().name).write_bytes(old)
        self.commit("old-main")
        self.git(self.work, "clone", "-q", str(self.origin), str(self.clone))  # installed before this change
        (self.origin / self.launcher().name).write_bytes(current)
        self.commit("v0.3.0", tag=True)
        self.commit("main-3")
        self.assertIn("usage v0.3.0", self.run_launcher(self.command(self.launcher())))

    def test_an_old_copy_with_local_changes_is_not_pulled_to_main_by_its_own_script(self):
        name = self.launcher().name
        current = (self.origin / name).read_bytes()
        (self.origin / name).write_bytes((OLD_PS1 if sys.platform == "win32" else OLD_SH).encode())
        self.commit("old-main")
        self.git(self.work, "clone", "-q", str(self.origin), str(self.clone))  # installed before the channel
        (self.origin / name).write_bytes(current)
        self.commit("v0.3.0", tag=True)
        self.commit("main-3")
        local = self.clone / "ml_setup" / "__init__.py"
        local.write_text("local = True\n")
        output = self.run_launcher(self.command(self.launcher()))
        self.assertIn("local changes", output)
        self.assertIn("usage old-main", output)
        self.assertEqual(local.read_text(), "local = True\n")

    def test_the_main_channel_without_a_network_keeps_the_release(self):
        self.commit("v0.3.0", tag=True)
        launcher = self.launcher()
        self.run_launcher(self.command(launcher))
        self.commit("v0.4.0", tag=True)
        self.run_launcher(self.command(launcher))  # the clone's own main is still at v0.3.0
        self.git(self.clone, "config", "ml-setup.channel", "main")
        away = self.origin.rename(self.work / "away")
        output = self.run_launcher(self.command(self.clone / launcher.name))
        self.assertIn("usage v0.4.0", output)
        self.assertIn("Could not", output)
        away.rename(self.origin)
        self.commit("main-5")
        self.assertIn("usage main-5", self.run_launcher(self.command(self.clone / launcher.name)))

    def test_the_main_channel_takes_a_release_copy_back_onto_main(self):
        self.commit("v0.3.0", tag=True)
        self.run_launcher(self.command(self.launcher()))
        self.git(self.clone, "config", "ml-setup.channel", "main")
        self.commit("main-3")
        self.assertIn("usage main-3", self.run_launcher(self.command(self.clone / self.launcher().name)))
        self.assertEqual(self.git(self.clone, "rev-parse", "--abbrev-ref", "HEAD"), "main")

    def test_the_main_channel_keeps_following_main_after_its_branch_was_deleted(self):
        self.commit("v0.3.0", tag=True)
        self.run_launcher(self.command(self.launcher()))
        self.git(self.clone, "branch", "-qD", "main")
        self.git(self.clone, "config", "ml-setup.channel", "main")
        script = self.clone / self.launcher().name
        for version in ("main-3", "main-4"):
            self.commit(version)
            self.assertIn(f"usage {version}", self.run_launcher(self.command(script)))

    def test_a_copy_with_local_changes_stays_at_its_version(self):
        self.commit("v0.3.0", tag=True)
        launcher = self.launcher()
        self.run_launcher(self.command(launcher))
        (self.clone / "ml_setup" / "__init__.py").write_text("local = True\n")
        self.commit("v0.4.0", tag=True)
        output = self.run_launcher(self.command(self.clone / launcher.name))
        self.assertIn("usage v0.3.0", output)
        self.assertIn("local changes", output)

    @unittest.skipIf(sys.platform == "win32", "sh only")
    def test_the_launcher_piped_into_sh_works(self):
        self.commit("v0.2.0", tag=True)
        script = (REPOSITORY / "setup.sh").read_bytes()
        self.assertIn("usage v0.2.0", self.run_launcher(["sh", "-s", "--", "--help"], stdin=script))


class GitHubLike(http.server.BaseHTTPRequestHandler):
    """What the launcher asks of the repository's address without git: the list of refs and a release's archive."""

    def do_GET(self):  # noqa: N802 - the name http.server calls
        body = self.server.answers.get(self.path)
        self.send_response(404 if body is None else 200)
        self.end_headers()
        self.wfile.write(body or b"")

    def log_message(self, *_arguments) -> None:
        pass


@unittest.skipUnless(shutil.which("git") and shutil.which("uv"), "needs git and uv")
class NoGitLauncherTest(LauncherBase):
    """A clean machine: no git, so the launcher downloads the newest release as an archive."""

    # What macOS and a small Linux have, git left out.
    SYSTEM = ("sh", "bash", "curl", "tar", "gzip", "tr", "sed", "sort", "tail", "head", "mktemp", "mkdir", "rmdir", "rm", "mv",
              "chmod", "cat", "dirname", "uname", "env", "xcode-select", "uv", "python3", "python3.12")

    def setUp(self):
        super().setUp()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHubLike)
        self.answers = server.answers = {}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/setup.git"
        self.environment["ML_SETUP_URL"] = self.url
        self.programs = self.work / "programs"
        if sys.platform == "win32":
            folders = self.environment["PATH"].split(os.pathsep)
            self.environment["PATH"] = os.pathsep.join(
                folder for folder in folders if folder and not list(Path(folder).glob("git.*")))
            return
        self.programs.mkdir()
        for name in self.SYSTEM:
            found = shutil.which(name) or shutil.which(name, path="/usr/bin:/bin:/usr/sbin:/sbin")
            if found:
                (self.programs / name).symlink_to(found)
        self.environment["PATH"] = str(self.programs)

    def publish(self) -> None:
        """The refs and archives of the origin, as GitHub answers them."""
        tags = self.git(self.origin, "tag", "-l").split()
        head = self.git(self.origin, "rev-parse", "HEAD")
        refs = [f"{head} HEAD\0multi_ack side-band-64k", f"{head} refs/heads/main"]
        for tag in tags:
            refs += [f"{head} refs/tags/{tag}", f"{head} refs/tags/{tag}^{{}}"]
            for suffix, kind in (("tar.gz", "tar.gz"), ("zip", "zip")):
                archive = self.work / f"{tag}.{suffix}"
                self.git(self.origin, "archive", f"--format={kind}", f"--prefix=setup-{tag[1:]}/", "-o", str(archive), tag)
                self.answers[f"/setup/archive/refs/tags/{tag}.{suffix}"] = archive.read_bytes()
        lines = ["001e# service=git-upload-pack\n0000"] + [f"{len(ref) + 5:04x}{ref}\n" for ref in refs]
        self.answers["/setup.git/info/refs?service=git-upload-pack"] = ("".join(lines) + "0000").encode()

    def release(self, *versions: str) -> None:
        for version in versions:
            self.commit(version, tag=True)
        self.publish()

    def git_arrives(self, repository: Path) -> None:
        """git is on the machine now; it takes the copy's repository from a folder, as the server speaks no git."""
        self.environment["PATH"] = os.environ["PATH"]
        self.environment |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{repository.as_posix()}.insteadOf",
                             "GIT_CONFIG_VALUE_0": self.url}

    def assert_clone_of(self, release: str) -> None:
        self.assertEqual(self.git(self.clone, "status", "--porcelain"), "")
        self.assertEqual(self.git(self.clone, "describe", "--tags"), release)
        self.assertEqual(self.git(self.clone, "config", "--get", "ml-setup.channel"), "stable")
        self.assertFalse((self.clone / MARK).exists() or (self.clone / ".git.part").exists())

    def test_the_newest_release_is_downloaded_and_its_wizard_starts(self):
        self.release("v0.2.0", "v0.9.0", "v0.10.0")
        self.git(self.origin, "tag", "v0.11.0-rc1")
        self.commit("main-2")
        self.publish()
        self.environment["ML_SETUP_HOME"] += "/"
        output = self.run_launcher(self.command(self.launcher()))
        self.assertIn("usage v0.10.0", output)
        self.assertFalse((self.clone / ".git").exists())
        self.assertEqual((self.clone / MARK).read_text().split(), [self.url, "v0.10.0"])
        self.assertEqual([path.name for path in self.work.glob("ml-setup*")], ["ml-setup"], "no partial copy is left")
        # Again, still without git: the copy works as it is.
        self.assertIn("usage v0.10.0", self.run_launcher(self.command(self.launcher())))

    def test_the_archive_becomes_a_clone_that_later_runs_update(self):
        self.release("v0.3.0")
        launcher = self.launcher()
        self.run_launcher(self.command(launcher))
        self.git_arrives(self.work / "nowhere")
        output = self.run_launcher(self.command(self.clone / launcher.name))
        self.assertIn("Could not connect", output)
        self.assertIn("usage v0.3.0", output, "without a network the copy works as it is")
        self.assertFalse((self.clone / ".git").exists() or (self.clone / ".git.part").exists())
        (self.clone / ".git.part").mkdir()  # a run killed in the middle left it
        self.git_arrives(self.origin)
        self.assertIn("usage v0.3.0", self.run_launcher(self.command(self.clone / launcher.name)))
        self.assert_clone_of("v0.3.0")
        self.commit("v0.4.0", tag=True)
        self.assertIn("usage v0.4.0", self.run_launcher(self.command(self.clone / launcher.name)))

    @unittest.skipIf(sys.platform == "win32", "sh only")
    def test_a_release_older_than_archives_is_connected_when_its_wizard_installs_git(self):
        name = self.launcher().name
        (self.origin / name).write_text(OLD_SH)
        (self.programs / "uv").rename(self.work / "uv")  # found only where the launcher puts it
        local = self.test_home / ".local" / "bin"
        local.mkdir(parents=True)
        (self.work / "uv").rename(local / "uv")
        real = shutil.which("git")
        (self.origin / "ml_setup" / "__main__.py").write_text(
            MAIN + f"import sys\npathlib.Path({str(self.programs / 'git')!r}).symlink_to({real!r})\nsys.exit(3)\n")
        self.release("v0.3.0")
        programs = self.environment["PATH"]
        self.git_arrives(self.origin)
        self.environment["PATH"] = programs
        result = subprocess.run(self.command(self.launcher()), cwd=self.work, env=self.environment, capture_output=True,
                                text=True, timeout=300, check=False)
        self.assertIn("usage v0.3.0", result.stdout)
        self.assertEqual(result.returncode, 3, "the wizard's own exit code")
        self.assert_clone_of("v0.3.0")

    def test_a_failed_download_leaves_nothing_and_says_so(self):
        self.release("v0.3.0")
        name = next(path for path in self.answers if path.endswith("zip" if sys.platform == "win32" else "tar.gz"))
        whole = self.answers[name]
        for body in (whole[:len(whole) // 2], None):
            with self.subTest(body=body and len(body)):
                self.answers[name] = body
                result = subprocess.run(self.command(self.launcher()), cwd=self.work, env=self.environment,
                                        capture_output=True, text=True, timeout=300, check=False)
                self.assertIn("Could not download", result.stdout + result.stderr)
                self.assertNotIn("usage", result.stdout)
                self.assertEqual(list(self.work.glob("ml-setup*")), [])

    @unittest.skipIf(sys.platform == "win32", "sh only")
    def test_a_list_of_releases_cut_short_is_not_taken_for_an_older_release(self):
        self.release("v0.3.0", "v0.4.0")
        real = os.path.realpath(self.programs / "curl")
        (self.programs / "curl").unlink()
        broken = self.programs / "curl"
        broken.write_text(f'#!/bin/sh\n"{real}" "$@" | sed "/v0.4.0/d"\ncase "$*" in *info/refs*) exit 18 ;; esac\n')
        broken.chmod(0o755)
        result = subprocess.run(self.command(self.launcher()), cwd=self.work, env=self.environment, capture_output=True,
                                text=True, timeout=300, check=False)
        self.assertIn("Could not download", result.stderr)
        self.assertEqual(list(self.work.glob("ml-setup*")), [])

    def test_a_folder_that_is_not_the_setup_is_kept(self):
        self.release("v0.3.0")
        self.clone.mkdir()
        (self.clone / "notes.txt").write_text("mine")
        result = subprocess.run(self.command(self.launcher()), cwd=self.work, env=self.environment, capture_output=True,
                                text=True, timeout=300, check=False)
        self.assertIn("is not the setup", result.stdout + result.stderr)
        self.assertEqual([path.name for path in self.clone.iterdir()], ["notes.txt"])

    @unittest.skipIf(sys.platform == "win32", "sh only")
    def test_wget_serves_where_curl_is_missing(self):
        self.release("v0.3.0")
        curl = Path(os.path.realpath(self.programs / "curl"))
        (self.programs / "curl").unlink()
        wget = self.programs / "wget"
        wget.write_text(f'#!/bin/sh\nfor url; do :; done\nexec "{curl}" -LsSf "$url"\n')
        wget.chmod(0o755)
        self.assertIn("usage v0.3.0", self.run_launcher(self.command(self.launcher())))

    @unittest.skipUnless(sys.platform == "darwin", "the stub is a macOS program")
    def test_the_macos_git_without_the_command_line_tools_counts_as_missing(self):
        self.release("v0.3.0")
        (self.programs / "xcode-select").unlink()
        stub = self.programs / "xcode-select"
        stub.write_text("#!/bin/sh\nexit 2\n")
        stub.chmod(0o755)
        self.environment["PATH"] = f"{self.programs}:/usr/bin:/bin"
        self.assertIn("usage v0.3.0", self.run_launcher(self.command(self.launcher())))
        self.assertTrue((self.clone / MARK).is_file())


if __name__ == "__main__":
    unittest.main()
