"""The browser the playwright MCP server drives. By itself it takes Chrome only, so on a machine without one no page opened;
the setup names another browser built on Chromium, or has Playwright download its own."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .oslayout import OsLayout

PACKAGE = ("npx", "-y", "@playwright/mcp@latest")
DOWNLOAD = (*PACKAGE, "install-browser", "chrome-for-testing")
OWN = ("--browser", "chromium")  # what DOWNLOAD brings
LIBRARIES = (*PACKAGE, "install-browser", "--with-deps", "chrome-for-testing")
# Browsers built on Chromium, in the order they are taken: (macOS application, Windows folder and program, Linux programs).
# Chrome and Edge are looked for where Playwright itself looks.
OTHERS = (("Chromium", "Chromium/Application/chrome.exe", ("chromium", "chromium-browser")),
          ("Brave Browser", "BraveSoftware/Brave-Browser/Application/brave.exe", ("brave-browser",)),
          ("Vivaldi", "Vivaldi/Application/vivaldi.exe", ("vivaldi", "vivaldi-stable")))


def present(path: Path) -> bool:
    return path.is_file()


def _application(name: str) -> Path:
    return Path("/Applications") / f"{name}.app" / "Contents" / "MacOS" / name


def _windows(program: str) -> list[Path]:
    return [Path(folder) / program for name in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)") if (folder := os.environ.get(name))]


def _linux(name: str) -> Path | None:
    """Not the snap of Ubuntu: it sees neither /tmp nor the hidden folders where Playwright keeps its profiles."""
    found = shutil.which(name)
    return Path(found) if found and not (name.startswith("chromium") and present(Path("/snap/bin/chromium"))) else None


def browser_arguments(layout: OsLayout) -> tuple[str, ...] | None:
    """What the server is started with to find a browser of this machine; None: there is none."""
    if layout.is_macos:
        chrome, edge = [_application("Google Chrome")], [_application("Microsoft Edge")]
        others = [_application(name) for name, _windows_program, _programs in OTHERS]
    elif layout.is_windows:
        chrome, edge = _windows("Google/Chrome/Application/chrome.exe"), _windows("Microsoft/Edge/Application/msedge.exe")
        others = [path for _name, program, _programs in OTHERS for path in _windows(program)]
    else:
        chrome, edge = [Path("/opt/google/chrome/chrome")], [Path("/opt/microsoft/msedge/msedge")]
        others = [path for _name, _program, programs in OTHERS for name in programs if (path := _linux(name))]
    if any(map(present, chrome)):
        return ()
    if any(map(present, edge)):
        return ("--browser", "msedge")
    other = next(filter(present, others), None)
    return ("--executable-path", str(other)) if other else None


def downloaded(layout: OsLayout) -> set[str]:
    """The builds of Chromium Playwright has downloaded."""
    folder = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if not folder:
        cache = (layout.home / "Library" / "Caches" if layout.is_macos
                 else Path(os.environ.get("LOCALAPPDATA") or layout.home / "AppData" / "Local") if layout.is_windows
                 else Path(os.environ.get("XDG_CACHE_HOME") or layout.home / ".cache"))
        folder = cache / "ms-playwright"
    return {path.parent.name for path in Path(folder).glob("chromium-*/INSTALLATION_COMPLETE")}
