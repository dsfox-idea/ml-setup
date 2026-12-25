"""Programs from the package manager of a Linux distribution, as root, through sudo, or not at all."""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from .detect import Environment
from .i18n import tr
from .prompter import Prompter
from .runner import CommandError, CommandRunner


class ToolchainError(RuntimeError):
    pass


@dataclass(frozen=True)
class Manager:
    install: tuple[str, ...]
    refresh: tuple[str, ...] = ()
    lists: str = ""  # the package lists are fetched only while this folder has none; "" - before the first install
    names: dict[str, str] = field(default_factory=dict)  # where they differ from COMMON
    # The program's own repository, for the distributions that do not have it: added when the install fails.
    repositories: dict[str, tuple[tuple[str, ...], ...]] = field(default_factory=dict)

    COMMON = {"curl": "curl ca-certificates", "bwrap": "bubblewrap", "node": "nodejs npm"}

    def packages(self, tool: str) -> list[str]:
        return self.names.get(tool, self.COMMON.get(tool, tool)).split()


MANAGERS = {
    "apt-get": Manager(("apt-get", "install", "-y"), ("apt-get", "update")),
    # RHEL and its clones have no gh: https://github.com/cli/cli/blob/trunk/docs/install_linux.md
    "dnf": Manager(("dnf", "install", "-y"), repositories={"gh": (
        ("dnf", "install", "-y", "dnf-command(config-manager)"),
        ("dnf", "config-manager", "--add-repo", "https://cli.github.com/packages/rpm/gh-cli.repo"))}),
    # `pacman -Sy <package>` next to an older system is a partial upgrade, which Arch does not support.
    "pacman": Manager(("pacman", "-S", "--needed", "--noconfirm"), ("pacman", "-Sy"), "/var/lib/pacman/sync", {"gh": "github-cli"}),
    "zypper": Manager(("zypper", "--non-interactive", "install")),
    "apk": Manager(("apk", "add"), ("apk", "update"), names={"gh": "github-cli"}),
}


class LinuxPackages:
    def __init__(self, environment: Environment, runner: CommandRunner, prompter: Prompter):
        self.environment, self.runner, self.prompter = environment, runner, prompter
        self.refreshed = False

    @property
    def manager(self) -> str | None:
        return next((name for name in MANAGERS if self.environment.has(name)), None)

    @staticmethod
    def is_root() -> bool:
        return getattr(os, "geteuid", lambda: 1)() == 0

    @property
    def allowed(self) -> bool:
        return self.is_root() or self.environment.has("sudo")

    def as_root(self, argv: list[str]) -> list[str]:
        """The command with the rights it needs; without root and sudo the error names it for an administrator."""
        if self.is_root():
            return argv
        if self.environment.has("sudo"):
            return ["sudo", *argv]
        raise self.refusal(" ".join(argv))

    @staticmethod
    def refusal(command: str) -> ToolchainError:
        return ToolchainError(tr("нужны права администратора, а sudo нет. Попроси администратора выполнить: {command} "
                                "- и запусти setup еще раз", command=command))

    def install(self, *tools: str) -> None:
        if self.manager is None:
            raise ToolchainError(tr("не умею ставить {tool} на этом Linux: нет ни одного из {managers}. Поставь его сам и запусти setup еще раз",
                                    tool=", ".join(tools), managers=", ".join(MANAGERS)))
        manager = MANAGERS[self.manager]
        install = [*manager.install, *(name for tool in tools for name in manager.packages(tool))]
        refresh = manager.refresh and not self.refreshed and not (manager.lists and any(Path(manager.lists).glob("*.db")))
        # Fedora has every program itself: a failure there is the network or a password.
        repository = [] if Path("/etc/fedora-release").exists() else [step for tool in tools for step in manager.repositories.get(tool, ())]
        if not self.allowed:
            steps = [*([manager.refresh] if refresh else []), *repository, install]
            raise self.refusal(" && ".join(shlex.join(step) for step in steps))
        command = self.as_root(install)
        if refresh:
            self.runner.run(self.as_root(list(manager.refresh)), interactive=True)
        self.refreshed = True
        try:
            self.runner.run(command, interactive=True)
        except CommandError:
            if not repository:
                raise
            self.prompter.show(tr("{tool} нет в этом дистрибутиве, подключаю репозиторий самой программы…", tool=", ".join(tools)))
            for step in repository:
                self.runner.run(self.as_root(list(step)), interactive=True)
            self.runner.run(command, interactive=True)
