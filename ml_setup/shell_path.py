"""Whether a new terminal finds the programs the setup uses, and the line of the shell profile that makes it so.

The person's shell is asked, not its files: a program found through nvm, an alias or a system profile needs nothing.
The folders go to the end of PATH, so they hide nothing the person has. The block is on record in the ledger before
it is written; one the person deleted is not put back.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
from pathlib import Path

from .changes import Change, ChangeKind
from .detect import Environment, installer_folders, registry_path
from .i18n import tr
from .ledger import Journal, Ledger
from .profile import AGENTS
from .runner import CommandRunner

log = logging.getLogger("ml_setup")

START, END = "# >>> ml-setup >>>", "# <<< ml-setup <<<"
BLOCK = re.compile(re.escape(START.encode()) + rb".*?" + re.escape(END.encode()) + rb"\n?", re.S)
LINUX_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
MACOS_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
POSIX_SHELLS = ("sh", "dash", "ash", "ksh", "mksh")
MARK = "ml-setup:"


class ShellPath:
    def __init__(self, environment: Environment, runner: CommandRunner, ledger: Ledger, journal: Journal):
        self.environment, self.runner, self.ledger, self.journal = environment, runner, ledger, journal
        self.layout = environment.layout
        self.changes: list[Change] = []
        self.warnings: list[str] = []

    @property
    def shell(self) -> str:
        """The login shell. A container started without a login has no SHELL."""
        if os.environ.get("SHELL"):
            return os.environ["SHELL"]
        import pwd  # noqa: PLC0415 - not on Windows

        try:
            return pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
        except KeyError:
            return "/bin/sh"

    def apply(self, programs: list[str]) -> str:
        """Makes a new terminal find `programs`; returns what the step's line says when nothing changed."""
        tools = {name: Path(self.environment.tools[name]) for name in programs if name in self.environment.tools}
        # An agent a dry run only plans to install has no path yet: their installers use this folder.
        found = {name: path if path.is_absolute() else self.layout.bin_dir / name for name, path in tools.items()
                 if path.is_absolute() or name in AGENTS}
        if self.layout.is_windows:
            return self._windows(found)
        answer = self._ask(found)
        name = Path(self.shell).name
        if answer is None:
            log.info("the shell %s did not say what it finds", self.shell)
            return tr("не удалось спросить оболочку {shell}, профиль не тронут", shell=name)
        missing, profile = answer
        record = self.ledger.shell_profiles.get(str(profile))
        try:
            before = profile.read_bytes() if profile.is_file() else b""
        except OSError as error:
            if missing:
                self._by_hand(missing, self._folders(missing, found), profile, str(error))
            return tr("профиль не тронут")
        present = BLOCK.search(before) is not None
        if record and present:
            record["written"] = True  # a run killed right after the write did not get to say so
        if not missing:
            return tr("новый терминал находит все")
        # A folder of a project (direnv, node_modules/.bin) the wizard was started with must not stay on PATH for good.
        installers = {*installer_folders(self.layout), *(Path(brew).parent for brew in [self.environment.tools.get("brew")] if brew)}
        foreign = [program for program in missing if found[program].parent not in installers]
        if foreign:
            self._by_hand(foreign, self._folders(foreign, found), profile, tr("эту папку выбирал не сетап"))
            missing = [program for program in missing if program not in foreign]
            if not missing:
                return tr("профиль не тронут")
        folders = self._folders(missing, found)
        if record and record["written"] and not present:
            self._by_hand(missing, folders, profile, tr("блок ml-setup из этого файла удален, сетап его не возвращает"))
            return tr("профиль не тронут")
        known = record["folders"] if record else []
        if present and set(folders) <= set(known):
            self._by_hand(missing, folders, profile, tr("блок ml-setup в этом файле есть, но не действует"))
            return tr("профиль не тронут")
        try:
            self._write(profile, before, [*known, *(folder for folder in folders if folder not in known)], record)
        except OSError as error:
            self._by_hand(missing, folders, profile, str(error))
            return tr("профиль не тронут")
        self.changes.append(Change(ChangeKind.UPDATED if present else ChangeKind.ADDED,
                                   tr("PATH для новых терминалов: {path}", path=profile)))
        if not self.runner.dry_run:
            again = self._ask({program: found[program] for program in missing})
            if again is not None and again[0]:
                self._by_hand(again[0], folders, profile, tr("блок ml-setup в этом файле есть, но не действует"))
        return ""

    def remove(self) -> None:
        """Takes the blocks out: a profile nobody else changed is what it was before, byte for byte."""
        for name, record in list(self.ledger.shell_profiles.items()):
            path = Path(name)
            try:
                before = path.read_bytes() if path.is_file() else b""
                block = BLOCK.search(before)
                if block is not None:
                    start = block.start()
                    if record["newline"] and block.end() == len(before) and before[:start].endswith(b"\n"):
                        start -= 1
                    after = before[:start] + before[block.end():]
                    if record["created"] and not after:
                        self.journal.remove(path)
                    else:
                        self.journal.write_bytes(path, after)
                    self.changes.append(Change(ChangeKind.REMOVED, tr("блок PATH убран из {path}", path=path)))
            except OSError as error:
                self.warnings.append(tr("Блок ml-setup не убран из {path}: {error}. Удали его сам", path=path, error=error))
                continue
            del self.ledger.shell_profiles[name]

    @staticmethod
    def _folders(programs: list[str], found: dict[str, Path]) -> list[str]:
        return list(dict.fromkeys(str(found[program].parent) for program in programs))

    def _write(self, profile: Path, before: bytes, folders: list[str], record: dict | None) -> None:
        block = f"{START}\n{self._line(folders)}\n{END}\n".encode()
        present = BLOCK.search(before)
        if present:
            after = before[:present.start()] + block + before[present.end():]
        else:
            after = before + (b"\n" if before and not before.endswith(b"\n") else b"") + block
        entry = {"folders": folders, "created": not os.path.lexists(profile), "written": False,
                 "newline": not present and bool(before) and not before.endswith(b"\n")}
        if present and record:
            entry.update(created=record["created"], newline=record["newline"])
        self.ledger.shell_profiles[str(profile)] = entry
        self.journal.save()
        try:
            self.journal.write_bytes(profile, after)
        except OSError:
            if record:
                self.ledger.shell_profiles[str(profile)] = record
            else:
                del self.ledger.shell_profiles[str(profile)]
            raise
        entry["written"] = True

    def _line(self, folders: list[str]) -> str:
        if Path(self.shell).name == "fish":
            quoted = ["'" + folder.replace("\\", "\\\\").replace("'", "\\'") + "'" for folder in folders]
            return "\n".join(f"contains -- {folder} $PATH; or set -gx PATH $PATH {folder}" for folder in quoted)
        return "\n".join(f'case ":$PATH:" in *:{shlex.quote(folder)}:*) ;; *) export PATH="$PATH":{shlex.quote(folder)} ;; esac'
                         for folder in folders)

    def _by_hand(self, missing: list[str], folders: list[str], profile: Path, reason: str) -> None:
        self.warnings.append(tr("Новый терминал не найдет {programs} ({path}: {reason}). Добавь в профиль оболочки сам: {line}",
                                programs=", ".join(missing), path=profile, reason=reason, line=self._line(folders).replace("\n", "; ")))

    def _ask(self, found: dict[str, Path]) -> tuple[list[str], Path] | None:
        """The programs a new terminal does not find and the profile it reads; None when the shell does not answer."""
        name = Path(self.shell).name
        folder = {"zsh": "$ZDOTDIR", "fish": "$__fish_config_dir"}.get(name, "")
        # Interactive, as a terminal starts it; fish refuses that without a terminal and reads its files either way.
        flags = "c" if name == "fish" else "ic"
        if name in POSIX_SHELLS:
            flags = "lc"
        elif name not in ("zsh", "bash", "fish"):
            return None
        elif self.layout.is_macos:
            flags = "l" + flags  # Terminal and iTerm start login shells
        script = "; ".join(["echo", *(f"command -v {program} >/dev/null 2>&1 && echo {MARK}has:{program}" for program in found),
                            f'echo "{MARK}path:$PATH"', f'echo "{MARK}folder:{folder}"'])
        environment = {"HOME": str(self.layout.home), "SHELL": self.shell, "TERM": "dumb", "DISABLE_AUTO_UPDATE": "true",
                       "PATH": MACOS_PATH if self.layout.is_macos else LINUX_PATH,
                       **{key: os.environ[key] for key in ("USER", "LOGNAME", "LANG", "XDG_CONFIG_HOME") if key in os.environ}}
        result = self.runner.probe([self.shell, f"-{flags}", script], timeout=20, shell_env=environment)
        answers = re.findall(rf"^{MARK}(\w+):(.*)$", result.stdout, re.M) if result else []
        if not answers or answers[-1][0] != "folder":
            return None  # a profile that starts another program or stops: nothing is known
        if answers[-1][1] and not Path(answers[-1][1]).is_absolute():
            return None  # ZDOTDIR=.zsh: another place in every folder
        has = {value for key, value in answers if key == "has"}
        path = next((value.split(":") for key, value in answers if key == "path"), [])
        # Planned by a dry run and not there yet: found when its folder is on PATH.
        has |= {program for program, place in found.items() if not Path(self.environment.tools[program]).is_absolute()
                and str(place.parent) in path}
        return [program for program in found if program not in has], self._profile(name, answers[-1][1])

    def _profile(self, name: str, folder: str) -> Path:
        home = self.layout.home
        if name == "zsh":
            return Path(folder or home) / ".zshrc"
        if name == "fish":
            return Path(folder or home / ".config" / "fish") / "conf.d" / "ml-setup.fish"
        if name == "bash" and not self.layout.is_macos:
            return home / ".bashrc"
        if name == "bash":  # a login bash reads the first of these only
            candidates = [home / file for file in (".bash_profile", ".bash_login", ".profile")]
            return next((path for path in candidates if path.is_file()), candidates[0])
        return home / ".profile"

    def _windows(self, found: dict[str, Path]) -> str:
        known = {os.path.normcase(os.path.normpath(folder)) for folder in registry_path()}
        folders = list(dict.fromkeys(str(path.parent) for path in found.values()
                                     if os.path.normcase(os.path.normpath(path.parent)) not in known))
        if not known or not folders:
            return tr("новый терминал находит все")
        added = re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", ";".join(folders))  # PowerShell ends a string at each of them
        self.warnings.append(tr("Новый терминал не найдет программы из {folders}. Добавь папку в PATH командой PowerShell: {line}",
                                folders=", ".join(folders),
                                line=f"[Environment]::SetEnvironmentVariable('Path', [Environment]::GetEnvironmentVariable('Path', 'User') + ';{added}', 'User')"))
        return tr("реестр не тронут")
