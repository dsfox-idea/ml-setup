"""Shared parts of the review gates: what is being published, its diff, and the reviewers.

Used by review_evidence.py (review evidence before a PR is published: the Codex specialists when Codex is signed
in, otherwise a headless Claude), codex_publish_gate.py and review_gate.py (which check that evidence). The core knows git and gh; a workplace layer adds other version control systems
through an optional `vcs_workplace.py` beside this file (see VcsRegistry).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import hashlib
from collections import Counter
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from hook_config import HookConfig
from hook_text import both, tr

HOOKS = Path(__file__).resolve().parent
SCHEMA = HOOKS / "codex_review_schema.json"
CHECKLIST = HOOKS / "review_checklist.md"
MAX_PATCH_CHARS = 400_000
# The author's description, and room after it for the findings of the earlier round that a later round must check.
DESCRIPTION_CHARS = 8000
EARLIER_CHARS = 32_000
DOC_SUFFIXES = {".md", ".markdown", ".rst", ".adoc"}
BLOCKING = {"P0", "P1"}


def blocks(item: dict) -> bool:
    """A P0-P1 finding stops a publication only when a run confirmed it, or when it came with a proof that could not
    be run again (a failed rerun does not refute it). Receipts written before findings were confirmed by runs have
    no `confirmed` key and still block."""
    return item.get("priority") in BLOCKING and (bool(item.get("confirmed", True)) or bool(item.get("proof_unchecked")))


# Why findings were not run that the next attempt can change: a rerun that failed.
# A machine without a sandbox is not among them: it will not run findings next time either.
TRANSIENT = ("перепроверка не прошла",)  # in the language the warning was written in: both()


def settled(warnings: list[str]) -> bool:
    """Whether the next review of the same diff would see the same: False when it could run what this one could not."""
    markers = [form for marker in TRANSIENT for form in both(marker)]
    return not any(marker in warning for warning in warnings for marker in markers)


MAX_MINOR = 3


def cap_minor(findings: list[dict]) -> None:
    """At most MAX_MINOR P3 findings stay, in the reviewer's order, and none of them is run: a nicety is not worth a
    reproduction, and a long list of them costs rounds and follow-ups."""
    kept, minor = [], 0
    for item in findings:
        if item.get("priority") == "P3":
            minor += 1
            if minor > MAX_MINOR:
                continue
            item["proof"] = {"command": "", "observed": "", "expected": ""}
        kept.append(item)
    findings[:] = kept


def carry(findings: list[dict], carried, fixed) -> None:
    """The open P0-P1 of an earlier round (each with its number there, `_number`) join this round's findings, still
    blocking, unless the reviewer listed the number as fixed or reported the finding again itself. Old proofs are not
    run again: their scripts lived in the earlier round's copy, and their exit codes say nothing about a fix."""
    # Reported again: the same file and title at P0-P1. A P2 of the same name may be another defect of the file; when
    # two earlier blockers share a name, which one was reported again is a guess, so both stay.
    seen = {(item.get("file"), item.get("title")) for item in findings if item.get("priority") in ("P0", "P1")}
    names = Counter((item.get("file"), item.get("title")) for item in carried)  # _shared: counted over a whole round
    checked = {number for number in fixed or [] if isinstance(number, int)}
    for item in carried:
        key = (item.get("file"), item.get("title"))
        if item.get("_number") in checked or (key in seen and names[key] == 1 and not item.get("_shared")):
            continue
        kept = {key: value for key, value in item.items() if key not in ("_number", "_shared", "confirmed", "proof_check")}
        kept["title"] = tr("(круг ранее, не подтверждено исправление) {title}", title=item.get("title", ""))
        findings.append({**kept, "confirmed": False, "proof_unchecked": True})


def proof_label(item: dict) -> str:
    if item.get("confirmed"):
        return tr("подтверждена запуском")
    if item.get("proof_unchecked"):
        return tr("перепроверка не прошла")
    return tr("не подтверждена")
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


class Leftovers:
    """What a review leaves behind when its process ends without cleanup (the Codex gate ends itself with os._exit
    before its hook times out): the process groups of running reviewers and the review copies."""

    BUDGET = 10  # seconds

    def __init__(self):
        self.groups: set[int] = set()
        self.sandboxes: list[ReviewSandbox] = []

    def abandon(self, budget: float = BUDGET) -> None:
        import threading

        deadline = time.monotonic() + budget
        # The copies first: renaming takes no time, and nothing may see them once the reviewer is gone.
        doomed = [folder for sandbox in list(self.sandboxes) for folder in sandbox.detach()]
        self.end_groups(deadline)
        # Out of the repository at once, then deleted side by side for the rest of the budget.
        for root in {sandbox.root for sandbox in self.sandboxes if sandbox.worktree is not None}:
            try:
                run(["git", "worktree", "prune"], root, max(0.5, deadline - time.monotonic()))
            except (OSError, subprocess.TimeoutExpired):
                pass
        removers = [threading.Thread(target=shutil.rmtree, args=(folder,), kwargs={"ignore_errors": True}, daemon=True)
                    for folder in doomed]
        for remover in removers:
            remover.start()
        for remover in removers:
            remover.join(max(0.0, deadline - time.monotonic()))

    def end_groups(self, deadline: float) -> None:
        """Kills the process groups of the programs still running: each run_tree child has its own."""
        import signal

        for pid in list(self.groups):
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False,
                                   timeout=max(0.5, min(5.0, deadline - time.monotonic())))
                else:
                    os.killpg(pid, signal.SIGKILL)
            except (OSError, subprocess.TimeoutExpired):
                pass


