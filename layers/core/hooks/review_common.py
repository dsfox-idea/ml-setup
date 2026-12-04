"""Shared parts of the review gates: what is being published, its diff, and the reviewers.

Used by codex_publish_gate.py (Codex before a PR is published) and review_evidence.py (review evidence
before a push: a headless Claude, or Codex when Claude Code is not installed). The core knows git and gh; a workplace layer adds other version control systems
through an optional `vcs_workplace.py` beside this file (see VcsRegistry).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import hashlib
from dataclasses import dataclass
from pathlib import Path

from hook_config import HookConfig

HOOKS = Path(__file__).resolve().parent
SCHEMA = HOOKS / "codex_review_schema.json"
CHECKLIST = HOOKS / "review_checklist.md"
MAX_PATCH_CHARS = 400_000
DOC_SUFFIXES = {".md", ".markdown", ".rst", ".adoc"}
BLOCKING = {"P0", "P1"}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
HEADER = re.compile(r'^diff --git (?:"a/.+?"|a/\S+) (?:"b/(?P<quoted>.+?)"|b/(?P<plain>\S+))\s*$')


def windows_drive_path(text: str) -> str:
    """Git Bash spells C:\\x as /c/x; on Windows that spelling becomes C:/x so pathlib sees an absolute path."""
    if os.name == "nt":
        normalized = text.replace("\\", "/")
        drive = re.match(r"^/([A-Za-z])(/|$)", normalized)
        if drive:
            return f"{drive.group(1)}:/{normalized[drive.end():]}"
    return text


def run_tree(command: list[str], input_text: str, timeout: int, env: dict[str, str] | None = None,
             cwd: Path | None = None) -> subprocess.CompletedProcess:
    """subprocess.run that ends the whole process tree on a timeout. npm installs start the real program as a
    grandchild (a .cmd shim on Windows, a node wrapper elsewhere); killing only the child leaves the grandchild
    holding the pipes, and run() would wait for it. The child gets its own process group (POSIX) to kill at once."""
    import signal
    import threading

    posix = os.name != "nt"
    previous: dict[int, object] = {}
    deferred: list[int] = []
    process: subprocess.Popen | None = None

    def interruption(signum: int) -> BaseException:
        return KeyboardInterrupt() if signum == signal.SIGINT else SystemExit(128 + signum)

    try:
        # SIGTERM and SIGHUP (a host ending the hook) would end Python without the cleanup below: for the time of the
        # run they become an exception. Only default handlers are replaced (nohup's ignored SIGHUP stays ignored),
        # before the child starts, and only from the main thread, the one place handlers can be set. A signal that
        # arrives while Popen is still starting the child is held until the child is known, so it can be killed.
        if posix and threading.current_thread() is threading.main_thread():
            def stop(signum, _frame):
                if process is None:
                    deferred.append(signum)
                    return
                raise interruption(signum)

            defaults = {signal.SIGINT: signal.default_int_handler, signal.SIGTERM: signal.SIG_DFL,
                        signal.SIGHUP: signal.SIG_DFL}
            for signum, default in defaults.items():
                if signal.getsignal(signum) is default:
                    previous[signum] = signal.signal(signum, stop)
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, env=env, cwd=cwd, start_new_session=posix)
        if deferred:
            stop(deferred[0], None)
        stdout, stderr = process.communicate(input_text, timeout=timeout)
    except BaseException as error:
        # A timeout, Ctrl+C, SIGTERM or any other interruption: the reviewer is in its own group and would outlive us.
        # A repeated signal must not cut the cleanup short; a process that left the group may keep the pipes open, so
        # the final drain is bounded.
        for signum in previous:
            signal.signal(signum, signal.SIG_IGN)
        if process is not None:
            if posix:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if process is None and deferred:
            raise interruption(deferred[0]) from error
        raise
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def run(args: list[str], cwd: Path, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout)


class ShellCommand:
    """Simple commands of a shell command line, with quotes, newlines and here-documents respected.

    Text inside quotes or a here-document (a commit message that mentions `git push`) is never a command.
    An unparsable line falls back to a plain split on separators.
    """

    PUNCTUATION = "();<>|&\n"
    HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*\n)(?:.*?\n)?[ \t]*\2[ \t]*(?=\n|$)", re.DOTALL)

    @classmethod
    def is_separator(cls, token: str) -> bool:
        """shlex joins adjacent operators (`;\\n`, `)\\n\\n`); redirections such as `>&` are not separators."""
        if not token or any(char not in cls.PUNCTUATION for char in token):
            return False
        return any(char in ";|\n()" for char in token) or token in ("&", "&&")

    REDIRECTION = re.compile(r"(?:(?<![^\s;&|()])\d+)?(?:&>>|&>|>>|>&|<&|>\||<>|<<<|>|<)[ \t]*"
                             r"(?:'[^']*'|\"[^\"]*\"|[^\s;&|()<>'\"])+")

    def __init__(self, text: str):
        joined = self.without_line_continuations(text)
        self.text = self.without_redirections(self.without_comments(self.HEREDOC.sub(lambda match: match.group(3), joined)))

    @classmethod
    def without_line_continuations(cls, text: str) -> str:
        """`\\` + newline outside single quotes joins two lines into one command, as the shell does."""
        cut = [index for index, char, single, _double in cls.scan(text)
               if char == "\\" and not single and text[index + 1:index + 2] == "\n"]
        for index in reversed(cut):
            text = text[:index] + text[index + 2:]
        return text

    @classmethod
    def without_redirections(cls, text: str) -> str:
        """The line without redirections (`2>&1`, `> log`, `&>/dev/null`, `<<< "x"`) outside quotes: their operands
        are not arguments of the command, and `git push 2>&1` must not read as remote `2`, refspec `1`."""
        quoted = {index for index, _char, single, double in cls.scan(text) if single or double}
        # An operand with a command substitution keeps it: the command inside still runs and must be seen.
        cut = [match.span() for match in cls.REDIRECTION.finditer(text)
               if match.start() not in quoted and "$(" not in match.group() and "`" not in match.group()]
        for start, end in reversed(cut):
            text = text[:start] + " " + text[end:]
        return text

    @staticmethod
    def scan(text: str):
        """(position, character, inside single quotes, inside double quotes) for each character the shell reads;
        the character after a backslash outside single quotes is skipped."""
        index, single, double = 0, False, False
        while index < len(text):
            char = text[index]
            yield index, char, single, double
            if single:
                single = char != "'"
            elif char == "\\":
                index += 1
            elif char == "'" and not double:
                single = True
            elif char == '"':
                double = not double
            index += 1

    @classmethod
    def without_comments(cls, text: str) -> str:
        """The line without `# ...` comments: a # that starts a word outside quotes, up to the end of the line."""
        cut: list[tuple[int, int]] = []
        skip_to = -1
        for index, char, single, double in cls.scan(text):
            if index < skip_to or single or double or char != "#":
                continue
            if index == 0 or text[index - 1] in " \t\n;&|()":
                end = text.find("\n", index)
                skip_to = len(text) if end < 0 else end
                cut.append((index, skip_to))
        for start, end in reversed(cut):
            text = text[:start] + text[end:]
        return text

    def commands(self) -> list[list[str]]:
        return [words for words, _scope in self._scoped()]

    def _scoped(self) -> list[tuple[list[str], tuple[int, ...]]]:
        """Commands with their subshell scope: the ids of the `(` groups still open around them."""
        try:
            tokens = self._tokens()
        except ValueError:
            return [(segment.split(), ()) for segment in re.split(r"&&|\|\||;|\||\n", self.text) if segment.strip()]
        commands: list[tuple[list[str], tuple[int, ...]]] = []
        current: list[str] = []
        scope: list[int] = []
        opened = 0
        for token in tokens:
            if not self.is_separator(token):
                current.append(token)
                continue
            if current:
                commands.append((current, tuple(scope)))
            current = []
            for char in token:
                if char == "(":
                    opened += 1
                    scope.append(opened)
                elif char == ")" and scope:
                    scope.pop()
        if current:
            commands.append((current, tuple(scope)))
        return commands

    def _tokens(self) -> list[str]:
        lexer = shlex.shlex(self.text, posix=True, punctuation_chars=self.PUNCTUATION)
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""  # comments are cut before (without_comments): a # inside a word is text
        return list(lexer)

    @staticmethod
    def timeout_option_takes_value(word: str) -> bool:
        """-k/-s, also at the end of a cluster (-vk), and --kill-after/--signal or a prefix of them, without =."""
        if word.startswith("--"):
            return "=" not in word and len(word) > 2 and any(name.startswith(word) for name in ("--kill-after", "--signal"))
        for position, char in enumerate(word[1:], 1):
            if char in "ks":
                return position == len(word) - 1
        return False

    KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}

    @classmethod
    def program(cls, words: list[str]) -> list[str]:
        """The words from the program on: without shell keywords (if, then, do, {, !), `VAR=value`, env, command,
        nohup, time, timeout [OPTIONS] DURATION."""
        index = 0
        while index < len(words):
            word = words[index]
            if (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word) or word in ("env", "command", "nohup", "time")
                    or word in cls.KEYWORDS):
                index += 1
            elif word == "timeout":
                index += 1
                while index < len(words) and words[index].startswith("-"):
                    index += 2 if cls.timeout_option_takes_value(words[index]) else 1
                index += 1
            else:
                break
        return words[index:]

    def directory_of(self, index: int, cwd: Path) -> Path:
        """The directory command `index` runs in: `cd` before it in the same or an enclosing subshell."""
        scoped = self._scoped()
        own_scope = scoped[index][1]
        directory = cwd
        for words, scope in scoped[:index]:
            if own_scope[: len(scope)] != scope:
                continue
            if words[0] == "cd" and len(words) > 1:
                target = Path(windows_drive_path(os.path.expanduser(words[1])))
                directory = target if target.is_absolute() else directory / target
        return directory

    SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}

    def programs(self, cwd: Path, depth: int = 0) -> list[tuple[list[str], Path]]:
        """Every program the line runs with its directory, including `sh -c '...'` and `eval ...` bodies."""
        found: list[tuple[list[str], Path]] = []
        for index, words in enumerate(self.commands()):
            program = self.program(words)
            if not program:
                continue
            directory = self.directory_of(index, cwd)
            body = self._nested_body(self._shell_behind_wrappers(program))
            if body is not None and depth < 3:
                found += ShellCommand(body).programs(directory, depth + 1)
            else:
                found.append((program, directory))
        return found

    WRAPPERS = {"command", "env", "exec", "ionice", "nice", "nohup", "stdbuf", "sudo", "time", "timeout", "xargs"}

    @classmethod
    def _shell_behind_wrappers(cls, program: list[str]) -> list[str]:
        """`sudo sh -c ...`, `nice bash -c ...`, `xargs sh -c ...` -> the shell's words on."""
        if Path(program[0]).name not in cls.WRAPPERS:
            return program
        return next((program[index:] for index, word in enumerate(program)
                     if Path(word).name in cls.SHELLS or word == "eval"), program)

    def launched(self, cwd: Path, names: set[str], depth: int = 0) -> list[tuple[list[str], Path]]:
        """Runs of the programs called `names`, from that program's word on, with their directories. Wrappers
        (sudo -u x, env -i, nice -n 5, xargs, ...) are looked through, and `$(...)` and backtick bodies are read,
        also out of assignments such as x=`git push`."""
        found: list[tuple[list[str], Path]] = []
        for index, words in enumerate(self.commands()):
            program = self.program(words)
            if not program:
                continue
            directory = self.directory_of(index, cwd)
            body = self._nested_body(self._shell_behind_wrappers(program))
            if body is not None:
                if depth < 3:
                    found += ShellCommand(body).launched(directory, names, depth + 1)
                continue
            if Path(program[0]).name in self.WRAPPERS or program[0].startswith("-"):
                program = next((program[index:] for index, word in enumerate(program) if Path(word).name in names), program)
            if Path(program[0]).name in names:
                found.append((program, directory))
        if depth < 3:
            for start, body, quoted in self.substitutions():
                # The command the substitution belongs to is the last one of the line up to it.
                before = ShellCommand(self.text[:start] + ('"' if quoted else "") + " x")
                commands = before.commands()
                directory = before.directory_of(len(commands) - 1, cwd) if commands else cwd
                found += ShellCommand(body).launched(directory, names, depth + 1)
        return found

    def substitutions(self) -> list[tuple[int, str, bool]]:
        """(position, body, inside double quotes) of each `$(...)` and backtick body the shell runs: outside single
        quotes, also inside double quotes."""
        found: list[tuple[int, str, bool]] = []
        skip_to = -1
        for index, char, single, double in self.scan(self.text):
            if index < skip_to or single:
                continue
            if char == "`":
                end = self.text.find("`", index + 1)
                if end < 0:
                    break
                found.append((index, self.text[index + 1:end], double))
                skip_to = end + 1
            elif self.text.startswith("$(", index):
                depth, end = 1, index + 2
                while end < len(self.text) and depth:
                    depth += {"(": 1, ")": -1}.get(self.text[end], 0)
                    end += 1
                found.append((index, self.text[index + 2:end - 1], double))
                skip_to = end
        return found

    def _nested_body(self, program: list[str]) -> str | None:
        name = Path(program[0]).name
        if name == "eval":
            return " ".join(program[1:])
        if name in self.SHELLS:
            for position, word in enumerate(program[1:-1], 1):
                if word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
                    return program[position + 1]
        return None


