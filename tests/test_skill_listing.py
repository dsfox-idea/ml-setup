"""Skills Claude has not called for 30 days are listed by name only, and get their description back once called."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))

from test_dry_run import DryRunTest  # noqa: E402
from test_resilience import ResilienceBase  # noqa: E402
from test_support import HermeticTest  # noqa: E402

from ml_setup.skill_listing import SkillListing  # noqa: E402

DAY = 86400


def skill(root: Path, folder: str, name: str | None = None) -> None:
    path = root / "skills" / folder / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name or folder}\ndescription: what {folder} does\n---\nbody\n", encoding="utf-8")


def usage(path: Path, days_ago: dict[str, float]) -> None:
    """Claude Code's counters: each skill last called that many days ago."""
    now = time.time()
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"numStartups": 3}
    data["skillUsage"] = {name: {"usageCount": 1, "lastUsedAt": int((now - days * DAY) * 1000)}
                          for name, days in days_ago.items()}
    path.write_text(json.dumps(data), encoding="utf-8")


class SkillListingTest(HermeticTest):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for folder in ("recent", "old", "never", "nested"):
            skill(self.root, folder)
        skill(self.root, "renamed-folder", "renamed")
        skill(self.root, "dotted", "has.dot")
        self.claude_json = self.root / "claude.json"
        usage(self.claude_json, {"recent": 2, "old": 40, "group:nested": 1, "renamed": 45})

    def listing(self) -> SkillListing:
        return SkillListing(self.root, self.claude_json)

    def test_skills_not_called_for_30_days_or_never_are_rare(self):
        self.assertEqual(self.listing().rare(), ["never", "old", "renamed"])

    def test_the_persons_own_overrides_stay_and_the_setups_own_are_kept_up_to_date(self):
        listing = self.listing()
        self.assertEqual(listing.desired({"never": "off"}, ours=set()),
                         {"skillOverrides": {"old": "name-only", "renamed": "name-only"}})
        self.assertEqual(listing.desired({"never": "name-only"}, ours={"never"})["skillOverrides"]["never"], "name-only")
        self.assertNotIn("old", listing.desired({}, ours=set(), installed=frozenset({"old"}))["skillOverrides"])
        usage(self.claude_json, {"recent": 2, "old": 1, "never": 1, "renamed": 1, "nested": 1})
        self.assertEqual(self.listing().desired({}, ours=set()), {})

    def test_unreadable_usage_counts_as_never_called(self):
        self.claude_json.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.listing().rare(), ["nested", "never", "old", "recent", "renamed"])


class SkillListingRunTest(ResilienceBase):
    """The whole setup: install, a later run after a call, the person's choice, uninstall, dry run."""

    ANSWERS = DryRunTest.ANSWERS
    run_cli = DryRunTest.run_cli
    snapshot = DryRunTest.snapshot

    def overrides(self) -> dict:
        path = self.home / ".claude" / "settings.json"
        return json.loads(path.read_text(encoding="utf-8")).get("skillOverrides", {}) if path.is_file() else {}

    def prepare(self) -> None:
        self.fresh()
        for folder in ("fresh-one", "old-one", "mine"):
            skill(self.home / ".claude", folder)
        usage(self.home / ".claude.json", {"fresh-one": 1})
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"skillOverrides": {"mine": "off"}}),
                                                             encoding="utf-8")

    def test_install_collapses_rare_skills_a_call_gives_the_description_back_uninstall_restores(self):
        self.prepare()
        code, _steps, text = self.run_cli("install", dry_run=False)
        self.assertEqual(code, 0, text)
        overrides = self.overrides()
        self.assertEqual((overrides.get("old-one"), overrides.get("mine")), ("name-only", "off"))
        self.assertNotIn("fresh-one", overrides)
        self.assertNotIn("use-statem", overrides, "the setup's own skill")
        usage(self.home / ".claude.json", {"fresh-one": 1, "old-one": 0})
        code, _steps, text = self.run_cli("install", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertNotIn("old-one", self.overrides())
        code, _steps, text = self.run_cli("uninstall", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.overrides(), {"mine": "off"})

    def test_answering_no_gives_every_description_back(self):
        self.prepare()
        self.run_cli("install", dry_run=False)
        self.assertEqual(self.overrides().get("old-one"), "name-only")
        code, _steps, text = self.run_cli("install", dry_run=False,
                                          answers_extra={"change": ["skills"], "compact_skills": "no"})
        self.assertEqual(code, 0, text)
        self.assertEqual(self.overrides(), {"mine": "off"})

    def test_a_dry_run_writes_nothing(self):
        self.prepare()
        before = self.snapshot()
        code, _steps, text = self.run_cli("install", dry_run=True)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.snapshot(), before)