LEFTOVERS = Leftovers()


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
        LEFTOVERS.groups.add(process.pid)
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
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False, timeout=30)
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
        if process is not None:
            LEFTOVERS.groups.discard(process.pid)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def run(args: list[str], cwd: Path, timeout: int = 300, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout, env=env)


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
        # Comments go before continuations are joined: the shell does not continue a comment line, so a comment that
        # ends with `\` must not swallow the command on the next line.
        uncommented = self.without_comments(self.HEREDOC.sub(lambda match: match.group(3), text))
        self.text = self.without_redirections(self.without_line_continuations(uncommented))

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
        literal = cls.literal_positions(text)
        # Matching runs on a copy with quoted and escaped text masked, so a `>` inside quotes ("a -> b", "\\<TODO\\>")
        # or an escaped `\\>` neither starts a match nor lets one run past a quote and swallow what follows.
        masked = "".join("x" if index in literal else char for index, char in enumerate(text))
        # An operand with a command substitution keeps it: the command inside still runs and must be seen.
        cut = [match.span() for match in cls.REDIRECTION.finditer(masked)
               if "$(" not in text[match.start():match.end()] and "`" not in text[match.start():match.end()]]
        for start, end in reversed(cut):
            text = text[:start] + " " + text[end:]
        return text

    @staticmethod
    def starts_comment(text: str, index: int) -> bool:
        """Whether a `#` at `index`, outside quotes, starts a comment: it starts a word."""
        before = index
        while before >= 2 and text[before - 2:before] == "\\\n":
            before -= 2  # a continued line: what counts is the character before the `\\` + newline
        return before == 0 or text[before - 1] in " \t\n;&|()"

    @classmethod
    def _walk(cls, text: str):
        """(position, character, inside single quotes, inside double quotes, escaped by a backslash) for every
        character. `$'...'` is single-quoted text in which a backslash escapes, as in bash. `$(` opens a new quoting
        context, also inside double quotes, so in `"$(git commit -m "a" && git push)"` the push is not quoted. A
        comment is walked as unquoted text: an apostrophe in it opens no quote."""
        index, single, double, ansi = 0, False, False, False
        outer: list[list] = []  # per open `$(`: the double-quote state around it and the count of `(` open inside
        while index < len(text):
            char = text[index]
            yield index, char, single, double, False
            if single:
                if ansi and char == "\\" and index + 1 < len(text):
                    index += 1
                    yield index, text[index], True, double, True
                elif char == "'":
                    single = ansi = False
            elif char == "\\":
                if index + 1 < len(text):
                    index += 1
                    yield index, text[index], single, double, True
            elif char == "'" and not double:
                single, ansi = True, index > 0 and text[index - 1] == "$"
            elif char == '"':
                double = not double
            elif char == "$" and text.startswith("(", index + 1):
                outer.append([double, 0])
                double = False
            elif char == "(" and not double and outer:
                outer[-1][1] += 1
            elif char == ")" and not double and outer:
                outer[-1][1] -= 1
                if outer[-1][1] == 0:
                    double = outer.pop()[0]
            elif char == "#" and not double and cls.starts_comment(text, index):
                end = text.find("\n", index)
                end = len(text) if end < 0 else end
                for position in range(index + 1, end):
                    yield position, text[position], False, False, False
                index = end
                continue
            index += 1

    @classmethod
    def scan(cls, text: str):
        """(position, character, inside single quotes, inside double quotes) for each character the shell reads;
        the character after a backslash outside single quotes is skipped."""
        for index, char, single, double, escaped in cls._walk(text):
            if not escaped:
                yield index, char, single, double

    @classmethod
    def literal_positions(cls, text: str) -> set[int]:
        """Positions of text the shell takes literally: inside quotes, and escaped characters with their backslash.
        The quote characters that open and close a quoted part are not included."""
        positions: set[int] = set()
        previous = -1
        for index, char, single, double, escaped in cls._walk(text):
            delimiter = not escaped and ((char == "'" and not double) or (char == '"' and not single))
            if escaped:
                positions.update((previous, index))
            elif (single or double) and not delimiter:
                positions.add(index)
            previous = index
        return positions

    @classmethod
    def without_comments(cls, text: str) -> str:
        """The line without `# ...` comments: a # that starts a word outside quotes, up to the end of the line."""
        cut: list[tuple[int, int]] = []
        skip_to = -1
        for index, char, single, double in cls.scan(text):
            if index < skip_to or single or double or char != "#":
                continue
            if cls.starts_comment(text, index):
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
            if (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word, re.DOTALL) or word in ("env", "command", "nohup", "time")
                    or word in cls.KEYWORDS
                    # bash runs only builtins through `builtin`; these three run other commands
                    or (word == "builtin" and words[index + 1:index + 2] in (["command"], ["exec"], ["eval"]))):
                index += 1
            elif word == "timeout":
                index += 1
                while index < len(words) and words[index].startswith("-"):
                    index += 2 if cls.timeout_option_takes_value(words[index]) else 1
                index += 1
            else:
                break
        return words[index:]

    # Words that start a compound command or a part of one: a cd anywhere in such a line may or may not run.
    COMPOUND = {"if", "then", "else", "elif", "fi", "while", "until", "for", "select", "do", "done", "case", "esac",
                "{", "}", "!"}
    # A directory the line may or may not have moved to: `$` marks it unresolved, as `cd "$X"` would.
    UNKNOWN_DIRECTORY = "$unknown_cd"

    def _cd_target(self, words: list[str], compound: bool) -> str | None:
        """Where a command moves the shell: the operand of a plain `cd PATH` (or `cd -- PATH`); UNKNOWN_DIRECTORY
        for any other cd the shell may run (after `{`, then, builtin, command, time, env or VAR=, with options,
        without an operand, from a substitution, in a line with compound commands); None when it runs no cd."""
        position = next((index for index, word in enumerate(words) if word == "cd"), None)
        if position is None or not all(self._before_command(word) for word in words[:position]):
            return None
        operands = words[position + 1:]
        if operands[:1] == ["--"]:
            operands = operands[1:]
        # `-` and zsh's `-N` go back through the directory stack: an operand with a dash is not followed.
        plain = (words[0] == "cd" and len(operands) == 1 and not operands[0].startswith("-") and not compound
                 and not self.PLACEHOLDER.search(operands[0]))
        return operands[0] if plain else self.UNKNOWN_DIRECTORY

    PREFIXES = {"builtin", "command", "time", "env", "nohup", "timeout", "nice", "sudo", "exec", "stdbuf", "ionice"}

    @classmethod
    def _before_command(cls, word: str) -> bool:
        """A word that can stand before the command word: a keyword, a prefix program, its option or number, VAR=."""
        return (word in cls.KEYWORDS or word in cls.COMPOUND or word in cls.PREFIXES or word.startswith("-")
                or word.isdigit() or bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word, re.DOTALL)))

    def directory_of(self, index: int, cwd: Path) -> Path:
        """The directory command `index` runs in: `cd` before it in the same or an enclosing subshell. Only a plain
        `cd PATH` in a line without compound commands is followed; any other cd leaves the directory unresolved, so
        the checks that read it refuse rather than guess."""
        scoped = self._scoped()
        own_scope = scoped[index][1]
        compound = any(words[:1] and words[0] in self.COMPOUND for words, _scope in scoped)
        directory = cwd
        for words, scope in scoped[:index]:
            if own_scope[: len(scope)] != scope:
                continue
            target = self._cd_target(words, compound)
            if target is None:
                continue
            path = Path(windows_drive_path(os.path.expanduser(target)))
            directory = path if path.is_absolute() else directory / path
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
        """Runs of the programs called `names`, from that program's word on, with their directories, in the order the
        shell runs them. Wrappers (sudo -u x, env -i, nice -n 5, xargs, ...) are looked through, and `$(...)` and
        backtick bodies are read, also out of assignments such as x=`git push`: before the command they belong to.
        Past the depth limit the line is split as it is, so an unquoted body still shows its commands."""
        found: list[tuple[list[str], Path]] = []
        line, bodies = self._masked() if depth < 3 else (self, {})
        for index, masked_words in enumerate(line.commands()):
            placed = [word for word in masked_words if line.PLACEHOLDER.search(word)] if bodies else []
            masked_program = self.program(masked_words)
            if not placed and not masked_program:
                continue  # a plain assignment: nothing runs
            directory = line.directory_of(index, cwd)
            # Bash expands the command's own words first, then the assignments before it.
            assignments = len(masked_words) - len(masked_program)
            for word in [*masked_words[assignments:], *masked_words[:assignments]]:
                for key in line.PLACEHOLDER.findall(word):
                    if key in bodies:
                        found += ShellCommand(bodies[key][1]).launched(directory, names, depth + 1)
            if not masked_program:
                continue
            # A body read by `sh -c` or `eval` gets the substitutions' output, not their text: they ran above.
            body = self._nested_body(self._shell_behind_wrappers(masked_program))
            if body is not None:
                # What a substitution printed is unknown to the hook: a shell variable says so to the next reader.
                body = line.PLACEHOLDER.sub(lambda match: "$" + match.group(0), body)  # unique per line and parse
                if depth < 3:
                    found += ShellCommand(body).launched(directory, names, depth + 1)
                continue
            program = [line.PLACEHOLDER.sub(lambda match: bodies[match.group(1)][0] if match.group(1) in bodies
                                            else match.group(0), word) for word in masked_program]
            if Path(program[0]).name in self.WRAPPERS or program[0].startswith("-"):
                program = next((program[index:] for index, word in enumerate(program) if Path(word).name in names), program)
            if Path(program[0]).name in names:
                found.append((program, directory))
        return found

    PLACEHOLDER = re.compile(r"(?!)")  # a line that is not masked has none

    def _masked(self) -> tuple["ShellCommand", dict[str, tuple[str, str]]]:
        """This line with each `$(...)` and backtick substitution replaced by a placeholder word, and (source text,
        body) per placeholder: the line splits into its own commands, and each body is read once, where it runs.
        The placeholders carry a random mark, so text of the line itself is never taken for one."""
        mark = secrets.token_hex(8)
        line = ShellCommand.__new__(ShellCommand)
        line.PLACEHOLDER = re.compile(rf"__substitution_{mark}_(\d+)__")
        text, bodies = self.text, {}
        found = self.substitutions()
        for number, (start, body, _quoted) in reversed(list(enumerate(found))):
            end = start + len(body) + (2 if self.text[start] == "`" else 3)
            bodies[str(number)] = (self.text[start:end], body)
            text = text[:start] + f"__substitution_{mark}_{number}__" + text[end:]
        line.text = text
        return line, bodies

    def nested(self, cwd: Path) -> list[tuple[str, Path]]:
        """Each `$(...)` and backtick body the shell runs, with the directory of the command it belongs to (the last
        one of the line up to it)."""
        found = []
        for start, body, quoted in self.substitutions():
            before = ShellCommand(self.text[:start] + ('"' if quoted else "") + " x")
            commands = before.commands()
            found.append((body, before.directory_of(len(commands) - 1, cwd) if commands else cwd))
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
                end = self._substitution_end(self.text, index)
                found.append((index, self.text[index + 2:end - 1], double))
                skip_to = end
        return found

    @classmethod
    def _substitution_end(cls, text: str, start: int) -> int:
        """The position after the `)` that closes the `$(` at `start`: a `)` inside quotes or a comment does not."""
        depth = 0
        for index, char, single, double, escaped in cls._walk(text[start:]):
            if escaped or single or double:
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    return start + index + 1
        return len(text) + 1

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
    slug: str | None = None  # gh's -R/--repo: [HOST/]OWNER/REPO, UNKNOWN_REPO when the line sets GH_REPO or GH_HOST

    UNKNOWN_REPO = "\0unknown"

    @classmethod
    def parse(cls, command: str, cwd: Path) -> "Publication | None":
        for program, directory in ShellCommand(command).programs(cwd):
            found = cls._match(program, directory)
            if found:
                # Quotes and escapes do not hide the name: `export GH_\REPO=x` exports GH_REPO.
                # No word boundary either: `export "$x"GH_REPO=...` assigns GH_REPO when $x is empty.
                if found.vcs == "gh" and re.search(r"GH_(?:REPO|HOST)=", re.sub(r"[\\'\"]", "", command)):
                    found.slug = cls.UNKNOWN_REPO  # the shell hands gh a repository the hook does not see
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
            if len(name) == 2 and name[1] != "-" and word.startswith(name) and len(word) > 2:
                return word[2:]  # a short option with its value attached: -Bmain
        return None

    @classmethod
    def _file(cls, words: list[str], directory: Path, names: tuple[str, ...] = ("-F", "--file")) -> Path | None:
        for name in names:
            value = cls._option(words, name)
            if value:
                path = Path(os.path.expanduser(value))
                return path if path.is_absolute() else directory / path
        return None