@dataclass
class Publication:
    """A PR about to be published: where, which one and against what."""

    vcs: str
    action: str
    repo: Path
    pr: str | None
    base: str | None
    message_file: Path | None
    head: str | None = None

    @classmethod
    def parse(cls, command: str, cwd: Path) -> "Publication | None":
        for program, directory in ShellCommand(command).programs(cwd):
            found = cls._match(program, directory)
            if found:
                return found
        return None

    @classmethod
    def _match(cls, words: list[str], directory: Path) -> "Publication | None":
        for adapter in VcsRegistry.adapters():
            found = adapter.match(words, directory)
            if found:
                return found
        return None

    @staticmethod
    def _option(words: list[str], name: str) -> str | None:
        for index, word in enumerate(words):
            if word == name and index + 1 < len(words):
                return words[index + 1]
            if word.startswith(name + "="):
                return word.split("=", 1)[1]
        return None

    @classmethod
    def _file(cls, words: list[str], directory: Path, names: tuple[str, ...] = ("-F", "--file")) -> Path | None:
        for name in names:
            value = cls._option(words, name)
            if value:
                path = Path(os.path.expanduser(value))
                return path if path.is_absolute() else directory / path
        return None


class VcsAdapter:
    """One version control system with its PR tool: working copies, publishing commands, diffs, descriptions."""

    names: tuple[str, ...] = ()
    root_command: list[str] = []

    def match(self, words: list[str], directory: Path) -> Publication | None:
        """The publication a command starts, or None when the command is not this system's publishing command."""
        return None

    def head_command(self) -> list[str]:
        return [self.names[0], "rev-parse", "HEAD"]

    def status_command(self, untracked: bool) -> list[str]:
        raise NotImplementedError

    def default_base(self, root: Path) -> str:
        raise NotImplementedError

    def patch(self, publication: Publication) -> str:
        raise NotImplementedError

    def pr_description(self, publication: Publication) -> str:
        return ""

    def accepts_test_runner(self, argv: list[str]) -> bool:
        """Extra test runners this system's projects use (see review_evidence.RunnerPolicy)."""
        return False


