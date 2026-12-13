"""The language of the hooks' messages: the one the setup was installed in (`language` in hooks.json, which the
wizard writes), Russian when the file does not say.

The hooks keep their Russian texts in the code; `tr` gives the English ones from hook_text_en.ENGLISH, filled with
named fields: tr("создан: {path}", path=path). test_hook_text.py keeps every Russian text of the hooks there.
"""

from __future__ import annotations

import sys

from hook_config import HookConfig
from hook_text_en import ENGLISH

# Every hook and review_evidence imports this module. On Windows a pipe is written in the ANSI code page unless Python
# runs in UTF-8 mode (`-X utf8`; PYTHONUTF8 is ignored under -I), and a Russian message would crash the hook: the
# agents read UTF-8 anyway.
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure") and (_stream.encoding or "").lower().replace("-", "") != "utf8":
        _stream.reconfigure(encoding="utf-8", errors="replace")

SOURCE = "ru"  # the language of the texts in the code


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
    template = text if HookLanguage.get() == SOURCE else ENGLISH.get(text, text)
    return template.format(**values) if values else template


def both(text: str) -> tuple[str, ...]:
    """`text` in every language: for a mark searched in messages a hook wrote earlier, in whatever language."""
    return (text, ENGLISH[text]) if text in ENGLISH else (text,)