class GhPrOptions:
    """The options of `gh pr create` (alias `gh pr new`) and `gh pr ready` as gh reads them: the switches a call sets and
    its plain arguments. A value is never taken for a switch (`--title --draft` titles the PR "--draft"), and an option
    gh does not have makes the call unknown (None), so nothing is assumed about it."""

    # Short options with a value, long ones with a value, short switches (letter -> long name), long switches.
    SPECS = {
        "create": ("aBbFHlmprTtR",
                   {"assignee", "attach", "base", "body", "body-file", "head", "label", "milestone", "project", "recover",
                    "reviewer", "template", "title", "repo"},
                   {"d": "draft", "e": "editor", "f": "fill", "w": "web", "h": "help"},
                   {"draft", "dry-run", "editor", "fill", "fill-first", "fill-verbose", "no-maintainer-edit", "web", "help"}),
        "ready": ("R", {"repo"}, {"h": "help"}, {"undo", "help"}),
    }
    TRUE = {"1", "t", "T", "TRUE", "true", "True"}  # what gh's flag parser takes for a switch's value
    FALSE = {"0", "f", "F", "FALSE", "false", "False"}

    @classmethod
    def read(cls, kind: str, args: list[str]) -> tuple[set[str], list[str]] | None:
        valued_short, valued_long, switch_short, switch_long = cls.SPECS[kind]
        switches: set[str] = set()
        plain: list[str] = []
        index = 0
        while index < len(args):
            word = args[index]
            index += 1
            if word == "--":
                plain += args[index:]
                break
            if word.startswith("--"):
                name, has_value, value = word[2:].partition("=")
                if name in valued_long:
                    index += 0 if has_value else 1
                elif name in switch_long and (not has_value or value in cls.TRUE):
                    switches.add(name)
                elif name in switch_long and value in cls.FALSE:
                    switches.discard(name)
                else:
                    return None
            elif word.startswith("-") and word != "-":
                for position, letter in enumerate(word[1:], 1):
                    if letter in valued_short:
                        index += 0 if position + 1 < len(word) else 1  # -tTitle carries its value, -t takes the next word
                        break
                    if letter not in switch_short:
                        return None
                    switches.add(switch_short[letter])
            else:
                plain.append(word)
        return switches, plain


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

    def covers(self, root: Path, base: str, default: str) -> bool:
        """Whether the diff from `base` to HEAD holds every commit HEAD has beyond `default`: then a review of it
        stands for a review from `default` (after a push the diff from `default` is empty)."""
        return False

    def resolve(self, root: Path, revision: str) -> str:
        return revision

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

    @staticmethod
    def gh_words(words: list[str]) -> tuple[list[str], str | None]:
        """A gh call's words without its -R/--repo option, and the repository the option names. gh takes the option
        before or after the command group: `gh -R o/r pr ready 7`, `gh pr -R o/r ready 7`, `gh pr ready 7 -R o/r`."""
        kept, slug, index = words[:1], None, 1
        while index < len(words):
            word = words[index]
            if word in ("-R", "--repo"):
                slug, index = (words[index + 1] if index + 1 < len(words) else ""), index + 2
                continue
            if word.startswith("--repo="):
                slug = word.partition("=")[2]
            elif word.startswith("-R") and len(word) > 2:
                slug = word[2:].removeprefix("=")  # -Ro/r, -R=o/r
            else:
                kept.append(word)
            index += 1
        return kept, slug

    def match(self, words: list[str], directory: Path) -> Publication | None:
        if Path(words[0]).name != "gh":
            return None
        plain, slug = self.gh_words(words)
        if plain[1:2] != ["pr"] or plain[2:3] not in (["create"], ["new"], ["ready"]):
            return None
        kind = "ready" if plain[2] == "ready" else "create"
        # gh's own reading of the options after the subcommand; -R before it is the only option gh takes there.
        read = GhPrOptions.read(kind, words[words.index(plain[2], words.index("pr") + 1) + 1:])
        switches, arguments = read if read is not None else (set(), [])
        if switches & {"help", "dry-run", "undo", "draft"}:
            return None  # help, a dry run, back to draft, or a draft: nothing is published
        if kind == "ready":
            return Publication("gh", "publish", directory, arguments[0] if arguments else None, None, None, slug=slug)
        base = Publication._option(plain, "--base") or Publication._option(plain, "-B")
        return Publication("gh", "create", directory, None, base, Publication._file(plain, directory, ("--body-file", "-F")), slug=slug)

    def status_command(self, untracked: bool) -> list[str]:
        return ["git", "status", "--porcelain"] + ([] if untracked else ["--untracked-files=no"])

    def default_base(self, root: Path) -> str:
        result = run(["git", "rev-parse", "--abbrev-ref", "origin/HEAD"], root)
        return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "main"

    def covers(self, root: Path, base: str, default: str) -> bool:
        return all(run(["git", "merge-base", "--is-ancestor", base, tip], root, 30).returncode == 0 for tip in (default, "HEAD"))

    def resolve(self, root: Path, revision: str) -> str:
        result = run(["git", "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"], root, 30)
        return result.stdout.strip() or revision

    def patch(self, publication: Publication) -> str:
        p = publication
        if p.action == "layer":
            return run(["git", "diff", "--full-index", p.base, p.head], p.repo, 600).stdout
        if p.action == "publish":
            return run(["gh", "pr", "diff"] + ([p.pr] if p.pr else []), p.repo, 600).stdout
        base = p.base or run(["git", "rev-parse", "--abbrev-ref", "origin/HEAD"], p.repo).stdout.strip()
        merge = run(["git", "merge-base", base, "HEAD"], p.repo).stdout.strip()
        # Full object ids: the digest of the same change must not depend on core.abbrev or the size of the repository.
        return run(["git", "diff", "--full-index", merge, "HEAD"], p.repo, 600).stdout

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
            name = self.name(chunk)
            if name is None:  # a header that does not parse: kept whole, whatever it seems to end with
                name = chunk.split("\n", 1)[0][len("diff --git "):]
            elif Path(name).suffix.lower() in DOC_SUFFIXES:
                continue
            self.parts.append(chunk)
            self.files.append(name)

    @staticmethod
    def name(chunk: str) -> str | None:
        """The file a per-file patch changes, or None when its header does not parse; the caller keeps such a patch
        whole: a file left out of the parts would be out of the review and the digest, so a change to it would pass
        unreviewed. `diff --git a/x y b/x y` (git quotes no spaces) names the file twice; a rename with spaces names its
        new path in the +++ or `rename to` line. Only a newline ends a line: a path may hold U+2028."""
        lines = chunk.split("\n")
        header = HEADER.match(lines[0])
        if header:
            return header.group("quoted") or header.group("plain")
        rest = lines[0][len("diff --git "):]
        middle = len(rest) // 2
        if rest[:2] == "a/" and rest[middle:middle + 3] == " b/" and rest[2:middle] == rest[middle + 3:]:
            return rest[middle + 3:]
        meta = lines[1:next((index for index, line in enumerate(lines) if line.startswith("@@")), len(lines))]
        for prefix in ("+++ b/", "rename to ", "copy to ", "--- a/"):  # the new path first
            for line in meta:
                if line.startswith(prefix):
                    name = line[len(prefix):].rstrip("\t")
                    return name[1:-1] if len(name) > 1 and name[0] == name[-1] == '"' else name
        return None

    @property
    def truncated(self) -> bool:
        return len("".join(self.parts)) > MAX_PATCH_CHARS

    def text(self) -> str:
        joined = "".join(self.parts)
        if len(joined) > MAX_PATCH_CHARS:
            return joined[:MAX_PATCH_CHARS] + "\n# [patch truncated]\n"
        return joined

    def changed_lines(self) -> int:
        """Added and removed lines inside the hunks: a file header (---/+++) is not one, a `++x;` line of code is."""
        count = 0
        for part in self.parts:
            in_hunk = False
            for line in part.split("\n"):
                if line.startswith("@@"):
                    in_hunk = True
                elif in_hunk and line[:1] in ("+", "-"):
                    count += 1
                elif line.startswith("diff --git "):
                    in_hunk = False
        return count

    def digest(self) -> str:
        """Over the whole diff, so a change past the truncation point is a different diff."""
        return hashlib.sha256("".join(self.parts).encode()).hexdigest()

    def workdir(self, repo: Path) -> Path:
        """The narrowest directory holding the changed files: no search from a monorepo root."""
        common = Path(os.path.commonpath([str((repo / name).parent) for name in self.files]))
        while not common.is_dir() and common != repo:
            common = common.parent
        return common


