"""Programs from the package manager of a Linux distribution, as root, through sudo, or not at all."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .detect import Environment
from .i18n import tr
from .runner import CommandRunner


class ToolchainError(RuntimeError):
    pass


@dataclass(frozen=True)
class Manager:
    install: tuple[str, ...]
    refresh: tuple[str, ...] = ()
    lists: str = ""  # the package lists are fetched only while this folder has none; "" - before the first install
    names: dict[str, str] = field(default_factory=dict)  # where they differ from COMMON

    COMMON = {"curl": "curl ca-certificates", "bwrap": "bubblewrap", "node": "nodejs npm"}

    def packages(self, tool: str) -> list[str]:
        return self.names.get(tool, self.COMMON.get(tool, tool)).split()


MANAGERS = {
    "apt-get": Manager(("apt-get", "install", "-y"), ("apt-get", "update")),
    "dnf": Manager(("dnf", "install", "-y")),
    # `pacman -Sy <package>` next to an older system is a partial upgrade, which Arch does not support.
    "pacman": Manager(("pacman", "-S", "--needed", "--noconfirm"), ("pacman", "-Sy"), "/var/lib/pacman/sync", {"gh": "github-cli"}),
    "zypper": Manager(("zypper", "--non-interactive", "install")),
    "apk": Manager(("apk", "add"), ("apk", "update"), names={"gh": "github-cli"}),
}


class LinuxPackages:
    def __init__(self, environment: Environment, runner: CommandRunner):
        self.environment, self.runner = environment, runner
        self.refreshed = False

    @property
    def manager(self) -> str | None:
        return next((name for name in MANAGERS if self.environment.has(name)), None)

    @staticmethod
    def is_root() -> bool:
        return getattr(os, "geteuid", lambda: 1)() == 0

    def as_root(self, argv: list[str]) -> list[str]:
        """The command with the rights it needs; without root and sudo the error names it for an administrator."""
        if self.is_root():
            return argv
        if self.environment.has("sudo"):
            return ["sudo", *argv]
        raise ToolchainError(tr("нужны права администратора, а sudo нет. Попроси администратора выполнить: {command} "
                                "- и запусти setup еще раз", command=" ".join(argv)))

    def install(self, *tools: str) -> None:
        if self.manager is None:
            raise ToolchainError(tr("не умею ставить {tool} на этом Linux: нет ни одного из {managers}. Поставь его сам и запусти setup еще раз",
                                    tool=", ".join(tools), managers=", ".join(MANAGERS)))
        manager = MANAGERS[self.manager]
        command = self.as_root([*manager.install, *(name for tool in tools for name in manager.packages(tool))])
        if manager.refresh and not self.refreshed and not (manager.lists and any(Path(manager.lists).glob("*.db"))):
            self.runner.run(self.as_root(list(manager.refresh)), interactive=True)
        self.refreshed = True
        self.runner.run(command, interactive=True)
