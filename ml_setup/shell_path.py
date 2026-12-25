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
OWN = (*AGENTS, "statem")


class ShellPath:
    def __init__(self, environment: Environment, runner: CommandRunner, ledger: Ledger, journal: Journal):
        self.environment, self.runner, self.ledger, self.journal = environment, runner, ledger, journal
        self.layout = environment.layout
        self.changes: list[Change] = []
        self.warnings: list[str] = []
        self._told: set[str] = set()  # programs the person already has a line for
        self._planned = False
        self.lost: list[tuple[list[str], str]] = []  # programs a new terminal misses, with the line to paste ("": the setup adds it)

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
        found = {}
        for name in programs:
            path = Path(self.environment.tools.get(name, ""))
            if path.is_absolute():
                found[name] = path
            elif name in OWN:  # the setup's wrapper, or an agent a dry run only plans: their installers use this folder
                found[name] = self.layout.bin_dir / name
        if self.layout.is_windows:
            return self._windows(found)
        for path, record in self.ledger.shell_profiles.items():
            # A run killed right after the write did not get to say so.
            record["written"] = record["written"] or self._has_block(Path(path))
        name = Path(self.shell).name
        unknown = tr("не удалось спросить оболочку {shell}, профиль не тронут", shell=name)
        starts = self._starts(name)
        said = [] if starts else [unknown]
        for flags in starts:
            answer = self._ask(found, flags)
            if answer is None:
                log.info("the shell %s did not say what it finds", self.shell)
                said.append(unknown)
            else:
                missing = [program for program in answer[0] if program not in self._told]
                if missing:
                    said.append(self._add(missing, found, self._profile(name, flags, answer[1]), flags))
        return next((text for text in said if text), tr("новый терминал находит все"))

    @staticmethod
    def _has_block(profile: Path) -> bool:
        try:
            return BLOCK.search(profile.read_bytes()) is not None
        except OSError:
            return False

    def _add(self, missing: list[str], found: dict[str, Path], profile: Path, flags: str) -> str:
        # A folder of a project (direnv, node_modules/.bin) the wizard was started with must not stay on PATH for good.
        installers = {*installer_folders(self.layout), *(Path(brew).parent for brew in [self.environment.tools.get("brew")] if brew)}
        foreign = [program for program in missing if found[program].parent not in installers]
        name = Path(self.shell).name
        if foreign:
            lost = foreign
            if self.layout.is_linux and name in ("bash", "zsh"):
                # Enough that one start finds it: a login profile gives its PATH to every window of the session.
                other = self._ask({program: found[program] for program in foreign}, "ic" if flags == "lic" else "lic")
                lost = other[0] if other else foreign
            if lost:
                self._by_hand(lost, self._folders(lost, found), profile, tr("эту папку выбирал не сетап"))
            missing = [program for program in missing if program not in foreign]
            if not missing:
                return tr("профиль не тронут") if lost else ""
        folders = self._folders(missing, found)
        record = self.ledger.shell_profiles.get(str(profile))
        try:
            before = profile.read_bytes() if profile.is_file() else b""
            block = BLOCK.search(before)
            if record and record["written"] and not block:
                raise OSError(tr("блок ml-setup из этого файла удален, сетап его не возвращает"))
            lines = [line for line in self._lines(folders, profile) if not block or line.encode() not in block.group()]
            if not lines:
                raise OSError(tr("блок ml-setup в этом файле есть, но не действует"))
            if self.journal.dry_run and flags == "lic" and self._planned and re.search(rb"^[^#\n]*\.bashrc", before, re.M):
                return ""  # the real run asks this shell after .bashrc has the block
            self._write(profile, before, block, lines, folders, record)
        except OSError as error:
            self._by_hand(missing, folders, profile, str(error))
            return tr("профиль не тронут")
        self._planned = True
        self.lost.append((missing, ""))
        self.changes.append(Change(ChangeKind.UPDATED if block else ChangeKind.ADDED,
                                   tr("PATH для новых терминалов: {path}", path=profile)))
        again = None if self.journal.dry_run else self._ask({program: found[program] for program in missing}, flags)
        if again is not None and again[0]:
            self._by_hand(again[0], folders, profile, tr("блок ml-setup в этом файле есть, но не действует"))
        return ""

    def remove(self) -> None:
        """Takes the setup's lines out: a profile nobody else changed is what it was before, byte for byte."""
        for name, record in list(self.ledger.shell_profiles.items()):
            path = Path(name)
            try:
                before = path.read_bytes() if path.is_file() else b""
                block = BLOCK.search(before)
                if block is not None:
                    inner = block.group()
                    for line in self._lines(record["folders"], path):
                        inner = inner.replace(line.encode() + b"\n", b"")
                    start = block.start()
                    if inner.split() != f"{START} {END}".encode().split():
                        after = before[:start] + inner + before[block.end():]  # lines of another machine (shared dotfiles)
                    else:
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

    def _write(self, profile: Path, before: bytes, block: re.Match | None, lines: list[str], folders: list[str],
               record: dict | None) -> None:
        added = "".join(line + "\n" for line in lines).encode()
        newline = block is None and bool(before) and not before.endswith(b"\n")
        if block:
            end = block.start() + block.group().index(END.encode())
            after = before[:end] + added + before[end:]
        else:
            after = before + (b"\n" if newline else b"") + START.encode() + b"\n" + added + END.encode() + b"\n"
        entry = {"folders": folders, "created": not os.path.lexists(profile), "written": False, "newline": newline}
        if record:
            entry["folders"] = list(dict.fromkeys([*record["folders"], *folders]))
            if block:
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

    @staticmethod
    def _lines(folders: list[str], profile: Path) -> list[str]:
        if profile.suffix == ".fish":
            quoted = ["'" + folder.replace("\\", "\\\\").replace("'", "\\'") + "'" for folder in folders]
            return [f"contains -- {folder} $PATH; or set -gx PATH $PATH {folder}" for folder in quoted]
        return [f'case ":$PATH:" in *:{shlex.quote(folder)}:*) ;; *) export PATH="$PATH":{shlex.quote(folder)} ;; esac' for folder in folders]

    def _by_hand(self, missing: list[str], folders: list[str], profile: Path, reason: str) -> None:
        self._told.update(missing)
        self.lost.append((missing, "; ".join(self._lines(folders, profile))))
        self.warnings.append(tr("Новый терминал не найдет {programs} ({path}: {reason}). Добавь в профиль оболочки сам: {line}",
                                programs=", ".join(missing), path=profile, reason=reason, line="; ".join(self._lines(folders, profile))))

    def _starts(self, name: str) -> list[str]:
        """The flags of each way a terminal starts this shell; none for a shell the setup cannot ask."""
        if name in POSIX_SHELLS:
            return ["lc"]
        if name == "fish":  # it refuses -i without a terminal and reads its files either way
            return ["c"]
        if name not in ("zsh", "bash"):
            return []
        if self.layout.is_macos:  # Terminal and iTerm start login shells
            return ["lic"]
        # A window and a container start bash without a login, SSH and a console with one, and it reads other files then.
        return ["ic", "lic"] if name == "bash" else ["ic"]

    def _ask(self, found: dict[str, Path], flags: str) -> tuple[list[str], str] | None:
        """The programs a new terminal does not find and the shell's own folder; None when the shell does not answer."""
        folder = {"zsh": "$ZDOTDIR", "fish": "$__fish_config_dir"}.get(Path(self.shell).name, "")
        script = "; ".join(["echo", *(f"command -v {program} >/dev/null 2>&1 && echo {MARK}has:{program}" for program in found),
                            f'echo "{MARK}path:$PATH"', f'echo "{MARK}folder:{folder}"'])
        environment = {"HOME": str(self.layout.home), "SHELL": self.shell, "TERM": "dumb", "DISABLE_AUTO_UPDATE": "true",
                       "PATH": MACOS_PATH if self.layout.is_macos else LINUX_PATH,
                       **{key: os.environ[key] for key in ("USER", "LOGNAME", "LANG", "XDG_CONFIG_HOME", "ZDOTDIR") if key in os.environ}}
        result = self.runner.probe([self.shell, f"-{flags}", script], timeout=20, shell_env=environment)
        answers = re.findall(rf"^{MARK}(\w+):(.*)$", result.stdout, re.M) if result else []
        if not answers or answers[-1][0] != "folder":
            return None  # a profile that starts another program or stops: nothing is known
        if answers[-1][1] and not Path(answers[-1][1]).is_absolute():
            return None  # ZDOTDIR=.zsh: another place in every folder
        has = {value for key, value in answers if key == "has"}
        path = next((value.split(":") for key, value in answers if key == "path"), [])
        # Planned by a dry run and not there yet: found when its folder is on PATH.
        has |= {program for program, place in found.items() if not place.exists() and str(place.parent) in path}
        return [program for program in found if program not in has], answers[-1][1]

    def _profile(self, name: str, flags: str, folder: str) -> Path:
        home = self.layout.home
        if name == "zsh":
            return Path(folder or home) / ".zshrc"
        if name == "fish":
            return Path(folder or home / ".config" / "fish") / "conf.d" / "ml-setup.fish"
        if name == "bash" and flags == "ic":
            return home / ".bashrc"
        if name == "bash":  # a login bash reads the first of these only
            candidates = [home / file for file in (".bash_profile", ".bash_login", ".profile")]
            return next((path for path in candidates if path.is_file()), candidates[0 if self.layout.is_macos else -1])
        return home / ".profile"

    def _windows(self, found: dict[str, Path]) -> str:
        known = {os.path.normcase(os.path.normpath(folder)) for folder in registry_path()}
        folders = list(dict.fromkeys(str(path.parent) for path in found.values()
                                     if os.path.normcase(os.path.normpath(path.parent)) not in known))
        if not known or not folders:
            return tr("новый терминал находит все")
        added = re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", ";".join(folders))  # PowerShell ends a string at each of them
        line = f"[Environment]::SetEnvironmentVariable('Path', [Environment]::GetEnvironmentVariable('Path', 'User') + ';{added}', 'User')"
        self.lost.append((sorted(tool for tool, path in found.items() if str(path.parent) in folders), line))
        self.warnings.append(tr("Новый терминал не найдет программы из {folders}. Добавь папку в PATH командой PowerShell: {line}",
                                folders=", ".join(folders), line=line))
        return tr("реестр не тронут")