class GitAdapter(VcsAdapter):
    names = ("git", "gh")
    root_command = ["git", "rev-parse", "--show-toplevel"]

    def match(self, words: list[str], directory: Path) -> Publication | None:
        if Path(words[0]).name != "gh":
            return None
        if words[1:3] == ["pr", "ready"]:
            pr = words[3] if len(words) > 3 and not words[3].startswith("-") else None
            return Publication("gh", "publish", directory, pr, None, None)
        if words[1:3] == ["pr", "create"] and not set(words[3:]) & {"--draft", "-d"}:
            base = Publication._option(words, "--base") or Publication._option(words, "-B")
            return Publication("gh", "create", directory, None, base, Publication._file(words, directory, ("--body-file", "-F")))
        return None

    def status_command(self, untracked: bool) -> list[str]:
        return ["git", "status", "--porcelain"] + ([] if untracked else ["--untracked-files=no"])

    def default_base(self, root: Path) -> str:
        result = run(["git", "rev-parse", "--abbrev-ref", "origin/HEAD"], root)
        return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "main"

    def patch(self, publication: Publication) -> str:
        p = publication
        if p.action == "layer":
            return run(["git", "diff", p.base, p.head], p.repo, 600).stdout
        if p.action == "publish":
            return run(["gh", "pr", "diff"] + ([p.pr] if p.pr else []), p.repo, 600).stdout
        base = p.base or run(["git", "rev-parse", "--abbrev-ref", "origin/HEAD"], p.repo).stdout.strip()
        merge = run(["git", "merge-base", base, "HEAD"], p.repo).stdout.strip()
        return run(["git", "diff", merge, "HEAD"], p.repo, 600).stdout

    def pr_description(self, publication: Publication) -> str:
        args = ["gh", "pr", "view", "--json", "title,body"] + ([publication.pr] if publication.pr else [])
        try:
            data = json.loads(run(args, publication.repo).stdout)
            return f"{data.get('title', '')}\n\n{data.get('body', '')}"
        except ValueError:
            return ""


