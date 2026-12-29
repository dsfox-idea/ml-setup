"""Layers: a folder with layer.json that says which rules, files, hooks and settings it contributes.

The core layer ships with this repository; another layer (a workplace's) is a folder the person names with
`--layer PATH`. Layers stack in order: rules are joined into one managed block, a file two layers write is
joined in layer order (a later layer extends an earlier one's phase rules), template variables of a later
layer override earlier ones.
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .i18n import SOURCE as SOURCE_LANGUAGE
from .oslayout import OsLayout
from .profile import MODES

TEMPLATE = re.compile(r"\{\{(\w+)\}\}")
SECTION = re.compile(r"\{\{([#^])(\w+)\}\}(.*?)\{\{/\2\}\}", re.S)
SECTION_MARK = re.compile(r"\{\{[#^/]\w+\}\}")
TEMPLATED_SUFFIXES = {".md"}
COMMAND_SUFFIXES = {".md", ".yaml", ".js"}  # texts that tell the agent which command to run
ALWAYS_EXCLUDED = ("__pycache__", "*.pyc", "test_*", ".DS_Store", "._*")  # ._*: AppleDouble files of a Mac archive


class LayerError(ValueError):
    pass


MODE_SLOT = "{{mode_rules}}"


class Renderer:
    """Replaces {{name}} with values; an unknown name is an error, so a typo cannot ship as literal braces.
    {{#name}}...{{/name}} stays only where the value is not empty, {{^name}}...{{/name}} only where it is.

    The answer to a list question (`"list": true`) holds comma-separated items. A JSON list item that is exactly
    its placeholder becomes one item per value (none for an empty answer); in text the first value stands for it.
    """

    def __init__(self, values: dict[str, str], lists: set[str] | frozenset[str] = frozenset()):
        self.values, self.lists = values, lists

    def render(self, text: str, source: str) -> str:
        missing = sorted({name for name in [*TEMPLATE.findall(text), *(name for _kind, name, _text in SECTION.findall(text))]
                          if name not in self.values})
        if missing:
            raise LayerError(f"{source}: no value for {', '.join(missing)}")
        text = SECTION.sub(lambda match: match.group(3) if bool(self.values[match.group(2)]) == (match.group(1) == "#") else "", text)
        if left := SECTION_MARK.search(text):
            raise LayerError(f"{source}: {left.group(0)} has no pair")
        return TEMPLATE.sub(lambda match: self._text(match.group(1)), text)

    def _text(self, name: str) -> str:
        if name in self.lists:
            return next(iter(self.split(self.values[name])), "")
        return self.values[name]

    def items(self, text: str) -> list[str] | None:
        """The values of a list question when `text` is exactly its placeholder, else None."""
        match = TEMPLATE.fullmatch(text)
        if match and match.group(1) in self.lists and match.group(1) in self.values:
            return self.split(self.values[match.group(1)])
        return None

    @staticmethod
    def split(answer: str) -> list[str]:
        return [item.strip() for item in answer.split(",") if item.strip()]


@dataclass(frozen=True)
class HookSpec:
    agent: str
    event: str
    matcher: str
    script: str
    timeout: int
    requires_agents: tuple[str, ...] = ()
    modes: tuple[str, ...] = ()  # the modes that register it; none: classic for the core layer, every mode for others


@dataclass(frozen=True)
class Question:
    key: str
    text: str
    default: str = ""
    many: bool = False  # a list question: comma-separated values


@dataclass(frozen=True)
class LayerCommand:
    """A program a layer runs at the end of an install: arguments without a shell, `{{name}}` values of the layer
    plus {{layer}} (its folder) and {{agents}} (the chosen agents, comma-separated); `python` as the program is the
    hooks' Python. An exit code outside `ok` or a run past `timeout` seconds is a warning, not a stop."""

    title: str
    run: tuple[str, ...]
    timeout: int = 1800
    ok: tuple[int, ...] = (0,)
    requires_agents: tuple[str, ...] = ()

    @classmethod
    def parse(cls, item, manifest: Path) -> "LayerCommand":
        item = item if isinstance(item, dict) else {}
        run, ok, timeout = item.get("run"), item.get("ok", [0]), item.get("timeout", 1800)
        agents = item.get("requires_agents", [])
        if not (isinstance(item.get("title"), str) and item["title"]
                and isinstance(run, list) and run and all(isinstance(word, str) for word in run)
                and isinstance(ok, list) and all(type(code) is int for code in ok)
                and type(timeout) is int and timeout > 0
                and isinstance(agents, list) and all(isinstance(agent, str) for agent in agents)):
            raise LayerError(f"{manifest}: a command needs a title, run as a list of strings, ok as a list of exit "
                             f"codes, a positive timeout and requires_agents as a list of agents: {item}")
        return cls(item["title"], tuple(run), timeout, tuple(ok), tuple(agents))


@dataclass(frozen=True)
class LayerServer:
    """An MCP server a layer gives both agents, beside those of mcp/catalog.json: an address, or a command as in
    LayerCommand.run. `token_env` names the variable that holds the token of an address; its value is never read here.
    `offered`: the person may leave it out; `auto`: it is connected where the programs of `needs` are."""

    name: str
    url: str = ""
    command: tuple[str, ...] = ()
    token_env: str = ""
    choice: str = "offered"
    needs: tuple[str, ...] = ()
    label: str = ""

    KEYS = ("name", "url", "command", "token_env", "choice", "needs", "label")
    HERE = ("localhost", "127.0.0.1", "::1")

    @classmethod
    def parse(cls, item, manifest: Path) -> "LayerServer":
        item = item if isinstance(item, dict) else {}
        texts = [item.get(key, "") for key in ("url", "token_env", "label")]
        command, needs, choice = item.get("command", []), item.get("needs", []), item.get("choice", "offered")
        if not (set(item) <= set(cls.KEYS) and all(isinstance(text, str) for text in texts)
                and all(isinstance(words, list) and all(isinstance(word, str) and word for word in words) for words in (command, needs))
                and isinstance(item.get("name"), str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", item["name"])
                and bool(texts[0]) != bool(command) and choice in ("offered", "auto")
                and (not texts[1] or texts[0] and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", texts[1]))):
            raise LayerError(f"{manifest}: an MCP server needs a name of letters, digits, - and _, either url or command (a list of "
                             f"strings), token_env (the name of a variable) only with url, choice offered or auto, and needs as a "
                             f"list of programs; wrong in {item.get('name')!r} (keys: {', '.join(map(str, item)) or 'none'})")
        if item["name"].lower() == "github":
            raise LayerError(f"{manifest}: the MCP server github is the setup's own, give yours another name")
        return cls(item["name"], texts[0], tuple(command), texts[1], choice, tuple(needs), texts[2])

    def entry(self, render=lambda text: text) -> dict:
        """As an entry of mcp/catalog.json; `render` fills in the layer's values."""
        entry = {"name": self.name, "choice": self.choice, "needs": list(self.needs), "label": self.label or self.name}
        if self.command:
            # An agent's list of servers does not tell an empty word from none.
            return {**entry, "command": [word for word in map(render, self.command) if word]}
        return {**entry, "url": render(self.url), "token_env": self.token_env}

    def check(self, entry: dict) -> None:
        """LayerError when the values made no server of the entry."""
        if self.command:
            if not entry["command"]:
                raise LayerError(f"the MCP server {self.name}: its command is empty")
            return
        url = entry["url"]
        try:
            parts = urlsplit(url)
            known = parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
            # Codex reads no other characters, and programs disagree on the host of an address with a backslash or a user.
            known = known and url.isascii() and not re.search(r"[\s\\]", url) and "@" not in parts.netloc
        except ValueError:
            known = False
        if not known:
            raise LayerError(f"the MCP server {self.name}: {url!r} is no plain http(s) address")
        if self.token_env and parts.scheme == "http" and parts.hostname not in self.HERE:
            raise LayerError(f"the MCP server {self.name}: a token goes to an https address only, not to {url}")


@dataclass
class Layer:
    root: Path
    name: str
    vars: dict[str, str] = field(default_factory=dict)
    questions: list[Question] = field(default_factory=list)
    rules: dict[str, str] = field(default_factory=dict)
    files: list[dict] = field(default_factory=list)
    hooks: list[HookSpec] = field(default_factory=list)
    settings: dict = field(default_factory=dict)
    hook_config: dict = field(default_factory=dict)
    # Scripts of hooks this layer's hooks replace (installed by hand before): taken out on install, back on uninstall.
    supersedes: list[str] = field(default_factory=list)
    # A .brl animation inside the layer, shown under the report at the end of an install at the terminal.
    finale: str = ""
    # Programs the layer runs at the end of an install (not on uninstall or a mode switch): they must be safe to rerun.
    commands: list["LayerCommand"] = field(default_factory=list)
    mcp_servers: list["LayerServer"] = field(default_factory=list)

    MANIFEST = "layer.json"

    @classmethod
    def load(cls, root: Path) -> "Layer":
        manifest = root / cls.MANIFEST
        if not manifest.is_file():
            raise LayerError(f"{root} has no {cls.MANIFEST}")
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except ValueError as error:
            raise LayerError(f"{manifest}: {error}") from error
        known = {"name", "vars", "questions", "rules", "files", "hooks", "settings", "hook_config", "supersedes", "finale",
                 "commands", "mcp_servers"}
        unknown = sorted(set(data) - known)
        if unknown or not isinstance(data.get("name"), str):
            raise LayerError(f"{manifest}: needs a name; unknown keys {unknown}")
        hooks = []
        for raw in data.get("hooks", []):
            if raw.get("agent") not in ("claude", "codex") or not raw.get("event") or not raw.get("script"):
                raise LayerError(f"{manifest}: hook needs agent claude|codex, event and script: {raw}")
            if not isinstance(raw.get("modes", []), list) or not set(raw.get("modes", [])) <= set(MODES):
                raise LayerError(f"{manifest}: modes of a hook must be a list of {MODES}: {raw}")
            hooks.append(HookSpec(raw["agent"], raw["event"], raw.get("matcher", ""), raw["script"],
                                  int(raw.get("timeout", 10)), tuple(raw.get("requires_agents", ())), tuple(raw.get("modes", ()))))
        layer = cls(
            root=root.resolve(), name=data["name"], vars=dict(data.get("vars", {})),
            questions=[cls._question(item, manifest) for item in data.get("questions", [])],
            rules=cls._rules(data.get("rules")), files=list(data.get("files", [])), hooks=hooks,
            settings=dict(data.get("settings", {})), hook_config=dict(data.get("hook_config", {})),
            supersedes=[str(name) for name in data.get("supersedes", [])],
            finale=str(data.get("finale", "")),
            commands=[LayerCommand.parse(item, manifest) for item in data.get("commands", [])],
            mcp_servers=[LayerServer.parse(item, manifest) for item in data.get("mcp_servers", [])],
        )
        layer._check_paths()
        return layer

    @staticmethod
    def _question(item: dict, manifest: Path) -> Question:
        many = item.get("list", False)
        if not isinstance(many, bool):
            raise LayerError(f"{manifest}: question {item.get('key')}: list must be true or false")
        return Question(item["key"], item["text"], item.get("default", ""), many)

    @staticmethod
    def _rules(value) -> dict[str, str]:
        """One file for both agents, or {"claude": file, "codex": file}."""
        if value is None:
            return {}
        if isinstance(value, str):
            return {"claude": value, "codex": value}
        if isinstance(value, dict) and set(value) <= {"claude", "codex"}:
            return dict(value)
        raise LayerError(f"rules must be a path or {{claude, codex}} paths, got {value!r}")

    def _check_paths(self) -> None:
        for relative in self.rules.values():
            if not (self.root / relative).is_file():
                raise LayerError(f"layer {self.name}: rules file {relative} is missing")
        for entry in self.files:
            if not (self.root / entry.get("from", "")).exists() or not entry.get("to"):
                raise LayerError(f"layer {self.name}: bad file entry {entry}")
        if self.finale:
            path = (self.root / self.finale).resolve()
            if not path.is_relative_to(self.root) or not path.is_file():
                raise LayerError(f"layer {self.name}: finale {self.finale} is not a file inside the layer")
        for hook in self.hooks:
            hook_dir = "hooks"
            if not (self.root / hook_dir / hook.script).is_file():
                raise LayerError(f"layer {self.name}: hook script {hook_dir}/{hook.script} is missing")

    def localized(self, relative: str, language: str) -> str:
        """`relative` in `language` when the layer has it: rules/core.md -> rules/core.en.md, phases -> phases.en.
        The source language, and a layer without that translation, keep the path as it is."""
        if language == SOURCE_LANGUAGE:
            return relative
        path = Path(relative)
        suffix = path.suffix if (self.root / path).is_file() else ""
        candidate = path.with_name(f"{path.name[:len(path.name) - len(suffix)]}.{language}{suffix}")
        return candidate.as_posix() if (self.root / candidate).exists() else relative

    def expand_files(self, layout: OsLayout, agents: list[str] | None = None,
                     language: str = SOURCE_LANGUAGE, statem: bool = True) -> list[tuple[Path, Path]]:
        """(source file, destination) for every file the layer installs; directories are copied file by file.
        An entry with `requires_agents` is installed only when all of those agents are set up, one with
        `requires_statem` only where StateM is."""
        pairs: list[tuple[Path, Path]] = []
        for entry in self.files:
            if agents is not None and not all(agent in agents for agent in entry.get("requires_agents", ())):
                continue
            if entry.get("requires_statem") and not statem:
                continue
            source = self.root / self.localized(entry["from"], language)
            excluded = tuple(entry.get("exclude", ())) + ALWAYS_EXCLUDED
            if source.is_file():
                pairs.append((source, layout.resolve(entry["to"])))
                continue
            base = layout.resolve(entry["to"])
            for path in sorted(source.rglob("*")):
                relative = path.relative_to(source)
                if path.is_dir() or any(fnmatch.fnmatch(part, pattern) for part in relative.parts for pattern in excluded):
                    continue
                pairs.append((path, base / relative))
        return pairs


class LayerStack:
    """The core layer plus the person's extra layers, in order."""

    def __init__(self, layers: list[Layer], language: str = SOURCE_LANGUAGE):
        names = [layer.name for layer in layers]
        if len(set(names)) != len(names):
            raise LayerError(f"layer names repeat: {names}")
        self.layers, self.language = layers, language

    def commands(self, agents: list[str]) -> list[tuple[Layer, LayerCommand]]:
        """Every layer's commands in order, without those for an agent not chosen."""
        return [(layer, command) for layer in self.layers for command in layer.commands
                if all(agent in agents for agent in command.requires_agents)]

    def mcp_servers(self, renderer: "Renderer | None" = None) -> list[dict]:
        """The servers of every layer as entries of the catalogue. Without `renderer`: for the question which ones to
        connect, before the layers' own questions are answered."""
        entries = []
        for layer in self.layers:
            if renderer is None:
                entries += [server.entry() for server in layer.mcp_servers]
                continue
            values = Renderer({**renderer.values, "layer": layer.root.as_posix()}, renderer.lists - {"layer"})
            for server in layer.mcp_servers:
                try:
                    entry = server.entry(lambda text, name=server.name: values.render(text, f"the MCP server {name}"))
                    server.check(entry)
                except LayerError as error:
                    raise LayerError(f"{layer.root / Layer.MANIFEST}: {error}") from error
                entries.append(entry)
        return entries

    def finale(self) -> Path | None:
        """The animation of the last layer that gives one."""
        given = [layer.root / layer.finale for layer in self.layers if layer.finale]
        return given[-1] if given else None

    def renderer(self, profile_vars: dict[str, str], answers: dict[str, dict[str, str]]) -> Renderer:
        values = dict(profile_vars)
        for layer in self.layers:
            values.update(answers.get(layer.name, {}))
        # A key is a list when the value that wins is a list answer: a later layer's plain question or var with the
        # same name replaces it, and so does its kind.
        lists: set[str] = set()
        for layer in self.layers:
            many = {question.key for question in layer.questions if question.many}
            for key in answers.get(layer.name, {}):
                if key in many:
                    lists.add(key)
                else:
                    lists.discard(key)
        for layer in self.layers:
            for key, value in layer.vars.items():
                values[key] = Renderer(values, lists).render(value, f"{layer.name} var {key}")
                lists.discard(key)
        return Renderer(values, lists)

    def rules_text(self, renderer: Renderer, agent: str, mode: str = "classic") -> str:
        """The rules of `agent`. A rules file with the {{mode_rules}} slot gets its layer's rules/mode-<mode>.md
        there before rendering. The core layer uses codex-<mode>.md for Codex. The fast mode is the native rules and
        what differs from them (<prefix>-fast.md), when the layer has that."""
        parts = []
        for layer in self.layers:
            relative = layer.rules.get(agent)
            if relative:
                relative = layer.localized(relative, self.language)
                text = (layer.root / relative).read_text(encoding="utf-8")
                if MODE_SLOT in text:
                    prefix = "codex" if agent == "codex" and layer.name == "core" else "mode"
                    files = [layer.root / layer.localized(f"rules/{prefix}-{name}.md", self.language)
                             for name in (("native", "fast") if mode == "fast" else (mode,))]
                    text = text.replace(MODE_SLOT, "\n".join(file.read_text(encoding="utf-8").strip() for file in files
                                                       if not file.name.startswith(f"{prefix}-fast.") or file.is_file()))
                parts.append(renderer.render(text, f"{layer.name}/{relative}").strip())
        return "\n\n".join(parts) + "\n"

    def files(self, layout: OsLayout, renderer: Renderer, agents: list[str] | None = None, statem: bool = True) -> dict[Path, bytes]:
        """Destination -> content; text a later layer writes to the same destination is appended."""
        contents: dict[Path, bytes] = {}
        for layer in self.layers:
            for source, destination in layer.expand_files(layout, agents, self.language, statem):
                data = source.read_bytes()
                if source.suffix in TEMPLATED_SUFFIXES or source.parent.name == "workflows":
                    data = renderer.render(data.decode("utf-8"), f"{layer.name}/{source.relative_to(layer.root)}").encode("utf-8")
                if source.suffix in COMMAND_SUFFIXES:
                    data = layout.runnable(data.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")
                if source.suffix == ".rules":
                    data = layout.full_paths(data.decode("utf-8")).encode("utf-8", "replace")  # Codex takes UTF-8 only
                if destination in contents:
                    contents[destination] = contents[destination].rstrip(b"\n") + b"\n\n" + data
                else:
                    contents[destination] = data
        return contents

    def superseded(self) -> list[str]:
        return [name for layer in self.layers for name in layer.supersedes]

    def hooks(self, agents: list[str]) -> list[tuple[Layer, HookSpec]]:
        return [(layer, hook) for layer in self.layers for hook in layer.hooks
                if hook.agent in agents and all(agent in agents for agent in hook.requires_agents)]

    def hook_config(self, renderer: Renderer) -> dict:
        merged: dict = {}
        for layer in self.layers:
            rendered = self._render_value(layer.hook_config, renderer, f"{layer.name} hook_config")
            for key, value in rendered.items():
                if isinstance(value, list) and isinstance(merged.get(key), list):
                    merged[key] = merged[key] + [item for item in value if item not in merged[key]]
                elif isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = value
        return merged

    @classmethod
    def _render_value(cls, value, renderer: Renderer, source: str):
        """Renders the strings inside a JSON value; answers are inserted as text, never parsed as JSON."""
        if isinstance(value, str):
            return renderer.render(value, source)
        if isinstance(value, list):
            rendered = []
            for item in value:
                items = renderer.items(item) if isinstance(item, str) else None
                if items is None:
                    rendered.append(cls._render_value(item, renderer, source))
                else:
                    rendered.extend(items)
            return rendered
        if isinstance(value, dict):
            return {key: cls._render_value(item, renderer, source) for key, item in value.items()}
        return value

    def settings(self, agent: str) -> dict:
        merged: dict = {}
        for layer in self.layers:
            merged = deep_merge(merged, layer.settings.get(agent, {}))
        return merged


def deep_merge(base: dict, extra: dict) -> dict:
    result = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        elif isinstance(value, list) and isinstance(result.get(key), list):
            result[key] = result[key] + [item for item in value if item not in result[key]]
        else:
            result[key] = value
    return result
