"""Skills Claude has not called for 30 days are listed by name only, and get their description back once called."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))

import test_dry_run  # noqa: E402  (the module, not its class: unittest would run that class here again)
from test_resilience import ResilienceBase  # noqa: E402
from test_support import HermeticTest  # noqa: E402

from unittest import mock  # noqa: E402

from ml_setup.installer import Installer  # noqa: E402
from ml_setup.skill_listing import SkillListing, display_name  # noqa: E402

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

    def test_skills_not_called_for_30_days_or_never_are_rare_by_folder(self):
        # A call counts under the folder's name or the frontmatter's; `group:nested` is another skill's.
        self.assertEqual(self.listing().rare(), ["dotted", "nested", "never", "old", "renamed-folder"])

    def test_the_persons_own_overrides_stay_and_the_setups_own_are_kept_up_to_date(self):
        listing = self.listing()
        self.assertEqual(listing.desired({"never": "off", "nested": "off", "dotted": "off"}, ours=set()),
                         {"skillOverrides": {"old": "name-only", "renamed-folder": "name-only"}})
        self.assertEqual(listing.desired({"never": "name-only"}, ours={"never"})["skillOverrides"]["never"], "name-only")
        self.assertNotIn("old", listing.desired({}, ours=set(), kept=frozenset({"old"}))["skillOverrides"])
        usage(self.claude_json, {"recent": 2, "old": 1, "never": 1, "renamed": 1, "nested": 1, "dotted": 1})
        self.assertEqual(self.listing().desired({}, ours=set()), {})

    def test_the_display_name_comes_from_the_frontmatter_only(self):
        path = self.root / "skills" / "folder" / "SKILL.md"
        path.parent.mkdir(parents=True)
        for text, name in (("---\ndescription: d\n---\nname: body-example\n", None),
                           ("---\nname: real # a comment\n---\n", "real"), ("---\nname: 'quoted'\n---\n", "quoted"),
                           ('---\nname: "build # demo"\n---\n', None), ("no frontmatter\nname: x\n", None)):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                self.assertEqual(display_name(path), name)

    def test_a_call_counts_only_under_the_skills_own_names(self):
        skill(self.root, "team-build", "team:build")
        skill(self.root, "build")
        skill(self.root, "local")
        usage(self.claude_json, {"team:build": 1, "group:build": 1, "plugin:local": 1})
        rare = self.listing().rare()
        self.assertNotIn("team-build", rare)
        self.assertIn("build", rare)
        self.assertIn("local", rare)

    def test_exactly_30_days_is_rare(self):
        now = 4_000_000.0
        usage(self.claude_json, {})
        self.claude_json.write_text(json.dumps({"skillUsage": {"recent": {"lastUsedAt": (now - 30 * DAY) * 1000}}}))
        self.assertIn("recent", SkillListing(self.root, self.claude_json, now=now).rare())

    def test_overrides_that_are_not_an_object_are_an_error_that_names_them(self):
        for wrong in (["off"], []):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "skillOverrides"):
                self.listing().desired(wrong, ours=set())

    def test_unreadable_counters_tell_no_skill_rare(self):
        self.claude_json.write_text("{not json", encoding="utf-8")
        self.assertFalse(self.listing().available())
        self.assertEqual(self.listing().rare(), [])
        (self.root / "skills" / "ghost").mkdir()
        (self.root / "skills" / "ghost" / "SKILL.md").symlink_to(self.root / "missing.md")
        self.assertNotIn("ghost", self.listing().names())
        self.claude_json.unlink()
        self.assertTrue(self.listing().available(), "no file: no call counted yet")
        self.assertIn("recent", self.listing().rare())


class SkillListingRunTest(ResilienceBase):
    """The whole setup: install, a later run after a call, the person's choice, uninstall, dry run."""

    ANSWERS = test_dry_run.DryRunTest.ANSWERS
    run_cli = test_dry_run.DryRunTest.run_cli
    snapshot = test_dry_run.DryRunTest.snapshot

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

    def test_a_persons_off_over_the_setups_name_only_stays_and_status_reports_it(self):
        self.prepare()
        self.run_cli("install", dry_run=False)
        path = self.home / ".claude" / "settings.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["skillOverrides"]["old-one"] = "off"
        path.write_text(json.dumps(data), encoding="utf-8")
        _code, _steps, text = self.run_cli("status", dry_run=False)
        self.assertIn("skillOverrides.old-one", text)
        code, _steps, text = self.run_cli("install", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.overrides().get("old-one"), "off")
        self.run_cli("uninstall", dry_run=False)
        self.assertEqual(self.overrides().get("old-one"), "off")

    def test_a_run_stopped_before_settings_are_written_gives_the_description_back_next_time(self):
        self.prepare()
        self.run_cli("install", dry_run=False)
        self.assertEqual(self.overrides().get("old-one"), "name-only")
        usage(self.home / ".claude.json", {"fresh-one": 1, "old-one": 0})
        real = Installer._save_json

        def stopped(installer, document, label, kind):
            if "skillOverrides" in document.original and "old-one" not in json.dumps(document.data):
                raise OSError("the run was killed")
            return real(installer, document, label, kind)

        with mock.patch.object(Installer, "_save_json", stopped):
            self.run_cli("install", dry_run=False)
        self.assertEqual(self.overrides().get("old-one"), "name-only")
        code, _steps, text = self.run_cli("install", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertNotIn("old-one", self.overrides())

    def layer(self, files: bool = False, settings: dict | None = None) -> None:
        """An extra layer: a skill whose name differs from its folder, and its own Claude settings."""
        root = self.home / "layer"
        if files:
            skill(root, "folder", "alias")
            skill(self.home / ".claude", "folder", "alias")
        manifest = {"name": "extra", "files": [{"from": "skills", "to": "claude:skills"}] if files else []}
        if settings:
            manifest["settings"] = {"claude": settings}
        (root / "layer.json").parent.mkdir(parents=True, exist_ok=True)
        (root / "layer.json").write_text(json.dumps(manifest), encoding="utf-8")
        profile = self.full_profile()
        profile.layers = [str(root)]
        profile.save(self.layout.config_dir)

    def test_a_layers_own_skill_and_override_are_kept_and_a_dry_run_plans_the_same(self):
        self.prepare()
        self.layer(files=True, settings={"skillOverrides": {"old-one": "off"}})
        planned = [status for key, status, _changes in self.run_cli("install", dry_run=True)[1] if key == "skills"]
        code, steps, text = self.run_cli("install", dry_run=False)
        self.assertEqual(code, 0, text)
        self.assertEqual(planned, [status for key, status, _changes in steps if key == "skills"])
        self.assertNotIn("folder", self.overrides())
        self.assertNotIn("alias", self.overrides())
        self.assertEqual(self.overrides().get("old-one"), "off")

    def test_overrides_that_are_not_an_object_stop_the_step_with_their_name(self):
        self.prepare()
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"skillOverrides": []}), encoding="utf-8")
        code, _steps, text = self.run_cli("install", dry_run=False)
        self.assertNotEqual(code, 0)
        self.assertIn("skillOverrides", text)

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


if __name__ == "__main__":
    unittest.main()