class VcsRegistry:
    """The adapters this machine has: git always, plus whatever `vcs_workplace.adapters()` returns."""

    @staticmethod
    def adapters() -> list[VcsAdapter]:
        found: list[VcsAdapter] = [GitAdapter()]
        try:
            import vcs_workplace  # type: ignore[import-not-found]  # written by a workplace layer
        except ImportError:
            return found
        return found + list(vcs_workplace.adapters())

    @classmethod
    def for_name(cls, name: str) -> VcsAdapter:
        for adapter in cls.adapters():
            if name in adapter.names:
                return adapter
        raise ValueError(f"no version control adapter for {name!r}")


class PullRequestSource:
    """The diff and the description of the PR being published."""

    def __init__(self, publication: Publication):
        self.publication = publication
        self.repo = publication.repo
        self.adapter = VcsRegistry.for_name(publication.vcs)

    def patch(self) -> str:
        return self.adapter.patch(self.publication)

    def description(self) -> str:
        p = self.publication
        if p.message_file and p.message_file.is_file():
            return p.message_file.read_text(encoding="utf-8", errors="replace")
        return self.adapter.pr_description(p)


class PatchSet:
    """Per-file patches without documents."""

    def __init__(self, patch: str):
        self.parts: list[str] = []
        self.files: list[str] = []
        for chunk in re.split(r"(?=^diff --git )", patch, flags=re.MULTILINE):
            if not chunk.startswith("diff --git "):
                continue
            header = HEADER.match(chunk.splitlines()[0])
            if header is None:
                continue
            name = header.group("quoted") or header.group("plain")
            if Path(name).suffix.lower() in DOC_SUFFIXES:
                continue
            self.parts.append(chunk)
            self.files.append(name)

    @property
    def truncated(self) -> bool:
        return len("".join(self.parts)) > MAX_PATCH_CHARS

    def text(self) -> str:
        joined = "".join(self.parts)
        if len(joined) > MAX_PATCH_CHARS:
            return joined[:MAX_PATCH_CHARS] + "\n# [patch truncated]\n"
        return joined

    def digest(self) -> str:
        """Over the whole diff, so a change past the truncation point is a different diff."""
        return hashlib.sha256("".join(self.parts).encode()).hexdigest()

    def workdir(self, repo: Path) -> Path:
        """The narrowest directory holding the changed files: no search from a monorepo root."""
        common = Path(os.path.commonpath([str((repo / name).parent) for name in self.files]))
        while not common.is_dir() and common != repo:
            common = common.parent
        return common


