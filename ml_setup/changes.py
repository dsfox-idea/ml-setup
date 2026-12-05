"""What a step did, entry by entry: the text the person reads and the kind of change behind it."""

from __future__ import annotations

from enum import Enum


class ChangeKind(Enum):
    """The mark is how the report shows the kind in short lists ("claude: +context7 ~gopls")."""

    ADDED = "+"
    UPDATED = "~"
    REMOVED = "−"
    RESTORED = "↩"
    KEPT = "="  # the person's own thing found and left as it is: recorded, but nothing changed


class Change(str):
    """One entry of a change list. It reads as its text everywhere; whether the step changed anything comes from
    `kind`, never from the wording (a word check once took "поставлен", installed, for "оставлен", kept)."""

    kind: ChangeKind

    def __new__(cls, kind: ChangeKind, text: str) -> "Change":
        change = super().__new__(cls, text)
        change.kind = kind
        return change

    @property
    def changed(self) -> bool:
        return self.kind is not ChangeKind.KEPT

    def reworded(self, text: str) -> "Change":
        return Change(self.kind, text)
