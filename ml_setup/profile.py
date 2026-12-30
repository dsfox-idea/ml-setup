"""The person's answers, kept between runs so a second run only asks what they want to change."""

from __future__ import annotations

import json
import shlex
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

AGENTS = ("claude", "codex")
SKIPPABLE_STEPS = ("plugins", "statem", "logins", "gh", "layer_commands")
RETIRED_STEPS = ("codex_security",)  # steps the setup no longer has: a saved choice of them is dropped
ADDRESS_FORMS = ("male", "female", "neutral")
LANGUAGES = ("ru", "en")
PERMISSION_MODES = ("auto", "default")
# The original mode field belongs to Claude Code, including in older profiles.
MODES = ("classic", "native", "fast")  # fast is native without pull requests
REPOSITORY = Path(__file__).resolve().parent.parent


def setup_command() -> str:
    """How the /mode skill calls this copy of the setup."""
    if sys.platform == "win32":
        return f'powershell -NoProfile -ExecutionPolicy Bypass -File "{(REPOSITORY / "setup.ps1").as_posix()}"'
    return shlex.quote((REPOSITORY / "setup.sh").as_posix())


@dataclass
class Profile:
    agents: list[str] = field(default_factory=list)
    # The language of the wizard and of the installed rules; a profile saved before the choice existed is Russian.
    language: str = "ru"
    name: str = ""
    personal_email: str = ""
    work_email: str = ""
    address_form: str = "neutral"
    github_mcp: bool = True
    permission_mode: str = "auto"
    # Skills not called for 30 days are listed to Claude by name only (skill_listing.py).
    compact_skills: bool = True
    layers: list[str] = field(default_factory=list)
    layer_answers: dict[str, dict[str, str]] = field(default_factory=dict)
    # Optional steps the person chose to skip: plugins, logins, gh.
    skipped_steps: list[str] = field(default_factory=list)
    # MCP servers of the catalog the person does not want; one added to the catalog later is connected.
    skipped_mcp: list[str] = field(default_factory=list)
    # Servers of the layers the person was asked about: one a layer brings later is asked about too, not just connected.
    asked_mcp: list[str] = field(default_factory=list)
    # Whether code written in Claude Code may go to Codex for a review, and code written in Codex to Claude. None: not
    # asked yet, as in a profile from before the question; until the person answers, the code goes nowhere.
    other_vendor_review: bool | None = None
    # A new install is native; a profile saved without the field was classic (load).
    mode: str = "native"
    codex_mode: str = "native"

    FILE = "profile.json"

    def validate(self) -> None:
        unknown = [agent for agent in self.agents if agent not in AGENTS]
        if unknown or not self.agents:
            raise ValueError(f"agents must be a non-empty subset of {AGENTS}, got {self.agents}")
        if self.language not in LANGUAGES:
            raise ValueError(f"language must be one of {LANGUAGES}")
        if self.address_form not in ADDRESS_FORMS:
            raise ValueError(f"address_form must be one of {ADDRESS_FORMS}")
        if self.permission_mode not in PERMISSION_MODES:
            raise ValueError(f"permission_mode must be one of {PERMISSION_MODES}")
        if not self.name.strip() or "@" not in self.personal_email:
            raise ValueError("name and personal_email are required")
        if self.work_email and "@" not in self.work_email:
            raise ValueError("work_email must be an address or empty")
        if self.mode not in MODES or self.codex_mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        if not isinstance(self.other_vendor_review, bool | None):
            raise ValueError("other_vendor_review must be true, false or null")
        if not set(self.skipped_steps) <= set(SKIPPABLE_STEPS):
            raise ValueError(f"skipped_steps must be a subset of {SKIPPABLE_STEPS}")

    def uses(self, agent: str) -> bool:
        return agent in self.agents

    def mode_of(self, agent: str) -> str:
        return self.codex_mode if agent == "codex" else self.mode

    @property
    def needs_statem(self) -> bool:
        """The rules, hooks and gates of classic work through StateM; native and fast do without it."""
        return any(self.mode_of(agent) == "classic" for agent in self.agents)

    @property
    def skips_statem(self) -> bool:
        return "statem" in self.skipped_steps and not self.needs_statem

    @classmethod
    def load(cls, directory: Path) -> "Profile | None":
        path = directory / cls.FILE
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {key: value for key, value in data.items() if key in cls.__dataclass_fields__}
        # Saved before the modes (mode) or before Codex had one (codex_mode): those installs were classic.
        known.setdefault("mode", "classic")
        known.setdefault("codex_mode", "classic")
        if isinstance(known.get("skipped_steps"), list):
            known["skipped_steps"] = [step for step in known["skipped_steps"] if step not in RETIRED_STEPS]
        return cls(**known)

    @classmethod
    def from_answers(cls, data: dict) -> "Profile":
        unknown = sorted(set(data) - set(cls.__dataclass_fields__))
        if unknown:
            raise ValueError(f"unknown profile fields: {unknown}")
        return cls(**data)

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        partial = directory / (self.FILE + ".part")  # whole or not at all: a cut profile would not load
        partial.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        partial.replace(directory / self.FILE)

    def template_vars(self) -> dict[str, str]:
        """Values the rule templates of the layers use."""
        if self.work_email:
            identity = (f"All Git operations use the name {self.name}. For work projects, use the work email "
                        f"{self.work_email} for both author and committer. For personal projects, use {self.personal_email}.")
        else:
            identity = f"All Git operations use the name {self.name} and the email {self.personal_email}."
        about = {
            "male": "# D. О пользователе\n\n42. Пользователь — мужчина. В русском обращайся к нему в мужском роде («ты прав», «ты сделал»).\n\n",
            "female": "# D. О пользователе\n\n42. Пользователь — женщина. В русском обращайся к ней в женском роде («ты права», «ты сделала»).\n\n",
            "neutral": "",
        }[self.address_form] if self.language == "ru" else ""  # the address form is a matter of Russian grammar
        # The native rules number their own sections: the same address rule follows their git rule (47).
        native_address = about.replace("# D. О пользователе\n\n42. ", "48. ").rstrip("\n") + "\n" if about else ""
        return {"setup_command": setup_command(), "git_identity_rule": identity, "about_user_section": about, "native_address_rule": native_address,
                "other_vendor_review": "yes" if self.other_vendor_review else "",
                "name": self.name, "personal_email": self.personal_email, "work_email": self.work_email}
