"""Merging the setup's keys and hooks into JSON settings files without touching anything else in them."""

from __future__ import annotations

import copy
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .oslayout import POWERSHELL_QUOTE

log = logging.getLogger("ml_setup")
MISSING = object()
# The home folder as a shell expands it at the start of a word: ~/, $HOME/, ${HOME}/, the last two in double quotes too.
HOME = re.compile(r'''(?<!\S)(?:~|"?\$(?:HOME|\{HOME\})"?)(?=/)''')
# Before a script: a joined command, a module or another script that is given this one. The person's own part.
OWN_PART = re.compile(r"""&&|[|;]|(?<!/)\n|\s-m\s|\.(?:py|sh|js|ts|rb|ps1|cmd|bat)["']?\s""")


class JsonDocument:
    def __init__(self, path: Path):
        self.path = path
        if path.is_file() and path.read_text(encoding="utf-8").strip():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as error:
                raise ValueError(f"{path} is not valid JSON ({error}); fix it or move it away and run again") from error
        else:
            self.data = {}
        self.original = json.dumps(self.data, sort_keys=True)

    @property
    def changed(self) -> bool:
        return json.dumps(self.data, sort_keys=True) != self.original

    def text(self) -> str:
        return json.dumps(self.data, ensure_ascii=False, indent=2) + "\n"


@dataclass(frozen=True)
class HookEntry:
    event: str
    matcher: str
    command: str
    timeout: int

    def key(self) -> str:
        return f"{self.event}\t{self.matcher}\t{self.command}"

    def as_dict(self) -> dict:
        return {"event": self.event, "matcher": self.matcher, "command": self.command, "timeout": self.timeout}

    def hook(self) -> dict:
        """As the agent's table holds it."""
        return {"type": "command", "command": self.command, "timeout": self.timeout}

    @classmethod
    def from_dict(cls, data: dict) -> "HookEntry":
        return cls(data["event"], data.get("matcher", ""), data["command"], int(data.get("timeout", 10)))


# How the setup starts the script of a hook, up to the script in single quotes (oslayout.quoted).
SINGLE_QUOTED = " -X utf8 -I -S '"


def script_of(command: str) -> str:
    """The script of a hook command the setup wrote: its last word, in quotes."""
    if command.endswith('"'):
        return command.rsplit('"', 2)[-2]
    script = command.rpartition(SINGLE_QUOTED)[2][:-1]
    if command[:1] in "\"'":  # sh; PowerShell gets no quoted first word
        return script.replace("""'"'"'""", "'")
    return re.sub(f"({POWERSHELL_QUOTE})\\1", r"\1", script)


def runs_script(hook: dict, scripts: list[str], home: Path) -> bool:
    """Whether the hook's command ends with one of these scripts, whatever the interpreter and however its path to
    the home folder is written. One that does more (`guard.sh && python3 <script>`) or gives the script to another
    (`guard.py --protect <script>`) is the person's own."""
    command = str(hook.get("command", "")).rstrip()
    if SINGLE_QUOTED in command and command.endswith("'"):
        command = command.rpartition(SINGLE_QUOTED)[0] + SINGLE_QUOTED + script_of(command)
    command = command.replace("\\", "/").rstrip("\"'")
    command = HOME.sub(lambda _match: home.as_posix(), command)
    script = next((script for script in scripts if command.endswith(script)), None)
    return script is not None and not OWN_PART.search(command[:-len(script)])