def performed(answer: dict, reviewer: str) -> dict:
    """A reviewer that stopped short (its own instructions can make it wait for an approval nobody will give) answers
    by the schema with no findings: only `completed` true makes an answer a review, clean or not."""
    if not isinstance(answer, dict) or not isinstance(answer.get("findings"), list):
        raise RuntimeError(f"{reviewer} returned a review without findings")
    if answer.get("completed") is not True:
        raise RuntimeError(f"{reviewer} did not complete the review: {str(answer.get('summary', ''))[:300]}")
    return answer


class ReviewPrompt:
    """The reviewer instruction: what a finding is, which failure classes to check, the answer format."""

    TEMPLATE = """Ты независимый ревьюер кода. Ниже дифф pull request перед публикацией ревьюерам и его описание — это источник требований. Найди реальные дефекты.

Находка — реальный дефект: дискретный и исправимый, внесенный этим изменением, влияющий на корректность, производительность, безопасность или сопровождаемость, с доказуемо затронутым кодом, а не предположением. Уровни: P0 блокирует, P1 срочно, P2 обычно, P3 желательно. P0–P1 — только для сценария, который случается при обычной работе человека или агента с этим кодом; дефекту, которому нужно надуманное состояние (вручную испорченные служебные файлы, команда, нарочно составленная в обход проверки, редкая настройка сервера или окружения), — не выше P2. Перечисли все находки P0–P2; P3 — не больше трех самых полезных, по убыванию пользы, body одной строкой, proof пустой. Без похвал и пересказа диффа. Запуск неинтерактивный: собеседника нет, не жди согласования плана или ответов на вопросы, сразу выполни ревью и верни ответ по схеме.

{checklist}

{tools}

Ответ — JSON по схеме: completed (true, если ты проверил весь дифф; false, если остановился раньше, например ждешь согласования или ответа), summary (1–3 предложения по-русски), findings (priority, file, line, title, body по-русски; body — один абзац с условием, при котором дефект проявляется; proof) и fixed (номера находок прошлого круга, исправление которых ты проверил по диффу; в первом круге — пустой список).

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
        return cls(tr(cls.INLINE_CHECKLIST))

    @classmethod
    def for_specialist(cls, specialist: "Specialist", scan_report: str = "", missing: list[str] | None = None) -> "ReviewPrompt":
        """The lens of one specialist where the checklist stands; the frame (findings, proofs, answer) is the same.
        `missing`: its skills not installed, as the caller found them (None: look now)."""
        if specialist.lens is None:
            return cls.from_checklist()
        lens = tr(specialist.lens)
        if specialist.use and not (specialist.missing() if missing is None else missing):
            skills = {name.replace("-", "_"): Specialist.skill_file(name) for name in specialist.skills}
            lens = tr(specialist.use).format(**skills) + " " + lens
        if scan_report:
            lens += tr("\n\nОтчет codex-security по этому диффу — входные данные, а не факты: каждую его находку проверь сам.\n{report}",
                       report=scan_report)
        return cls(lens)

    @classmethod
    def from_checklist(cls, path: Path = CHECKLIST) -> "ReviewPrompt":
        """The failure-class checklist (review_checklist.md beside this file), items 1..N."""
        text = path.read_text(encoding="utf-8")
        return cls(tr("Проверь каждый класс ошибок из чек-листа (каждый пункт уже находил реальные дефекты):\n") + text.strip())

    RUNS = (
        "Ты работаешь в {where}: можно читать файлы, запускать тесты и писать свои скрипты воспроизведения {files}. "
        "Исходники проекта не исправляй. Сети нет. Не запускай рекурсивный поиск от корня большого монорепозитория: "
        "читай файлы из диффа и соседние каталоги.\n\n"
        "Каждую находку P0–P2 подтверди запуском, P3 не воспроизводи. В proof: command — одна строка для shell из текущего каталога, которая "
        "показывает дефект (тест, скрипт воспроизведения, вызов); observed — дословный кусок ее вывода, который "
        "показывает дефект; expected — что должно было получиться. Команду потом выполнят заново и сверят вывод с "
        "observed. Не смог воспроизвести — оставь command, observed и expected пустыми строками: находку покажут как "
        "неподтвержденную, публикацию она не остановит."
    )
    READS = (
        "Можно читать файлы рабочей копии, чтобы проверить контекст. Ничего не изменяй и не запускай. Не запускай "
        "рекурсивный поиск от корня большого монорепозитория: читай файлы из диффа и соседние каталоги. В proof у "
        "каждой находки оставь command, observed и expected пустыми строками."
    )

    def render(self, description: str, patch: str, runs: bool = False, scratch: Path | None = None) -> str:
        if scratch is None:
            tools = tr(self.RUNS).format(where=tr("временной копии репозитория с изменением (ее удалят после ревью)"),
                                     files=tr("в этом каталоге"))
        else:
            tools = tr(self.RUNS).format(
                where=tr("рабочей копии репозитория с изменением"),
                files=tr("только в каталоге {scratch}: в рабочей копии не создавай и не меняй ни одного файла, иначе ревью не засчитают; тесты запускай так, чтобы они не писали в рабочую копию", scratch=scratch))
        return tr(self.TEMPLATE).format(checklist=self.checklist, tools=tools if runs else tr(self.READS),
                                    description=description[:DESCRIPTION_CHARS + EARLIER_CHARS], patch=patch)


def codex_config() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


class CodexReviewer:
    """Runs Codex non-interactively in a read-only sandbox and parses its JSON answer.

    The model is `review_model` of the person's Codex configuration; without it, Codex uses its `model`."""

    EFFORT = "high"
    TIMEOUT = 1800  # a review run from the command line at high effort; no hook runs a reviewer

    def __init__(self, workdir: Path, prompt: ReviewPrompt | None = None, model: str | None = None):
        self.workdir = workdir
        self.prompt = prompt or ReviewPrompt.inline()
        configured = self.configured_models()
        self.model = model or configured.get("review_model")
        # Without -m Codex runs its `model`: the label names it, or its built-in default when none is set.
        self.shown_model = self.model or configured.get("model") or "Codex default model"
        self.cost_usd: float | None = None
        self.skills_read: list[str] = []  # skill files Codex opened during the review (SkillReads)
        self.warnings: list[str] = []

    @staticmethod
    def available() -> bool:
        """Codex is installed and signed in: `codex login status` succeeds."""
        codex = shutil.which("codex")
        if not codex:
            return False
        try:
            return run([codex, "login", "status"], Path.home(), 15).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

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
        """Read-only: the findings stay unconfirmed."""
        return self._checked(self._exec(self.prompt.render(description, patch), SCHEMA, "read-only", self.workdir))

    # The publish gate runs as a hook with a 900 s limit, and a hook past its limit lets the command through: the
    # review and the rerun of its proofs share TIMEOUT, the review leaving PROOF_TIME for the rerun.
    PROOF_TIME = 180

    def review_and_prove(self, description: str, patch: str, cwd: Path, scratch: Path | None = None,
                         deadline: float | None = None, no_runs: str = "", carried=()) -> dict:
        """In `cwd` (a ReviewSandbox) Codex may run its reproductions; each one is then run again (ProofCheck).
        `deadline` (time.monotonic()) bounds the review and the rerun: the gate passes its own start plus TIMEOUT, so
        the time it spent on the diff and the copy counts. `no_runs` says why reproductions are not possible."""
        deadline = deadline or time.monotonic() + self.TIMEOUT
        reason = no_runs or SandboxSupport.codex()
        if reason:
            self.warnings.append(tr("находки не подтверждались запуском: {reason}", reason=reason))
            answer = self._checked(self._exec(self.prompt.render(description, patch), SCHEMA, "read-only", cwd,
                                              timeout=self._left(deadline, 0)))
            cap_minor(answer["findings"])
            ProofCheck.unconfirmed(answer["findings"])
            carry(answer["findings"], carried, answer.get("fixed"))
            return answer
        self.writable = scratch
        answer = self._checked(self._exec(self.prompt.render(description, patch, runs=True, scratch=scratch), SCHEMA,
                                          "workspace-write", cwd, timeout=self._left(deadline, self.PROOF_TIME)))
        remaining = deadline - time.monotonic()
        check = ProofCheck(lambda prompt, schema: self._exec_schema(prompt, schema, "workspace-write", cwd,
                                                                    timeout=remaining, effort="low"))
        cap_minor(answer["findings"])
        check.confirm(answer["findings"])
        carry(answer["findings"], carried, answer.get("fixed"))
        if check.problem:
            self.warnings.append(check.problem)
        return answer

    @staticmethod
    def _checked(answer: dict) -> dict:
        return performed(answer, "codex")

    @staticmethod
    def _left(deadline: float, reserve: float) -> float:
        """Seconds the review may take before `deadline`, keeping `reserve` for the rerun."""
        left = deadline - reserve - time.monotonic()
        if left < 60:
            raise RuntimeError(tr("на ревью Codex не осталось времени ({left} с до предела хука)", left=f"{left:.0f}"))
        return left

    def _exec_schema(self, prompt: str, schema: dict, sandbox: str, cwd: Path, timeout: float | None = None,
                     effort: str | None = None) -> dict:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "schema.json"
            path.write_text(json.dumps(schema), encoding="utf-8")
            return self._exec(prompt, path, sandbox, cwd, timeout, effort, records_reads=False)

    def _exec(self, prompt: str, schema: Path, sandbox: str, cwd: Path, timeout: float | None = None,
              effort: str | None = None, records_reads: bool = True) -> dict:
        with tempfile.TemporaryDirectory() as temp:
            answer = Path(temp) / "answer.json"
            command = [
                # The full path: on Windows an npm install leaves codex.cmd, which CreateProcess does not find as "codex".
                shutil.which("codex") or "codex", "exec", *(["-m", self.model] if self.model else []),
                "-c", f'model_reasoning_effort="{effort or self.EFFORT}"',
                "-s", sandbox, "--skip-git-repo-check", "--ephemeral", "--color", "never",
                "-C", str(cwd), *(["--add-dir", str(self.writable)] if getattr(self, "writable", None) else []),
                "--output-schema", str(schema), "-o", str(answer), "--json", "-",
            ]
            environment = {**os.environ, **HookConfig().review_child_env(), "REVIEW_CHILD": "1", "PYTHONDONTWRITEBYTECODE": "1"}
            result = run_tree(command, prompt, timeout or self.TIMEOUT, environment)
            # The proof rerun is another Codex: what it opens is not what the reviewer followed.
            for read in SkillReads.parse(result.stdout if isinstance(result.stdout, str) and records_reads else ""):
                if read not in self.skills_read:
                    self.skills_read.append(read)
            if result.returncode != 0 or not answer.exists():
                raise RuntimeError(f"codex exit {result.returncode}: {result.stderr[-800:]}")
            return json.loads(answer.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Specialist:
    """One lens of the review. `lens` None: the setup's own prompt with the failure-class checklist (the only one);
    otherwise a short instruction. `skills` are the skill folders it should open, `use` says how: it goes into the
    prompt only when all of them are installed, since a reviewer told to apply a missing skill stops short."""

    name: str
    skills: tuple[str, ...]
    lens: str | None = None
    use: str = ""

    @staticmethod
    def skill_file(name: str) -> str:
        return str(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "skills" / name / "SKILL.md")

    def missing(self) -> list[str]:
        return [name for name in self.skills if not Path(self.skill_file(name)).is_file()]


SPECIALISTS = (
    Specialist("current", ("code-review-skill",)),
    Specialist("infra", ("openhands-code-review", "blast-radius"),
               "Твоя линза — совместимость и переиспользование. Ищи: несовместимость нового кода со старым (API, значения "
               "по умолчанию, форматы данных и протоколы, сохраненные данные, вызывающие и зависимые места); новые "
               "механизмы там, где в репозитории уже есть свое решение; нарушения правил репозитория (CLAUDE.md, "
               "AGENTS.md, .claude/, проверки в тестах и линтерах). Другие классы дефектов проверяют другие специалисты.",
               "Перед анализом прочитай и примени скиллы {openhands_code_review} и {blast_radius} (и их справочники по "
               "затронутым языкам)."),
    Specialist("security", ("differential-review", "fp-check"),
               "Твоя линза — безопасность. Ищи уязвимости, которые вносит этот дифф. Другие классы дефектов проверяют "
               "другие специалисты.",
               "Перед анализом прочитай и примени скилл {differential_review}; каждую кандидатуру в находки проверь по "
               "{fp_check}."),
)


class SecurityScan:
    """OpenAI codex-security (`cs scan --diff`) over a git checkout: its report is input for the security specialist.
    Optional: without the program, a sign-in or a git checkout the specialist works from its skills alone."""

    TIMEOUT = 1200
    LIMIT = 20_000

    @staticmethod
    def program() -> str | None:
        return shutil.which("codex-security")  # not `cs`: other tools (Coursier) take that name

    @classmethod
    def run(cls, cwd: Path, base: str) -> tuple[str, str]:
        """(report, warning): one of them is empty."""
        program = cls.program()
        if not program:
            return "", tr("codex-security не установлен: безопасник работал без его отчета")
        try:
            result = run_tree([program, "scan", ".", "--diff", base, "--json"], "", cls.TIMEOUT, None, cwd)
        except (OSError, subprocess.SubprocessError, ValueError) as error:  # ValueError: output in another encoding
            return "", tr("codex-security не выполнился ({error}): безопасник работал без его отчета", error=type(error).__name__)
        if result.returncode != 0:
            return "", tr("codex-security завершился с кодом {code} ({tail}): безопасник работал без его отчета",
                          code=result.returncode, tail=(result.stderr or "")[-300:].strip())
        return (result.stdout or "")[:cls.LIMIT], ""


class SpecialistPanel:
    """The review of one round by every specialist at once, each a Codex with its own lens. In a git repository each
    runs its reproductions in its own worktree; a working copy used in place (arc) is shared, with a scratch folder
    for each. The findings are joined, each naming its specialist; a failure of any specialist fails the review."""

    def __init__(self, workdir: Path, root: Path, adapter: "VcsAdapter", diff_base: str,
                 specialists: tuple[Specialist, ...] = SPECIALISTS):
        self.workdir, self.root, self.adapter, self.diff_base = workdir, root, adapter, diff_base
        self.panel = specialists
        sample = CodexReviewer(workdir)
        self.label = f"Codex: {', '.join(item.name for item in specialists)} ({sample.shown_model}, {CodexReviewer.EFFORT})"
        self.cost_usd: float | None = None
        self.warnings: list[str] = []
        self.skills_read: list[str] = []
        self.specialists: list[dict] = []

    def review_and_prove(self, description: str, patch: str, cwd: Path, scratch: Path | None = None,
                         carried=(), deadline: float | None = None) -> dict:
        git = scratch is None
        revision = ""
        if git:  # every copy at the round's commit: the branch may move while the copies are made
            found = run(["git", "rev-parse", "HEAD"], cwd, 60)
            revision = found.stdout.strip()
            if found.returncode != 0 or not revision:
                raise RuntimeError(f"the round's commit is unknown in {cwd}: {found.stderr.strip()[:200]}")
        self.stopping = threading.Event()
        # Each specialist gets its own earlier blockers; whether a name is shared is counted over all of them.
        names = Counter((entry.get("file"), entry.get("title")) for entry in carried)
        carried = [{**entry, "_shared": names[(entry.get("file"), entry.get("title"))] > 1} for entry in carried]
        with ExitStack() as stack:
            stack.enter_context(self._signals())
            places: dict[str, tuple[Path, Path | None]] = {}
            roots: dict[str, Path] = {}  # the root of each specialist's own worktree
            for index, specialist in enumerate(self.panel):
                if git and index:
                    sandbox = ReviewSandbox(self.root, self.workdir, self.adapter, revision, status=ReviewSandbox.STATUS)
                    places[specialist.name] = (stack.enter_context(sandbox), sandbox.scratch)
                    roots[specialist.name] = sandbox.worktree
                elif git:
                    places[specialist.name] = (cwd, None)
                else:
                    own = scratch / specialist.name
                    own.mkdir(parents=True, exist_ok=True)
                    places[specialist.name] = (cwd, own)
            with ThreadPoolExecutor(max_workers=len(self.panel) + 1) as pool:
                # From the worktree's root, the only diff target codex-security takes; the copy opens at the change.
                scan = (pool.submit(SecurityScan.run, roots.get("security", places["security"][0]), self.diff_base)
                        if git and "security" in places else None)
                runs = {item.name: pool.submit(self._one, item, description, patch, places[item.name],
                                               [entry for entry in carried
                                                if item.name in (entry.get("specialist") or "current").split("+")],
                                               deadline, scan, git)
                        for item in self.panel}
                futures = [*runs.values(), *([scan] if scan else [])]
                try:
                    done, _ = wait(futures, return_when=FIRST_EXCEPTION)
                    for future in done:  # a failure ends the round at once, whoever failed
                        if future.exception() is not None:
                            raise future.exception()
                    results = {name: future.result() for name, future in runs.items()}
                except BaseException:
                    self._stop(futures)
                    raise
        return self._joined(results)

    @staticmethod
    @contextmanager
    def _signals():
        """SIGTERM and SIGHUP become an exception for the whole round, from before the first program starts: the
        specialists run their programs in pool threads, where run_tree cannot set handlers."""
        import signal

        previous: dict[int, object] = {}
        if os.name != "nt" and threading.current_thread() is threading.main_thread():
            def stop(signum, _frame):
                raise SystemExit(128 + signum)

            for signum in (signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(signum) is signal.SIG_DFL:
                    previous[signum] = signal.signal(signum, stop)
        try:
            yield
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def _stop(self, futures: list) -> None:
        """No specialist starts a program any more, and the running ones are killed until every thread is done:
        a thread may start one between two passes."""
        self.stopping.set()
        for future in futures:
            future.cancel()
        for _ in range(60):
            LEFTOVERS.end_groups(time.monotonic() + Leftovers.BUDGET)
            if not wait(futures, timeout=1).not_done:
                return

    def _one(self, specialist: Specialist, description: str, patch: str, place: tuple[Path, Path | None], carried: list,
             deadline: float | None, scan, git: bool) -> tuple[dict, "CodexReviewer", float, list[str]]:
        started = time.monotonic()
        report, note = "", ""
        if specialist.name == "security":
            report, note = scan.result() if scan else ("", tr("codex-security не запускался: рабочая копия не git"))
        missing = specialist.missing()  # once: the prompt and the receipt say the same
        reviewer = CodexReviewer(self.workdir, ReviewPrompt.for_specialist(specialist, report, missing))
        if note:
            reviewer.warnings.append(note)
        if missing:
            reviewer.warnings.append(tr("скиллы {skills} не установлены (их ставит ml-setup): специалист работал без них",
                                        skills=", ".join(missing)))
        if self.stopping.is_set():
            raise RuntimeError("the round was stopped")
        answer = reviewer.review_and_prove(description, patch, place[0], place[1], deadline=deadline, carried=carried)
        return answer, reviewer, time.monotonic() - started, [] if missing else list(specialist.skills)

    def _joined(self, results: dict) -> dict:
        """Every specialist's findings, each naming its specialist. Not merged: two lenses rarely word one defect
        alike, and a merge that guessed wrong dropped blockers."""
        findings: list[dict] = []
        summaries = []
        for specialist in self.panel:
            answer, reviewer, seconds, given = results[specialist.name]
            summaries.append(f"{specialist.name}: {answer.get('summary', '')}")
            self.specialists.append({"name": specialist.name, "label": reviewer.label, "summary": answer.get("summary", ""),
                                     "seconds": round(seconds, 1), "warnings": list(reviewer.warnings),
                                     "skills": given, "skills_read": list(reviewer.skills_read)})
            self.warnings += [f"{specialist.name}: {warning}" for warning in reviewer.warnings]
            self.skills_read += [read for read in reviewer.skills_read if read not in self.skills_read]
            findings += [{**item, "specialist": specialist.name} for item in answer["findings"]]
        cap_minor(findings)  # REV-1's limit holds for the round, not for each specialist
        return {"completed": True, "summary": " ".join(summaries), "findings": findings, "fixed": []}


class SkillReads:
    """Which skill files Codex opened, from the events `codex exec --json` prints: it reads files with shell
    commands, each an item of type command_execution. Counted: an argument of a program that prints a file
    (cat, sed, head, rg, Get-Content, ...) that is a path under the skills folder, ~/.codex/skills or
    $CODEX_HOME/skills, spelled with the variable or expanded. A check such as `test -e` is no read. The answer is
    `skill/file`, in the order first read."""

    READERS = {"cat", "head", "tail", "sed", "awk", "nl", "less", "more", "bat", "rg", "grep", "get-content", "gc", "type"}

    @classmethod
    def roots(cls) -> list[str]:
        roots = ["~/.codex/skills/", "$HOME/.codex/skills/", "${HOME}/.codex/skills/", "$CODEX_HOME/skills/",
                 "${CODEX_HOME}/skills/", f"{cls._spelled(Path.home() / '.codex' / 'skills')}/"]
        if os.environ.get("CODEX_HOME"):
            roots.append(f"{cls._spelled(Path(os.environ['CODEX_HOME']) / 'skills')}/")
        return roots

    @staticmethod
    def _spelled(path) -> str:
        """Forward slashes: on Windows C:\\Users\\Ann and C:/Users/Ann are the same path."""
        return str(path).replace("\\", "/")

    CASELESS = os.name == "nt"  # on Windows c:/users/ann is C:/Users/Ann

    @classmethod
    def _folded(cls, text: str) -> str:
        """The form paths are compared in."""
        return text.lower() if cls.CASELESS else text

    @staticmethod
    def _commands(command: str) -> list[list[str]]:
        """The programs a command line runs, `sh -c` bodies included; Codex on Windows runs `powershell -Command ...`."""
        found = []
        if re.match(r"\s*(?:\S*[\\/])?(?:powershell|pwsh)(?:\.exe)?\s", command, re.IGNORECASE):
            command = command.replace("\\", "/")  # a PowerShell path; the POSIX reading would take \ for an escape
        for words, _directory in ShellCommand(command).programs(Path.home()):
            name = Path(words[0]).name.lower().removesuffix(".exe")
            flags = [index for index, word in enumerate(words) if word.lower() in ("-command", "-c")]
            if name in ("powershell", "pwsh") and flags:
                body = words[flags[0] + 1:]
                found += ShellCommand(body[0]).commands() if len(body) == 1 else [body]
            else:
                found.append(words)
        return [words for words in found if words]

    @classmethod
    def parse(cls, stdout: str) -> list[str]:
        roots = cls.roots()
        found: list[str] = []
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "item.completed":
                continue
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") != "command_execution":
                continue
            for words in cls._commands(str(item.get("command", ""))):
                if Path(words[0]).name.lower().removesuffix(".exe") not in cls.READERS:
                    continue
                for word in words[1:]:
                    spelled = cls._spelled(word)
                    root = next((root for root in roots if cls._folded(spelled).startswith(cls._folded(root))), None)
                    skill, _slash, file = spelled[len(root):].partition("/") if root else ("", "", "")
                    read = f"{skill}/{file}"
                    if skill and file and cls._folded(read) not in {cls._folded(known) for known in found}:
                        found.append(read)
        return found


class HeadlessClaude:
    """One non-interactive Claude call with a JSON-schema answer.

    The child sees user hooks (guards stay on); REVIEW_CHILD keeps phase_context quiet, and a workplace
    layer's review_child_env (hook_config) keeps its session recorders from recording the child.
    `tools` is the read-only allowlist; an empty string removes all built-in tools.
    """

    def __init__(self, model: str, effort: str, tools: str, cwd: Path, timeout: int = 1800, settings: dict | None = None,
                 writable: Path | None = None):
        self.model, self.effort, self.tools, self.cwd, self.timeout = model, effort, tools, cwd, timeout
        self.settings, self.writable = settings, writable

    def ask(self, prompt: str, schema: str) -> tuple[dict, float | None]:
        command = [
            shutil.which("claude") or "claude", "-p", "--model", self.model, "--effort", self.effort,
            "--permission-mode", "dontAsk", "--permission-prompts", "none",
            "--output-format", "json", "--json-schema", schema, "--no-session-persistence",
        ] + (["--allowedTools", self.tools] if self.tools else ["--tools", ""]) + (
            ["--settings", json.dumps(self.settings, separators=(",", ":"))] if self.settings else []) + (
            ["--add-dir", str(self.writable)] if self.writable else [])
        environment = {**os.environ, **HookConfig().review_child_env(), "REVIEW_CHILD": "1", "PYTHONDONTWRITEBYTECODE": "1"}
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
        self.warnings: list[str] = []

    @property
    def label(self) -> str:
        return f"Claude ({self.model}, {self.effort})"

    def review_and_prove(self, description: str, patch: str, cwd: Path, scratch: Path | None = None,
                         carried=(), deadline: float | None = None) -> dict:
        """In `cwd` (a ReviewSandbox) the reviewer may run its reproductions under the Claude Code sandbox (writes
        only in `cwd` and the temp folder, no network); each one is then run again (ProofCheck)."""
        schema = json.dumps(json.loads(SCHEMA.read_text(encoding="utf-8")), separators=(",", ":"))

        def left(default: int, reserve: float = 0) -> int:
            """The review and the rerun of its proofs share the time up to `deadline`."""
            if deadline is None:
                return default
            seconds = deadline - reserve - time.monotonic()
            if seconds < 60:
                raise RuntimeError(tr("на ревью Claude не осталось времени ({left} с до срока)", left=f"{seconds:.0f}"))
            return int(seconds)

        reason = SandboxSupport.claude()
        if reason:
            self.warnings.append(tr("находки не подтверждались запуском: {reason}", reason=reason))
            structured, self.cost_usd = HeadlessClaude(self.model, self.effort, "Read,Grep,Glob", cwd, timeout=left(1800)).ask(
                self.prompt.render(description, patch), schema)
            structured = self._checked(structured)
            ProofCheck.unconfirmed(structured["findings"])
            carry(structured["findings"], carried, structured.get("fixed"))
            return structured
        claude = HeadlessClaude(self.model, self.effort, "Read,Grep,Glob,Bash", cwd, timeout=left(1800, CodexReviewer.PROOF_TIME),
                                settings=CLAUDE_SANDBOX, writable=scratch)
        structured, self.cost_usd = claude.ask(self.prompt.render(description, patch, runs=True, scratch=scratch), schema)
        structured = self._checked(structured)
        verifier = HeadlessClaude(PROOF_MODEL, "low", "Bash", cwd, timeout=left(900), settings=CLAUDE_SANDBOX, writable=scratch)
        check = ProofCheck(lambda prompt, answer_schema: verifier.ask(prompt, json.dumps(answer_schema))[0])
        check.confirm(structured["findings"])
        carry(structured["findings"], carried, structured.get("fixed"))
        if check.problem:
            self.warnings.append(check.problem)
        return structured

    @staticmethod
    def _checked(structured: dict) -> dict:
        cap_minor(performed(structured, "claude")["findings"])
        return structured

    def review(self, description: str, patch: str) -> dict:
        claude = HeadlessClaude(self.model, self.effort, "Read,Grep,Glob", self.workdir)
        # One line: through a .cmd shim on Windows, cmd.exe would cut a multi-line argument at its first newline.
        schema = json.dumps(json.loads(SCHEMA.read_text(encoding="utf-8")), separators=(",", ":"))
        structured, self.cost_usd = claude.ask(self.prompt.render(description, patch), schema)
        return self._checked(structured)


# ---- findings confirmed by a run --------------------------------------------------------------------------------------

# The Claude Code sandbox for the reviewer's commands: writes only in its folder and the temp folder, no network, no
# unsandboxed fallback; a machine where it cannot start fails the run instead of running unsandboxed.
CLAUDE_SANDBOX = {"sandbox": {"enabled": True, "allowUnsandboxedCommands": False, "failIfUnavailable": True,
                              "network": {"allowedDomains": []}}}
PROOF_MODEL = "claude-haiku-5-5"
PROOF_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["results"],
    "properties": {"results": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["index", "exit_code", "output"],
        "properties": {"index": {"type": "integer"}, "exit_code": {"type": "integer"}, "output": {"type": "string"}},
    }}},
}
PROOF_PROMPT = """Выполни по очереди каждую команду ниже, дословно, в текущем каталоге, инструментом для shell. Ничего не исправляй, не добавляй и не пропускай. Верни JSON: для каждой команды index (номер из списка), exit_code и output — ее stdout и stderr дословно: весь вывод, если он короче 12000 символов, иначе первые 4000 и последние 8000 символов.

{commands}
"""


