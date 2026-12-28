"""Machine-local hook settings that optional ml-setup layers write.

The core hooks know only git and gh. A layer for a specific workplace adds its working-copy roots, programs,
skill prefixes and version control adapters through `hooks.json` in the ml-setup configuration directory;
without that file every value here is empty and the hooks behave as the core describes.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def config_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "ml-setup"
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "ml-setup"


def _read(name: str) -> dict:
    try:
        loaded = json.loads((config_dir() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def claude_config_dir() -> str:
    """CLAUDE_CONFIG_DIR of the install, "" when Claude Code uses ~/.claude: from the setup's ledger, which no person
    edits. The variable itself is not asked: a hook or a command that Codex starts may not have it."""
    folders = _read("ledger.json").get("agent_folders")
    value = folders.get("claude") if isinstance(folders, dict) else None
    return value if isinstance(value, str) else ""


def claude_dir() -> Path:
    """Claude Code's folder, where the setup put the rules, the hooks and their records."""
    return Path(claude_config_dir() or Path.home() / ".claude")


def other_vendor_review() -> bool:
    """Whether code may go for a review to another vendor than the one it was written with; the person's answer in the
    setup, from its own profile: hooks.json may be a version the person edited and kept. A profile from before the
    question means yes. None at all means no, like one that cannot be read: a setup always leaves one, so the command
    runs without the XDG_CONFIG_HOME of the install."""
    try:
        profile = json.loads((config_dir() / "profile.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(profile, dict) and profile.get("other_vendor_review", True) is True


def other_vendor_asked() -> bool:
    """False while the setup has had no second vendor to ask about (null in its profile)."""
    return _read("profile.json").get("other_vendor_review", True) is not None


def setup_agents() -> list[str]:
    """The agents the person set up, Claude Code first; both when the profile does not say."""
    known, chosen = ["claude", "codex"], _read("profile.json").get("agents")
    return [agent for agent in known if isinstance(chosen, list) and agent in chosen] or known


class HookConfig:
    """Values a layer contributes to the hooks; empty when no layer wrote any."""

    FILE = "hooks.json"

    def __init__(self, data: dict | None = None):
        self.data = data if data is not None else self._load()

    @classmethod
    def _load(cls) -> dict:
        return _read(cls.FILE)

    def _strings(self, key: str) -> list[str]:
        value = self.data.get(key)
        return [item for item in value if isinstance(item, str) and item] if isinstance(value, list) else []

    def workplace_roots(self) -> list[str]:
        """Directory prefixes whose files and commands start the workplace phase."""
        return [os.path.expanduser(root) for root in self._strings("workplace_roots")]

    def workplace_programs(self) -> list[str]:
        """Program names whose every invocation starts the workplace phase."""
        return self._strings("workplace_programs")

    def workplace_skill_prefixes(self) -> list[str]:
        return self._strings("workplace_skill_prefixes")

    def publish_programs(self) -> dict[str, list[list[str]]]:
        """Extra publishing subcommands per program, as {"tool": [["push"], ["pr", "create"]]}."""
        value = self.data.get("publish_programs")
        if not isinstance(value, dict):
            return {}
        return {
            name: [pattern for pattern in patterns if isinstance(pattern, list) and pattern]
            for name, patterns in value.items()
            if isinstance(name, str) and isinstance(patterns, list)
        }

    def review_child_env(self) -> dict[str, str]:
        """Environment for headless reviewer children (keeps workplace session recorders quiet)."""
        value = self.data.get("review_child_env")
        if not isinstance(value, dict):
            return {}
        return {key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, str)}

    REVIEW_EFFORTS = ("low", "medium", "high", "xhigh", "max")

    def review_model(self) -> str | None:
        """The Claude model of the independent reviewer; set it to a model other than the one that writes the code."""
        value = self.data.get("review_model")
        return value.strip() if isinstance(value, str) and value.strip() else None

    def review_effort(self) -> str | None:
        """One of REVIEW_EFFORTS; anything else falls back to the reviewer's default instead of failing every review."""
        value = self.data.get("review_effort")
        return value.strip() if isinstance(value, str) and value.strip() in self.REVIEW_EFFORTS else None

    def language(self) -> str:
        """The language the setup was installed in: "en" or "ru" (also for a setup installed before the choice)."""
        return "en" if self.data.get("language") == "en" else "ru"

    def browser(self) -> str | None:
        """The bundle id of the browser the `browser` skill drives; None leaves it to the system's default one."""
        value = self.data.get("browser")
        return value.strip() if isinstance(value, str) and value.strip() else None

    def browser_hosts(self) -> list[str]:
        """Sites the `browser` skill opens without asking the person first; `.example.com` covers its subdomains too."""
        return [host.strip().lower() for host in self._strings("browser_hosts")]

    def direct_push_repos(self) -> set[str]:
        """`owner/name` of repositories that keep pushing to their default branch; the review gate leaves their
        pushes and PRs alone. The GitHub topic agent-direct-push does the same from the repository's side. Lowercase."""
        return {repo.strip().lower() for repo in self._strings("direct_push_repos")}

    def root_commands(self) -> list[list[str]]:
        """Commands that print a working-copy root, tried after `git rev-parse --show-toplevel`."""
        value = self.data.get("root_commands")
        if not isinstance(value, list):
            return []
        return [command for command in value if isinstance(command, list) and command and all(isinstance(word, str) for word in command)]