class HookTable:
    """The `hooks` object of Claude's settings.json and Codex's hooks.json: event -> [{matcher, hooks: [...]}]."""

    def __init__(self, document: JsonDocument):
        self.document = document

    def _events(self) -> dict:
        return self.document.data.setdefault("hooks", {})

    def remove(self, entries: list[HookEntry]) -> None:
        commands = {(entry.event, entry.command) for entry in entries}
        events = self.document.data.get("hooks", {})
        for event in list(events):
            groups = []
            for group in events[event]:
                kept = [hook for hook in group.get("hooks", []) if (event, hook.get("command")) not in commands]
                if kept:
                    groups.append({**group, "hooks": kept})
            if groups:
                events[event] = groups
            else:
                del events[event]
        if "hooks" in self.document.data and not self.document.data["hooks"]:
            del self.document.data["hooks"]

    def missing(self, entries: list[HookEntry]) -> list[HookEntry]:
        """Entries no longer in the table as the setup wrote them: deleted, or matcher or timeout edited by hand."""
        present = {(event, group.get("matcher", ""), hook.get("command"), hook.get("timeout"))
                   for event, groups in self.document.data.get("hooks", {}).items()
                   for group in groups for hook in group.get("hooks", [])}
        return [entry for entry in entries
                if (entry.event, entry.matcher, entry.command, entry.timeout) not in present]

    def in_place(self, entries: list[HookEntry]) -> list[HookEntry]:
        """Entries the table holds exactly as `add` writes them, wherever they stand. A command is judged whole: with a
        copy, another matcher or an edited hook of it on the event, none of its entries is in place."""
        present: dict[tuple, list] = {}
        for event, groups in self.document.data.get("hooks", {}).items():
            for group in groups:
                for hook in group.get("hooks", []):
                    present.setdefault((event, hook.get("command")), []).append((group.get("matcher", ""), hook))
        wanted: dict[tuple, list] = {}
        for entry in entries:
            wanted.setdefault((entry.event, entry.command), []).append((entry.matcher, entry.hook()))
        return [entry for entry in entries
                if sorted(present.get((entry.event, entry.command), []), key=repr)
                == sorted(wanted[entry.event, entry.command], key=repr)]

    def remove_scripts(self, scripts: list[str], home: Path, keep: list[HookEntry] = ()) -> list[dict]:
        """Removes hooks that run one of these scripts with any interpreter (the setup's scripts installed by hand)
        and returns them as {event, matcher, hook}, so uninstall can put them back. `keep`: the setup's own, left."""
        own = {(entry.event, entry.command) for entry in keep}
        removed: list[dict] = []
        events = self.document.data.get("hooks", {})
        for event in list(events):
            groups = []
            for group in events[event]:
                kept = []
                for hook in group.get("hooks", []):
                    if (event, hook.get("command")) not in own and runs_script(hook, scripts, home):
                        removed.append({"event": event, "matcher": group.get("matcher", ""), "hook": hook})
                    else:
                        kept.append(hook)
                if kept:
                    groups.append({**group, "hooks": kept})
            if groups:
                events[event] = groups
            else:
                del events[event]
        return removed

    def restore(self, removed: list[dict]) -> None:
        """Puts back hooks that remove_scripts took out."""
        if not removed:
            return
        events = self._events()
        for item in removed:
            groups = events.setdefault(item["event"], [])
            group = next((entry for entry in groups if entry.get("matcher", "") == item["matcher"]), None)
            if group is None:
                group = {"matcher": item["matcher"], "hooks": []} if item["matcher"] else {"hooks": []}
                groups.append(group)
            if item["hook"] not in group["hooks"]:
                group["hooks"].append(item["hook"])

    def add(self, entries: list[HookEntry]) -> None:
        events = self._events()
        for entry in entries:
            groups = events.setdefault(entry.event, [])
            group = next((item for item in groups if item.get("matcher", "") == entry.matcher), None)
            if group is None:
                group = {"matcher": entry.matcher, "hooks": []} if entry.matcher else {"hooks": []}
                groups.append(group)
            if not any(hook.get("command") == entry.command for hook in group["hooks"]):
                group["hooks"].append(entry.hook())