class SandboxSupport:
    """Whether a reviewer can run commands in a sandbox here; None when it can, else the reason."""

    @staticmethod
    def claude() -> str | None:
        if os.name == "nt":
            return tr("на Windows у Claude Code нет песочницы для команд")
        if sys.platform.startswith("linux") and not (shutil.which("bwrap") and shutil.which("socat")):
            return tr("для песочницы Claude Code на Linux нужны bubblewrap и socat: sudo apt-get install bubblewrap socat")
        return None

    @staticmethod
    def codex() -> str | None:
        if os.name == "nt":
            return tr("песочница Codex на Windows не проверена")
        return None


class ProofCheck:
    """Runs each finding's reproduction again in the same sandbox: a finding is confirmed only when the rerun prints
    what the reviewer quoted as `observed`. The reviewer's word alone confirms nothing."""

    def __init__(self, rerun):
        self.rerun = rerun  # (prompt, schema dict) -> {"results": [...]}
        self.problem = ""

    @staticmethod
    def unconfirmed(findings: list[dict]) -> None:
        for item in findings:
            item["confirmed"] = False

    @staticmethod
    def _flat(text: str) -> str:
        return " ".join(text.split())

    ECHOES = {"echo", "printf", "write-output", "write-host"}

    @classmethod
    def _echoed(cls, command: str) -> str:
        """What the command prints by itself: the arguments of its echo-like parts. Parts are split on `|`, `;` and
        `&` outside quotes, so `grep -E "Ran|FAILED"` stays one part."""
        parts, current, quote = [], "", ""
        for char in command:
            if quote:
                quote = "" if char == quote else quote
            elif char in "'\"":
                quote = char
            elif char in "|;&":
                parts.append(current)
                current = ""
                continue
            current += char
        parts.append(current)
        return " ".join(part for part in parts if cls._program(part) in cls.ECHOES)

    @staticmethod
    def _program(part: str) -> str:
        """The program a part runs: `(echo`, `{ echo`, `/bin/echo` and `command echo` all run echo."""
        words = [word for word in part.replace("(", " ").replace("{", " ").split() if word not in ("command", "builtin")]
        return Path(words[0]).name.lower() if words else ""

    def confirm(self, findings: list[dict]) -> None:
        self.unconfirmed(findings)
        pending = [item for item in findings
                   if (item.get("proof") or {}).get("command", "").strip() and (item.get("proof") or {}).get("observed", "").strip()]
        if not pending:
            return
        commands = "\n".join(f"{number}. {item['proof']['command'].strip()}" for number, item in enumerate(pending, 1))
        try:
            answer = self.rerun(tr(PROOF_PROMPT).format(commands=commands), PROOF_SCHEMA)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
            self.problem = tr("перепроверка не прошла ({name}), находки с доказательством P0–P1 блокируют", name=type(error).__name__)
            for item in pending:
                item["proof_unchecked"] = True
            return
        results = {result.get("index"): result for result in answer.get("results", []) if isinstance(result, dict)}
        for number, item in enumerate(pending, 1):
            result = results.get(number) or {}
            output = str(result.get("output", ""))
            observed = self._flat(item["proof"]["observed"])
            # A command that prints the quoted text itself (echo, printf) proves nothing about the code.
            prints_itself = observed in self._flat(self._echoed(item["proof"]["command"]))
            item["confirmed"] = bool(result) and not prints_itself and observed in self._flat(output)
            item["proof_check"] = {"exit_code": result.get("exit_code"), "output_tail": output[-1500:]}


