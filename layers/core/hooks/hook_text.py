"""The language of the hooks' messages: the one the setup was installed in (`language` in hooks.json, which the
wizard writes), Russian when the file does not say.

The hooks keep their Russian texts in the code; `tr` gives the English ones from hook_text_en.ENGLISH, filled with
named fields: tr("создан: {path}", path=path). test_hook_text.py keeps every Russian text of the hooks there.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from hook_config import HookConfig, claude_dir
from hook_text_en import ENGLISH

# Every hook and review_evidence imports this module. On Windows a pipe is written in the ANSI code page unless Python
# runs in UTF-8 mode (`-X utf8`; PYTHONUTF8 is ignored under -I), and a Russian message would crash the hook: the
# agents read UTF-8 anyway.
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure") and (_stream.encoding or "").lower().replace("-", "") != "utf8":
        _stream.reconfigure(encoding="utf-8", errors="replace")

SOURCE = "ru"  # the language of the texts in the code
HOOK_COMMAND = re.compile(r"python3? ~/\.claude/hooks/(\w+\.py)")
CLAUDE_PATH = re.compile(r"~/\.claude(/[\w./-]*\w)")
BARE_PATH = re.compile(r"[\w./:~-]+")


class HookLanguage:
    """Read once per process: a hook is one short run."""

    current: str | None = None

    @classmethod
    def get(cls) -> str:
        if cls.current is None:
            cls.current = HookConfig().language()
        return cls.current


def tr(text: str, **values) -> str:
    """`text` in the setup's language, with its {name} fields filled from `values`."""
    template = runnable(text if HookLanguage.get() == SOURCE else ENGLISH.get(text, text))
    return template.format(**values) if values else template


@functools.lru_cache(maxsize=1)
def python3_runs() -> bool:
    """Whether `python3` starts a Python here. macOS without its command line tools has only a stub, which opens a window
    offering to install them. ml_setup.oslayout.python3_runs is its twin."""
    found = shutil.which("python3")
    if found != "/usr/bin/python3" or sys.platform != "darwin":
        return found is not None
    try:
        return subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def runnable(text: str) -> str:
    """The message names the Python that runs this hook where `python3` is missing, and on Windows (often only the
    Microsoft Store's stub there) with full paths, and the folder of Claude Code where CLAUDE_CONFIG_DIR has it, as the
    setup does in the rules (ml_setup.oslayout.OsLayout.runnable)."""
    text = _started(text)
    folder = claude_dir() if CLAUDE_PATH.search(text) else None
    if folder in (None, Path.home() / ".claude"):
        return text
    return CLAUDE_PATH.sub(lambda match: shlex.quote(folder.as_posix() + match.group(1)), text)


def quoted(path: str) -> str:
    """The path as one word of a PowerShell line: `$`, a backtick and typographic double quotes act inside double quotes,
    and any single quote, a typographic one too, ends a string in single ones. ml_setup.oslayout.quoted is its twin."""
    if not re.search('["\u201c\u201d\u201e$`]', path):
        return f'"{path}"'
    return "'" + re.sub("['\u2018\u2019\u201a\u201b]", r"\g<0>\g<0>", path) + "'"


def _started(text: str) -> str:
    if not HOOK_COMMAND.search(text):
        return text
    if os.name != "nt":
        if python3_runs():
            return text
        python = shlex.quote(sys.executable)
        return HOOK_COMMAND.sub(lambda match: f"{python} ~/.claude/hooks/{match.group(1)}", text)

    def spelled(match: re.Match) -> str:
        python, script = Path(sys.executable).as_posix(), (claude_dir() / "hooks" / match.group(1)).as_posix()
        if BARE_PATH.fullmatch(python + script):
            return f"{python} {script}"
        return f"uv run --no-project --python {quoted(python)} python {quoted(script)}"  # PowerShell runs no quoted first word

    return HOOK_COMMAND.sub(spelled, text)


def both(text: str) -> tuple[str, ...]:
    """`text` in every language: for a mark searched in messages a hook wrote earlier, in whatever language."""
    return (text, ENGLISH[text]) if text in ENGLISH else (text,)
