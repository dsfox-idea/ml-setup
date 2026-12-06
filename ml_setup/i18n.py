"""The language of the setup: the wizard's own words, and which version of the rules it installs.

The code keeps its Russian texts as they are; `tr` gives the English one from `locale_en.ENGLISH` when the setup
speaks English. A text gets its values by name: tr("создан: {path}", path=path).
"""

from __future__ import annotations

import locale
import os

from .locale_en import ENGLISH

LANGUAGES = ("ru", "en")
SOURCE = "ru"  # the language of the texts in the code
QUESTION = "Global env setup language"
CHOICES = [("en", "English"), ("ru", "Русский")]


class Language:
    """The language the setup speaks now: set once its question is answered (or from the saved profile)."""

    current = SOURCE

    @classmethod
    def use(cls, language: str) -> None:
        if language not in LANGUAGES:
            raise ValueError(f"language must be one of {LANGUAGES}, got {language!r}")
        cls.current = language

    @staticmethod
    def detect(environ: dict | None = None) -> str:
        """ML_SETUP_LANGUAGE if set, else the system's: Russian for a Russian locale, English otherwise."""
        environ = os.environ if environ is None else environ
        explicit = environ.get("ML_SETUP_LANGUAGE", "")
        if explicit in LANGUAGES:
            return explicit
        for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
            if environ.get(name):
                return "ru" if environ[name].lower().startswith("ru") else "en"
        try:
            system = locale.getlocale()[0] or ""  # Windows: "Russian_Russia" or "ru_RU"
        except ValueError:
            system = ""
        return "ru" if system.lower().startswith(("ru", "russian")) else "en"


def tr(text: str, **values) -> str:
    """`text` in the current language, with its {name} fields filled from `values`."""
    template = text if Language.current == SOURCE else ENGLISH.get(text, text)
    return template.format(**values) if values else template


def plural(count: int, forms: tuple[str, str, str]) -> str:
    """The word for `count` things: Russian has three forms (1, 2-4, 5+), English two (the first and the last)."""
    if Language.current != SOURCE:
        return tr(forms[0]) if count == 1 else tr(forms[2])
    if count % 10 == 1 and count % 100 != 11:
        return forms[0]
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return forms[1]
    return forms[2]