class ReviewPrompt:
    """The reviewer instruction: what a finding is, which failure classes to check, the answer format."""

    TEMPLATE = """Ты независимый ревьюер кода. Ниже дифф pull request перед публикацией ревьюерам и его описание — это источник требований. Найди реальные дефекты.

Находка — реальный дефект: дискретный и исправимый, внесенный этим изменением, влияющий на корректность, производительность, безопасность или сопровождаемость, с доказуемо затронутым кодом, а не предположением. Уровни: P0 блокирует, P1 срочно, P2 обычно, P3 желательно. Перечисли все подходящие находки. Без похвал и пересказа диффа.

{checklist}

Можно читать файлы рабочей копии, чтобы проверить контекст. Ничего не изменяй. Не запускай рекурсивный поиск от корня большого монорепозитория: читай файлы из диффа и соседние каталоги.

Ответ — JSON по схеме: summary (1–3 предложения по-русски) и findings (priority, file, line, title, body по-русски; body — один абзац с условием, при котором дефект проявляется).

Описание PR:
{description}

Дифф (без документации):
{patch}
"""

    INLINE_CHECKLIST = (
        "Проверь классы ошибок: полный внешний контракт; что на самом деле принимает библиотека; равные значения "
        "времени; повторная доставка; постоянные и временные сбои; параллельность; все пути записи; NULL с двумя "
        "смыслами; порядок выкладки; утверждения в описании и комментариях без тестов; соответствие описанию PR; "
        "тесты, которые проверяют реализацию, а не поведение."
    )

    def __init__(self, checklist: str):
        self.checklist = checklist

    @classmethod
    def inline(cls) -> "ReviewPrompt":
        return cls(cls.INLINE_CHECKLIST)

    @classmethod
    def from_checklist(cls, path: Path = CHECKLIST) -> "ReviewPrompt":
        """The failure-class checklist (review_checklist.md beside this file), items 1..N."""
        text = path.read_text(encoding="utf-8")
        return cls("Проверь каждый класс ошибок из чек-листа (каждый пункт уже находил реальные дефекты):\n" + text.strip())

    def render(self, description: str, patch: str) -> str:
        return self.TEMPLATE.format(checklist=self.checklist, description=description[:8000], patch=patch)


