"""The browser of the playwright MCP server: one of the machine, or a Chromium the setup has Playwright download."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPOSITORY), str(REPOSITORY / "tests"), str(REPOSITORY / "layers" / "core" / "hooks")]
from test_support import HermeticTest  # noqa: E402

from ml_setup import browsers  # noqa: E402
from ml_setup.mcp import McpCatalog  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from test_installer import InstallerBase  # noqa: E402

MAC = {name: Path(f"/Applications/{name}.app/Contents/MacOS/{name}") for name in ("Google Chrome", "Microsoft Edge", "Brave Browser", "Vivaldi")}


class BrowserArgumentsTest(HermeticTest):
    def arguments(self, platform: str, *there: Path | str) -> tuple[str, ...] | None:
        with mock.patch.object(browsers, "present", lambda path: path in {Path(each) for each in there}):
            return browsers.browser_arguments(OsLayout(self.test_home, platform))

    def test_macos(self):
        chrome, edge, brave, vivaldi = MAC.values()
        self.assertEqual(self.arguments("darwin", chrome, edge, vivaldi), ())
        self.assertEqual(self.arguments("darwin", edge, vivaldi), ("--browser", "msedge"))
        self.assertEqual(self.arguments("darwin", vivaldi, brave), ("--executable-path", str(brave)))
        self.assertIsNone(self.arguments("darwin"))

    def test_windows(self):
        folders = {"LOCALAPPDATA": "C:/Users/ann/AppData/Local", "PROGRAMFILES": "C:/Program Files", "PROGRAMFILES(X86)": "C:/Program Files (x86)"}
        with mock.patch.dict(os.environ, folders):
            edge = "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"
            self.assertEqual(self.arguments("win32", edge), ("--browser", "msedge"))
            self.assertEqual(self.arguments("win32", edge, "C:/Users/ann/AppData/Local/Google/Chrome/Application/chrome.exe"), ())
            brave = Path("C:/Program Files/BraveSoftware/Brave-Browser/Application/brave.exe")
            self.assertEqual(self.arguments("win32", brave), ("--executable-path", str(brave)))
            self.assertIsNone(self.arguments("win32"))

    def test_linux_and_the_snap_of_ubuntu(self):
        chromium = Path("/usr/bin/chromium-browser")
        with mock.patch("shutil.which", lambda name: str(chromium) if name == chromium.name else None):
            self.assertEqual(self.arguments("linux", chromium), ("--executable-path", str(chromium)))
            self.assertIsNone(self.arguments("linux", chromium, "/snap/bin/chromium"), "a snap does not see Playwright's folders")
            self.assertEqual(self.arguments("linux", chromium, "/opt/google/chrome/chrome"), ())
            self.assertEqual(self.arguments("linux", chromium, "/opt/microsoft/msedge/msedge"), ("--browser", "msedge"))
        self.assertIsNone(self.arguments("linux"))


    def test_the_browser_of_an_earlier_run_is_told_from_the_persons_arguments(self):
        for named in ((), browsers.EDGE, browsers.OWN, ("--executable-path", "/usr/bin/chromium")):
            self.assertEqual(browsers.without_browser((*browsers.PACKAGE, *named)), browsers.PACKAGE)
        for own in (("--browser", "firefox"), ("--isolated",), ("--config", "/x.json")):
            self.assertEqual(browsers.without_browser((*browsers.PACKAGE, *own)), (*browsers.PACKAGE, *own))


@unittest.skipIf(os.name == "nt", "a simulated Linux machine")
class PlaywrightInstallTest(InstallerBase):
    def setUp(self):
        super().setUp()
        self.cache = self.test_home / ".cache" / "ms-playwright"

    def registered(self, name: str = "playwright") -> str:
        return self.runner.codex_servers[name]

    def downloads(self) -> list[list[str]]:
        return [command for command in self.runner.commands if "install-browser" in command]

    def download(self, revision: str):
        """The fake Playwright downloads its Chromium."""
        real = self.runner.run

        def run(argv, **options):
            if "install-browser" in argv:
                build = self.cache / f"chromium-{revision}"
                build.mkdir(parents=True, exist_ok=True)
                (build / "INSTALLATION_COMPLETE").touch()
            return real(argv, **options)
        return mock.patch.object(self.runner, "run", run)

    def test_without_a_browser_chromium_is_downloaded_once(self):
        with self.download("1"):
            installer = self.install(self.profile(["codex"], False))
            self.assertIn("скачан Chromium для playwright", installer.changes)
            self.assertTrue(self.registered().endswith("@playwright/mcp@latest --browser chromium"), self.registered())
            again = self.install(self.profile(["codex"], False))
            self.assertNotIn("скачан Chromium для playwright", again.changes)
        self.assertEqual(self.downloads()[-1], list(browsers.DOWNLOAD), "the libraries are asked for with the first browser only")

    def test_debian_gets_the_libraries_too_and_the_browser_alone_without_the_administrator(self):
        environment = self.environment()
        environment.tools |= {"apt-get": "/usr/bin/apt-get", "sudo": "/usr/bin/sudo"}
        with mock.patch.object(self, "environment", return_value=environment):
            self.install(self.profile(["codex"], False))
            self.assertEqual(self.downloads(), [list(browsers.LIBRARIES)])
            self.runner.fail_on = ("--with-deps",)
            self.assertEqual([w for w in self.install(self.profile(["codex"], False)).warnings if "playwright" in w], [])
            self.assertEqual(self.downloads()[-1], list(browsers.DOWNLOAD))
            # The browser is there, its libraries are not: the administrator is asked again until they are.
            program = self.cache / "chromium-1" / "chrome-linux" / "chrome"
            program.parent.mkdir(parents=True)
            program.touch()
            (self.cache / "chromium-1" / "INSTALLATION_COMPLETE").touch()
            probe = self.runner.probe
            for told, wanted in (("libnss3.so => not found", browsers.LIBRARIES), ("libnss3.so => /lib/libnss3.so", browsers.DOWNLOAD)):
                with mock.patch.object(self.runner, "probe", lambda argv, *rest, told=told, **options: subprocess.CompletedProcess(argv, 0, told, "")
                                       if argv == ["ldd", str(program)] else probe(argv, *rest, **options)):
                    self.install(self.profile(["codex"], False))
                self.assertEqual(self.downloads()[-1], list(wanted), told)

    def test_npx_is_started_by_its_path(self):
        """Windows finds no npx.cmd by the bare name."""
        environment = self.environment()
        environment.tools["npx"] = "C:/node/npx.cmd"
        with mock.patch.object(self, "environment", return_value=environment):
            self.install(self.profile(["codex"], False))
        self.assertEqual(self.downloads(), [["C:/node/npx.cmd", *browsers.DOWNLOAD[1:]]])

    def test_a_browser_of_the_machine_is_taken_and_a_later_chrome_replaces_it(self):
        with mock.patch.object(browsers, "browser_arguments", return_value=("--browser", "msedge")), \
                mock.patch("ml_setup.mcp.browser_arguments", return_value=("--browser", "msedge")), \
                mock.patch("ml_setup.installer.browser_arguments", return_value=("--browser", "msedge")):
            self.install(self.profile(["codex"], False))
        self.assertTrue(self.registered().endswith("--browser msedge"))
        with mock.patch("ml_setup.mcp.browser_arguments", return_value=()), mock.patch("ml_setup.installer.browser_arguments", return_value=()):
            self.install(self.profile(["codex"], False))
        self.assertTrue(self.registered().endswith("@playwright/mcp@latest"))
        self.assertEqual(self.downloads(), [])

    def test_a_failed_download_stops_nothing_and_is_told(self):
        self.runner.fail_on = ("install-browser",)
        installer = self.install(self.profile(["codex"], False))
        self.assertIn("playwright", self.runner.codex_servers)
        self.assertTrue(any("Браузер для playwright не готов" in warning and "simulated failure" in warning for warning in installer.warnings), installer.warnings)

    def test_a_failure_is_told_once_and_taken_back_by_a_retry(self):
        installer = self.install(self.profile(["codex"], False))
        for failures, told in ((1, 1), (1, 1), (0, 0)):
            self.runner.fail_on = ("install-browser",) if failures else None
            installer._step_mcp(self.profile(["codex"], False))
            self.assertEqual(len([warning for warning in installer.warnings if "Браузер для playwright" in warning]), told)

    def test_the_download_reads_no_settings_of_the_folder_the_setup_was_started_from(self):
        folders, real = [], self.runner.run

        def run(argv, **options):
            if "install-browser" in argv:
                folders.append(options.get("cwd"))
            return real(argv, **options)
        with mock.patch.object(self.runner, "run", run):
            self.install(self.profile(["codex"], False))
        self.assertEqual(folders, [self.layout.data_dir])
        self.assertTrue(self.layout.data_dir.is_dir())

    def test_a_playwright_of_the_person_needs_no_browser_of_ours(self):
        self.runner.codex_commands["playwright"] = "npx @playwright/mcp@latest --browser firefox"
        self.install(self.profile(["codex"], False), {})
        self.assertIn("firefox", self.registered())
        self.assertEqual(self.downloads(), [])

    def test_an_unticked_server_downloads_nothing(self):
        profile = self.profile(["codex"], False)
        profile.skipped_mcp = ["playwright"]
        self.install(profile)
        self.assertEqual(self.downloads(), [])

    def test_a_layers_own_playwright_is_left_alone(self):
        catalog = McpCatalog([{"name": "playwright", "command": ["npx", "mirror"], "choice": "offered"}])
        self.assertFalse(any(entry.get("browser") for entry in catalog.entries))


if __name__ == "__main__":
    unittest.main()