class SettingKeys:
    """Leaf keys the setup sets, remembering what was there before so uninstall can put it back.

    Lists are merged: the setup adds its items and later removes only the items it added.
    """

    def __init__(self, document: JsonDocument, record: dict):
        self.document = document
        self.record = record
        self.record.setdefault("set", {})
        self.record.setdefault("added", {})

    @staticmethod
    def flatten(data: dict, prefix: str = "") -> dict[str, object]:
        flat: dict[str, object] = {}
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict) and value:
                flat.update(SettingKeys.flatten(value, path))
            else:
                flat[path] = value
        return flat

    def _get(self, path: str):
        node = self.document.data
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return MISSING
            node = node[part]
        return node

    def _set(self, path: str, value) -> None:
        node = self.document.data
        parts = path.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    def _delete(self, path: str) -> None:
        parts = path.split(".")
        chain = [self.document.data]
        for part in parts[:-1]:
            nxt = chain[-1].get(part)
            if not isinstance(nxt, dict):
                return
            chain.append(nxt)
        chain[-1].pop(parts[-1], None)
        for depth in range(len(chain) - 1, 0, -1):
            if not chain[depth]:
                chain[depth - 1].pop(parts[depth - 1], None)

    @staticmethod
    def union(first: dict, second: dict) -> dict:
        """A record that knows every key and list item of both: kept while a file moves from `first` to `second`. A
        key in both keeps its `first` entry: the file holds that value until it is written."""
        merged = copy.deepcopy(first)
        for path, entry in second.get("set", {}).items():
            kept = merged.setdefault("set", {}).setdefault(path, copy.deepcopy(entry))
            if entry.get("value") != kept.get("value"):
                kept["next"] = entry.get("value")  # written once the file is: the setup's value as well
        for path, items in second.get("added", {}).items():
            added = merged.setdefault("added", {}).setdefault(path, [])
            added.extend(item for item in items if item not in added)
        return merged

    def apply(self, desired: dict, keep_edits: bool = False) -> None:
        """`keep_edits`: a key the setup set that now holds another value (changed by hand) is left alone."""
        flat = self.flatten(desired)
        for path in [path for path in self.record["set"] if path not in flat]:
            self._restore(path)
        for path in [path for path in self.record["added"] if path not in flat]:
            self._remove_added(path)
        for path, value in flat.items():
            current = self._get(path)
            if isinstance(value, list):
                added = self.record["added"].setdefault(path, [])
                dropped = [item for item in added if item not in value]
                existing = [item for item in (current if isinstance(current, list) else []) if item not in dropped]
                missing = [item for item in value if item not in existing]
                if missing or dropped or current is MISSING:
                    self._set(path, existing + missing)
                added[:] = [item for item in added if item not in dropped]
                added.extend(item for item in missing if item not in added)
            else:
                if keep_edits and path in self.record["set"] and self._edited(self.record["set"][path], current, value):
                    continue
                if path not in self.record["set"]:
                    self.record["set"][path] = {"previous": None if current is MISSING else current, "had": current is not MISSING}
                self.record["set"][path]["value"] = value
                self.record["set"][path].pop("next", None)
                self._set(path, value)

    @staticmethod
    def _edited(entry: dict, current, desired) -> bool:
        """The person's value: not one the setup wrote or is about to write, nor the one before the setup. Those
        three are what a run killed around the write of the file leaves on disk."""
        before = entry.get("previous") if entry.get("had") else MISSING
        return current not in (*SettingKeys._ours(entry), desired, before)

    def is_persons(self, path: str) -> bool:
        """The key holds a value the setup did not write."""
        current = self._get(path)
        return current is not MISSING and (path not in self.record["set"] or current not in self._ours(self.record["set"][path]))

    @staticmethod
    def _ours(entry: dict) -> tuple:
        """The values of a key the setup wrote: one, or two while a run that changes it writes the file."""
        return (entry.get("value"), entry["next"]) if "next" in entry else (entry.get("value"),)

    def drift(self) -> list[str]:
        """Keys the setup set that now hold another value, and lists missing items the setup added."""
        changed = [path for path, entry in self.record["set"].items() if self._get(path) != entry.get("value")]
        for path, added in self.record["added"].items():
            current = self._get(path)
            if any(item not in (current if isinstance(current, list) else []) for item in added):
                changed.append(path)
        return sorted(changed)

    def remove_all(self, keep: tuple[str, ...] = ()) -> None:
        """`keep`: keys that hold the setup's value and stay on record."""
        for path in [path for path in self.record["set"] if path not in keep]:
            self._restore(path)
        for path in list(self.record["added"]):
            self._remove_added(path)

    def _restore(self, path: str) -> None:
        entry = self.record["set"].pop(path)
        if self._get(path) not in self._ours(entry):
            log.info("setting %s was changed by hand; left as is", path)
            return
        if entry["had"]:
            self._set(path, entry["previous"])
        else:
            self._delete(path)

    # Claude Code's marker for its built-in rules (autoMode lists): a list without it replaces them, so it stays
    # while the person's own items are left in the list.
    KEPT_WITH_OTHERS = ("$defaults",)

    def _remove_added(self, path: str) -> None:
        added = self.record["added"].pop(path)
        current = self._get(path)
        if isinstance(current, list):
            others = [item for item in current if item not in added and item not in self.KEPT_WITH_OTHERS]
            remaining = [item for item in current if item not in added or (others and item in self.KEPT_WITH_OTHERS)]
            if remaining:
                self._set(path, remaining)
            else:
                self._delete(path)