def codex_config() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


class CodexReviewer:
    """Runs Codex non-interactively in a read-only sandbox and parses its JSON answer.

    The model is `review_model` of the person's Codex configuration; without it, Codex uses its `model`."""

    EFFORT = "medium"
    TIMEOUT = 840

    def __init__(self, workdir: Path, prompt: ReviewPrompt | None = None, model: str | None = None):
        self.workdir = workdir
        self.prompt = prompt or ReviewPrompt.inline()
        configured = self.configured_models()
        self.model = model or configured.get("review_model")
        # Without -m Codex runs its `model`: the label names it, or its built-in default when none is set.
        self.shown_model = self.model or configured.get("model") or "Codex default model"
        self.cost_usd: float | None = None

    @staticmethod
    def configured_models(path: Path | None = None) -> dict[str, str]:
        try:
            text = (path or codex_config()).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return {}
        try:
            import tomllib

            data = tomllib.loads(text)
        except ImportError:
            data = CodexReviewer._simple_toml(text)
        except ValueError:
            return {}
        # The selected profile ([profiles.<name>], chosen by the top-level `profile` key) overrides the top-level keys.
        layers = [data]
        profile = data.get("profile")
        profiles = data.get("profiles")
        if isinstance(profile, str) and isinstance(profiles, dict) and isinstance(profiles.get(profile), dict):
            layers.append(profiles[profile])
        found: dict[str, str] = {}
        for layer in layers:
            for key in ("review_model", "model"):
                value = layer.get(key)
                if isinstance(value, str) and value.strip():
                    found[key] = value
        return found

    @staticmethod
    def _simple_toml(text: str) -> dict:
        """Python before 3.11 has no tomllib: the string keys and [profiles.<name>] tables these checks need."""
        data: dict = {}
        table = data
        quoted = r"(?:\"([^\"]*)\"|'([^']*)')"
        for raw in text.splitlines():
            line = raw.strip()
            header = re.fullmatch(rf"\[\s*profiles\.(?:{quoted}|([A-Za-z0-9_-]+))\s*\](?:\s*#.*)?", line)
            if header:
                name = next(group for group in header.groups() if group is not None)
                table = data.setdefault("profiles", {}).setdefault(name, {})
                continue
            if line.startswith("["):
                table = {}
                continue
            pair = re.fullmatch(rf"([A-Za-z0-9_-]+)\s*=\s*{quoted}\s*(?:#.*)?", line)
            if pair:
                table[pair.group(1)] = pair.group(2) if pair.group(2) is not None else pair.group(3)
        return data

    @classmethod
    def configured_review_model(cls, path: Path | None = None) -> str | None:
        return cls.configured_models(path).get("review_model")

    @property
    def label(self) -> str:
        return f"Codex ({self.shown_model}, {self.EFFORT})"

    def review(self, description: str, patch: str) -> dict:
        with tempfile.TemporaryDirectory() as temp:
            answer = Path(temp) / "answer.json"
            command = [
                # The full path: on Windows an npm install leaves codex.cmd, which CreateProcess does not find as "codex".
                shutil.which("codex") or "codex", "exec", *(["-m", self.model] if self.model else []),
                "-c", f'model_reasoning_effort="{self.EFFORT}"',
                "-s", "read-only", "--skip-git-repo-check", "--ephemeral", "--color", "never",
                "-C", str(self.workdir), "--output-schema", str(SCHEMA), "-o", str(answer), "-",
            ]
            environment = {**os.environ, **HookConfig().review_child_env(), "REVIEW_CHILD": "1"}
            result = run_tree(command, self.prompt.render(description, patch), self.TIMEOUT, environment)
            if result.returncode != 0 or not answer.exists():
                raise RuntimeError(f"codex exit {result.returncode}: {result.stderr[-800:]}")
            return json.loads(answer.read_text(encoding="utf-8"))