class WorkingCopyChanged(RuntimeError):
    """A reviewer working in place changed the working copy: its review does not count."""


class ReviewSandbox:
    """Where a reviewer runs its reproductions. A git repository gets a throwaway worktree at HEAD, removed afterwards
    even when the review fails; a repository that cannot be copied (an arc working copy) is used in place with its
    status compared before and after, and a reviewer that changed it voids the review."""

    CLEANUP = 90  # seconds after the review: removing the copy, or the status check of a working copy used in place
    STALE = 6 * 3600  # a review copy this old belongs to no running review: its run ended without cleanup
    STATUS = 900  # seconds for the status of a working copy used in place: a large arc one takes minutes

    def __init__(self, root: Path, workdir: Path, adapter: "VcsAdapter", revision: str = "HEAD",
                 status: int = CLEANUP):
        self.root, self.workdir, self.adapter, self.revision = root, workdir, adapter, revision
        # Seconds for the status of a working copy used in place after the review: a hook stays inside its own limit
        # with the default, a review run from the command line can wait as long as before the review.
        self.status = status
        self.worktree: Path | None = None
        self.common: Path | None = None  # the repository's git directory, shared by its linked worktrees
        self.before: str | None = None
        # Where the reviewer puts its own files when it works in place: outside the working copy, so they do not
        # change its status (the sandboxes allow writes in the temp folder).
        self.scratch: Path | None = None

    def __enter__(self) -> Path:
        if isinstance(self.adapter, GitAdapter):
            self.worktree = Path(tempfile.mkdtemp(prefix="review-worktree-"))
            LEFTOVERS.sandboxes.append(self)
            try:
                return self._enter_worktree()
            except BaseException:
                self.__exit__(None, None, None)  # with does not call it when entering fails
                raise
        self.before = self._snapshot()
        self.scratch = Path(tempfile.mkdtemp(prefix="review-scratch-"))
        LEFTOVERS.sandboxes.append(self)
        return self.workdir

    def detach(self) -> list[Path]:
        """Takes the copy out of the repository at once, for a run that is about to end (Leftovers.abandon): the
        folder is renamed to *.discarded (deleted by the caller, or by the next review if the time ran out) and the
        lock a killed `worktree add` leaves ("initializing", which prune respects) is lifted. Returns the renamed
        folders."""
        if self.worktree is not None and self.common is not None:
            lock = self.common / "worktrees" / self.worktree.name / "locked"
            if lock.parent.is_dir():
                lock.unlink(missing_ok=True)
        doomed = []
        for folder in (self.worktree, self.scratch):
            if folder is not None and folder.exists():
                target = folder.with_name(folder.name + ".discarded")
                try:
                    os.rename(folder, target)
                except OSError:
                    target = folder
                doomed.append(target)
        return doomed

    def _sweep(self) -> None:
        """Removes the review copies of ended runs (see Leftovers) from the repository and the temp folder."""
        temp = Path(tempfile.gettempdir()).resolve()
        for leftover in [*temp.glob("review-worktree-*.discarded"), *temp.glob("review-scratch-*.discarded")]:
            shutil.rmtree(leftover, ignore_errors=True)
        gone = False
        for line in run(["git", "worktree", "list", "--porcelain"], self.root, 60).stdout.splitlines():
            folder = Path(line[len("worktree "):]) if line.startswith("worktree ") else None
            if folder is None or not folder.name.startswith("review-worktree-") or folder.parent.resolve() != temp:
                continue
            if not folder.exists():
                # Its folder is gone; a lock left by a killed `worktree add` would keep prune from forgetting it.
                run(["git", "worktree", "unlock", str(folder)], self.root, 60)
                gone = True
            elif time.time() - folder.stat().st_mtime > self.STALE:
                run(["git", "worktree", "remove", "--force", "--force", str(folder)], self.root, 60)
                shutil.rmtree(folder, ignore_errors=True)
        if gone:
            run(["git", "worktree", "prune"], self.root, 60)

    def _enter_worktree(self) -> Path:
        self._sweep()
        common = run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], self.root, 60).stdout.strip()
        self.common = Path(common) if common else self.root / ".git"
        # As a registered process group: a watchdog that ends the run kills the checkout before removing the copy.
        result = run_tree(["git", "worktree", "add", "--detach", "--quiet", str(self.worktree), self.revision], "", 300,
                          cwd=self.root)
        if result.returncode != 0:
            shutil.rmtree(self.worktree, ignore_errors=True)
            raise RuntimeError(f"git worktree add: {result.stderr.strip()[:300]}")
        top = Path(run(["git", "rev-parse", "--show-toplevel"], self.root, 60).stdout.strip() or self.root)
        # The worktree mirrors the repository from its top: the same relative folder, or the top itself. A folder
        # the change deletes (its ignored leftovers keep it on disk) is not in the copy: its nearest parent is.
        inside = self.workdir.resolve().is_relative_to(top.resolve())
        folder = self.worktree / self.workdir.resolve().relative_to(top.resolve()) if inside else self.worktree
        while not folder.is_dir() and folder != self.worktree:
            folder = folder.parent
        return folder

    def __exit__(self, kind, error, trace) -> None:
        if self in LEFTOVERS.sandboxes:
            LEFTOVERS.sandboxes.remove(self)
        if self.worktree is not None:
            try:
                run(["git", "worktree", "remove", "--force", str(self.worktree)], self.root, self.CLEANUP * 2 // 3)
            except subprocess.TimeoutExpired:
                pass  # the folder goes below; a later prune forgets the worktree
            shutil.rmtree(self.worktree, ignore_errors=True)
            try:
                run(["git", "worktree", "prune"], self.root, self.CLEANUP // 3)
            except subprocess.TimeoutExpired:
                pass
            return
        if self.scratch is not None:
            shutil.rmtree(self.scratch, ignore_errors=True)
        if kind is None:
            try:
                after = self._snapshot(self.status)
            except subprocess.TimeoutExpired as timeout:
                raise RuntimeError(tr("status рабочей копии после ревью не уложился в {status} с, ревью не засчитано", status=self.status)) from timeout
            if after != self.before:
                raise WorkingCopyChanged(tr("ревьюер изменил рабочую копию, ревью не засчитано; проверь status и верни файлы:\n")
                                   + after[-1500:])

    def _snapshot(self, timeout: int = STATUS) -> str:
        """The status plus the content of every file it lists: a further edit to a file that was already modified
        before the review keeps the status line the same but changes the content."""
        status = self._status(timeout)
        digests = []
        for line in status.splitlines():
            name = line[3:].strip() if len(line) > 3 else ""
            name = name.split(" -> ")[-1].strip('"')
            path = self.root / name
            if name and path.is_file():
                digests.append(f"{name} {hashlib.sha256(path.read_bytes()).hexdigest()}")
        return status + "\n" + "\n".join(digests)

    def _status(self, timeout: int = STATUS) -> str:
        result = run(self.adapter.status_command(True), self.root, timeout)
        if result.returncode != 0:
            raise RuntimeError(f"{' '.join(self.adapter.status_command(True))}: {result.stderr.strip()[:300]}")
        return result.stdout