class HeadlessClaude:
    """One non-interactive Claude call with a JSON-schema answer.

    The child sees user hooks (guards stay on); REVIEW_CHILD keeps phase_context quiet, and a workplace
    layer's review_child_env (hook_config) keeps its session recorders from recording the child.
    `tools` is the read-only allowlist; an empty string removes all built-in tools.
    """

    def __init__(self, model: str, effort: str, tools: str, cwd: Path, timeout: int = 1800):
        self.model, self.effort, self.tools, self.cwd, self.timeout = model, effort, tools, cwd, timeout

    def ask(self, prompt: str, schema: str) -> tuple[dict, float | None]:
        command = [
            shutil.which("claude") or "claude", "-p", "--model", self.model, "--effort", self.effort,
            "--permission-mode", "dontAsk", "--permission-prompts", "none",
            "--output-format", "json", "--json-schema", schema, "--no-session-persistence",
        ] + (["--allowedTools", self.tools] if self.tools else ["--tools", ""])
        environment = {**os.environ, **HookConfig().review_child_env(), "REVIEW_CHILD": "1"}
        result = run_tree(command, prompt, self.timeout, environment, self.cwd)
        if result.returncode != 0:
            raise RuntimeError(f"claude exit {result.returncode}: {(result.stderr or result.stdout)[-800:]}")
        answer = json.loads(result.stdout)
        structured = answer.get("structured_output")
        if not isinstance(structured, dict):
            raise RuntimeError(f"claude returned no structured answer: {str(answer.get('result', ''))[-800:]}")
        return structured, answer.get("total_cost_usd")


class ClaudeReviewer:
    """A fresh headless Claude with read-only tools reviews the diff against the requirements."""

    MODEL = "claude-opus-5-5"
    EFFORT = "high"

    def __init__(self, workdir: Path, prompt: ReviewPrompt | None = None, model: str | None = None, effort: str | None = None):
        self.workdir = workdir
        self.prompt = prompt or ReviewPrompt.from_checklist()
        config = HookConfig()
        self.model = model or config.review_model() or self.MODEL
        self.effort = effort or config.review_effort() or self.EFFORT
        self.cost_usd: float | None = None

    @property
    def label(self) -> str:
        return f"Claude ({self.model}, {self.effort})"

    def review(self, description: str, patch: str) -> dict:
        claude = HeadlessClaude(self.model, self.effort, "Read,Grep,Glob", self.workdir)
        # One line: through a .cmd shim on Windows, cmd.exe would cut a multi-line argument at its first newline.
        schema = json.dumps(json.loads(SCHEMA.read_text(encoding="utf-8")), separators=(",", ":"))
        structured, self.cost_usd = claude.ask(self.prompt.render(description, patch), schema)
        if "findings" not in structured:
            raise RuntimeError("claude returned a review without findings")
        return structured
