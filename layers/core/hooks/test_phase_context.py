"""Behaviour of phase_context.py: which phase rules a hook event brings into the context, and when.

Run: python3 -m unittest discover -s layers/core/hooks -p 'test_*.py'
Ledgers and phase files go to a temporary directory: the core phase files of this repository plus a sample
workplace phase; workplace behaviour is tested on a sample hook configuration (WORKPLACE).
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest  # noqa: E402

import phase_context  # noqa: E402
from hook_config import HookConfig  # noqa: E402

CORE_PHASES = Path(__file__).resolve().parent.parent / "phases"
WORKPLACE_ROOT = Path("/tmp/workplace-root")
WORKPLACE = {
    "workplace_roots": [str(WORKPLACE_ROOT)],
    "workplace_programs": ["vcsx"],
    "workplace_skill_prefixes": ["corp-"],
    "publish_programs": {"vcsx": [["commit"], ["push"], ["pr", "create"]]},
}
PHASE_HEADER = re.compile(r"phases/(\w+)\.md:")


class HookSession:
    """One agent of one session sending hook events."""

    def __init__(self, session_id: str = "session-a", agent_id: str | None = None, cwd: str = "/tmp"):
        self.session_id = session_id
        self.agent_id = agent_id
        self.cwd = cwd

    def send(self, event: str, **fields) -> dict | None:
        payload = {"hook_event_name": event, "session_id": self.session_id, "cwd": self.cwd, **fields}
        if self.agent_id:
            payload["agent_id"] = self.agent_id
        return phase_context.PhaseContext(payload).answer()

    def tool(self, tool_name: str, **tool_input) -> dict | None:
        return self.send("PreToolUse", tool_name=tool_name, tool_input=tool_input)

    def bash(self, command: str) -> dict | None:
        return self.tool("Bash", command=command)


class Answer:
    """Reads a hook answer the way Claude Code does."""

    def __init__(self, answer: dict | None):
        self.output = (answer or {}).get("hookSpecificOutput", {})

    @property
    def silent(self) -> bool:
        return not self.output

    @property
    def denied(self) -> bool:
        return self.output.get("permissionDecision") == "deny"

    @property
    def text(self) -> str:
        return self.output.get("additionalContext") or self.output.get("permissionDecisionReason") or ""

    @property
    def phases(self) -> list[str]:
        return PHASE_HEADER.findall(self.text)


class PhaseContextTestCase(HermeticTest):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="phase-ledgers-")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.ledgers = root / "ledgers"
        self.ledgers.mkdir()
        phases = root / "phases"
        phases.mkdir()
        for source in CORE_PHASES.glob("*.md"):
            (phases / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        (phases / "corporate.md").write_text("# Workplace phase\n\nCORP-1. Sample workplace rule.\n", encoding="utf-8")
        for patcher in (
            mock.patch.object(phase_context, "LEDGERS", self.ledgers),
            mock.patch.object(phase_context, "PHASES", phases),
            mock.patch.object(phase_context, "HookConfig", lambda: HookConfig(self.workplace())),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def workplace(self) -> dict:
        return WORKPLACE

    def assertPhases(self, answer: dict | None, expected: list[str], denied: bool = False):
        parsed = Answer(answer)
        self.assertEqual(parsed.phases, expected)
        self.assertEqual(parsed.denied, denied)
        for phase in expected:
            self.assertIn((phase_context.PHASES / f"{phase}.md").read_text(encoding="utf-8").strip(), parsed.text)


class PlanAndBuildTest(PhaseContextTestCase):
    def test_prompt_in_plan_mode_brings_plan_rules(self):
        self.assertPhases(HookSession().send("UserPromptSubmit", permission_mode="plan"), ["plan"])

    def test_prompt_outside_plan_mode_is_silent(self):
        self.assertTrue(Answer(HookSession().send("UserPromptSubmit", permission_mode="default")).silent)

    def test_each_edit_tool_starts_build_once_per_session(self):
        for tool_name in ("Edit", "Write", "NotebookEdit"):
            with self.subTest(tool_name=tool_name):
                session = HookSession(session_id=f"session-{tool_name}")
                self.assertPhases(session.tool(tool_name, file_path="/tmp/file.py"), ["build"])
                self.assertTrue(Answer(session.tool(tool_name, file_path="/tmp/file.py")).silent)

    def test_reading_outside_workplace_roots_is_silent(self):
        for tool_name in ("Read", "Grep", "Glob"):
            with self.subTest(tool_name=tool_name):
                self.assertTrue(Answer(HookSession().tool(tool_name, file_path="/tmp/file.py", path="/tmp")).silent)

    def test_approved_plan_brings_build_rules_and_statem_hint(self):
        session = HookSession()
        first = Answer(session.send("PostToolUse", tool_name="ExitPlanMode", tool_input={}))
        self.assertEqual(first.phases, ["build"])
        self.assertIn("statem start", first.text)
        second = Answer(session.send("PostToolUse", tool_name="ExitPlanMode", tool_input={}))
        self.assertEqual(second.phases, [])
        self.assertIn("statem start", second.text)

    def test_other_post_tool_events_are_silent(self):
        self.assertTrue(Answer(HookSession().send("PostToolUse", tool_name="Edit", tool_input={})).silent)


class LedgerScopeTest(PhaseContextTestCase):
    def test_subagent_and_other_session_get_rules_of_their_own(self):
        HookSession().tool("Edit", file_path="/tmp/file.py")
        self.assertPhases(HookSession(agent_id="agent-1").tool("Edit", file_path="/tmp/file.py"), ["build"])
        self.assertPhases(HookSession(session_id="session-b").tool("Edit", file_path="/tmp/file.py"), ["build"])

    def test_compaction_forgets_shown_phases(self):
        session = HookSession()
        session.tool("Edit", file_path="/tmp/file.py")
        session.send("SessionStart", source="compact")
        self.assertPhases(session.tool("Edit", file_path="/tmp/file.py"), ["build"])

    def test_resume_keeps_shown_phases(self):
        session = HookSession()
        session.tool("Edit", file_path="/tmp/file.py")
        session.send("SessionStart", source="resume")
        self.assertTrue(Answer(session.tool("Edit", file_path="/tmp/file.py")).silent)

    def test_startup_prunes_only_stale_ledgers(self):
        HookSession(session_id="stale").tool("Edit", file_path="/tmp/file.py")
        HookSession(session_id="fresh").tool("Edit", file_path="/tmp/file.py")
        stale = self.ledgers / "stale-main.json"
        old = time.time() - phase_context.LEDGER_TTL_SECONDS - 60
        os.utime(stale, (old, old))
        HookSession(session_id="new").send("SessionStart", source="startup")
        self.assertFalse(stale.exists())
        self.assertTrue((self.ledgers / "fresh-main.json").exists())

    def test_unsafe_session_id_stays_inside_ledger_directory(self):
        HookSession(session_id="../../escape").tool("Edit", file_path="/tmp/file.py")
        self.assertEqual([path.name for path in self.ledgers.iterdir()], ["escape-main.json"])

    def test_corrupt_ledger_counts_as_empty(self):
        (self.ledgers / "session-a-main.json").write_text("not json", encoding="utf-8")
        self.assertPhases(HookSession().tool("Edit", file_path="/tmp/file.py"), ["build"])


class ReviewAndCorporateTest(PhaseContextTestCase):
    def test_review_skills_bring_review_rules(self):
        for skill in ("code-review", "security-review", "review-pr"):
            with self.subTest(skill=skill):
                self.assertPhases(HookSession(session_id=skill).tool("Skill", skill=skill), ["review"])

    def test_workplace_skill_brings_corporate_and_publish_rules(self):
        self.assertPhases(HookSession().tool("Skill", skill="corp-tracker"), ["corporate", "publish"])

    def test_other_skill_is_silent(self):
        self.assertTrue(Answer(HookSession().tool("Skill", skill="simplify")).silent)

    def test_file_tools_under_workplace_roots_bring_corporate_rules(self):
        cases = [
            ("Read", {"file_path": str(WORKPLACE_ROOT / "junk" / "a.py")}, "/tmp"),
            ("Grep", {"path": str(WORKPLACE_ROOT / "junk")}, "/tmp"),
            ("Glob", {"pattern": "*.py"}, str(WORKPLACE_ROOT / "junk")),
            ("Read", {"file_path": str(WORKPLACE_ROOT) + "-TICKET-1/a.py"}, "/tmp"),
        ]
        for index, (tool_name, tool_input, cwd) in enumerate(cases):
            with self.subTest(tool_name=tool_name, tool_input=tool_input, cwd=cwd):
                answer = HookSession(session_id=f"corp-{index}", cwd=cwd).tool(tool_name, **tool_input)
                self.assertPhases(answer, ["corporate", "publish"])

    def test_edit_under_workplace_root_brings_build_and_corporate_rules(self):
        answer = HookSession().tool("Edit", file_path=str(WORKPLACE_ROOT / "junk" / "a.py"))
        self.assertPhases(answer, ["build", "corporate", "publish"])

    def test_workplace_program_anywhere_brings_corporate_rules(self):
        self.assertPhases(HookSession().bash("vcsx status"), ["corporate", "publish"])

    def test_bash_under_workplace_root_brings_corporate_rules(self):
        self.assertPhases(HookSession(cwd=str(WORKPLACE_ROOT / "junk")).bash("ls"), ["corporate", "publish"])
        self.assertPhases(HookSession(session_id="cd").bash(f"cd {WORKPLACE_ROOT.as_posix()}/junk && ls"), ["corporate", "publish"])


class ComparablePathTest(HermeticTest):
    def test_windows_spellings_meet(self):
        with mock.patch.object(phase_context.os, "name", "nt"):
            self.assertEqual(phase_context.comparable_path("C:\\Work\\Repo"), "c:/work/repo")
            self.assertEqual(phase_context.comparable_path("/c/Work/repo/x"), "c:/work/repo/x")

    @unittest.skipIf(sys.version_info < (3, 12), "pathlib picks WindowsPath when os.name is patched before 3.12")
    def test_git_bash_file_path_meets_a_windows_root(self):
        router = phase_context.PhaseRouter({"hook_event_name": "PreToolUse", "tool_name": "Read", "cwd": "/tmp",
                                            "tool_input": {"file_path": "/c/Work/repo/x.py"}},
                                           HookConfig({"workplace_roots": ["C:\\Work"]}))
        with mock.patch.object(phase_context.os, "name", "nt"):
            self.assertTrue(router._corporate_path(router._tool_paths()))

    def test_posix_paths_keep_their_case_and_backslashes(self):
        with mock.patch.object(phase_context.os, "name", "posix"):
            self.assertEqual(phase_context.comparable_path("/Work/Repo"), "/Work/Repo")
            self.assertEqual(phase_context.comparable_path("/work\\x"), "/work\\x")


class CoreOnlyTest(PhaseContextTestCase):
    """Without a workplace layer nothing is workplace work and its phase file is absent."""

    def workplace(self) -> dict:
        return {}

    def test_former_workplace_signals_are_ordinary_work(self):
        self.assertTrue(Answer(HookSession().tool("Skill", skill="corp-tracker")).silent)
        self.assertTrue(Answer(HookSession(session_id="b").bash("vcsx status")).silent)
        self.assertTrue(Answer(HookSession(session_id="c", cwd=str(WORKPLACE_ROOT)).bash("ls")).silent)

    def test_workplace_publishing_command_is_not_a_publication(self):
        self.assertTrue(Answer(HookSession().bash("vcsx push")).silent)

    def test_missing_phase_file_is_skipped(self):
        (phase_context.PHASES / "corporate.md").unlink()
        with mock.patch.object(phase_context, "HookConfig", lambda: HookConfig(WORKPLACE)):
            self.assertPhases(HookSession(session_id="d").tool("Skill", skill="corp-x"), ["publish"])


class PublishTest(PhaseContextTestCase):
    def test_first_publishing_command_brings_the_rules_without_a_refusal(self):
        commands = [
            "git commit -m 'Fix'",
            "git push origin main",
            "gh pr create --title x --body-file /tmp/body.md",
            "gh pr ready 12",
            "gh pr merge 12",
            "cd /tmp/repo && git commit -m x",
            "GIT_EDITOR=true git commit",
        ]
        for index, command in enumerate(commands):
            with self.subTest(command=command):
                session = HookSession(session_id=f"publish-{index}")
                self.assertPhases(session.bash(command), ["publish", "review"])
                self.assertTrue(Answer(session.bash(command)).silent)

    def test_publishing_from_powershell_brings_the_rules(self):
        for index, command in enumerate(("git commit -m x", "if ($?) { git.exe push origin topic }", "git.exe -C src commit -m x",
                                         "git -C (Resolve-Path src) push origin topic", "gh -R o/r pr create --fill",
                                         "gh pr -R o/r create --fill")):
            with self.subTest(command=command):
                self.assertPhases(HookSession(session_id=f"ps-{index}").tool("PowerShell", command=command), ["publish", "review"])

    @unittest.skipUnless(os.name == "nt", "program names have no case on Windows only")
    def test_a_workplace_program_is_known_in_any_case(self):
        config = HookConfig({**WORKPLACE, "workplace_programs": ["VcsX"], "publish_programs": {"VcsX": [["push"]]}})
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": "/tmp", "tool_input": {"command": "vcsx push"}}
        router = phase_context.PhaseRouter(payload)
        router.config = config
        self.assertEqual(router._bash(), (True, True))

    def test_workplace_publishing_brings_the_corporate_rules(self):
        for index, command in enumerate(("vcsx commit -m x", "vcsx push", "vcsx pr create")):
            with self.subTest(command=command):
                answer = HookSession(session_id=f"vcsx-{index}").bash(command)
                self.assertPhases(answer, ["corporate", "publish", "review"])

    def test_publishing_after_publish_rules_were_shown_is_not_denied(self):
        session = HookSession()
        session.tool("Skill", skill="corp-tracker")
        answer = session.bash("git commit -m x")
        self.assertPhases(answer, ["review"], denied=False)

    def test_non_publishing_commands_are_silent(self):
        commands = [
            "git status",
            "git log --oneline -5",
            "gh pr view 12",
            "echo 'git push origin main'",
            "git commit-tree HEAD^{tree}",
            "cat <<'EOF'\ngit push\nEOF",
        ]
        for index, command in enumerate(commands):
            with self.subTest(command=command):
                self.assertTrue(Answer(HookSession(session_id=f"quiet-{index}").bash(command)).silent)

    def test_commit_message_mentioning_push_is_a_commit_only(self):
        answer = HookSession().bash("git commit -m \"$(cat <<'EOF'\nPrepare vcsx push\nEOF\n)\"")
        self.assertPhases(answer, ["publish", "review"])


class EntryPointTest(PhaseContextTestCase):
    def run_main(self, stdin: str, environ: dict[str, str] | None = None) -> tuple[int, str]:
        stdout = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), mock.patch.object(sys, "stdout", stdout), \
                mock.patch.dict(os.environ, environ or {}):
            if "REVIEW_CHILD" not in (environ or {}):
                os.environ.pop("REVIEW_CHILD", None)  # a reviewer runs these tests with it set
            code = phase_context.main()
        return code, stdout.getvalue()

    def test_main_prints_answer_as_json(self):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {}, "session_id": "main"}
        code, output = self.run_main(json.dumps(payload))
        self.assertEqual(code, 0)
        self.assertEqual(Answer(json.loads(output)).phases, ["build"])

    def test_review_child_is_silent(self):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {}, "session_id": "child"}
        self.assertEqual(self.run_main(json.dumps(payload), {"REVIEW_CHILD": "1"}), (0, ""))

    def test_broken_input_fails_open(self):
        code, output = self.run_main("{not json")
        self.assertEqual(code, 0)
        answer = json.loads(output)
        self.assertNotIn("hookSpecificOutput", answer)
        self.assertIn("failed open", answer["systemMessage"])

    def test_unreadable_phase_file_fails_open(self):
        (phase_context.PHASES / "publish.md").write_bytes(b"\xff\xfe not utf-8")
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git push"}}
        code, output = self.run_main(json.dumps({**payload, "session_id": "unreadable"}))
        self.assertEqual(code, 0)
        self.assertIn("failed open", json.loads(output)["systemMessage"])

    def test_empty_input_is_silent(self):
        self.assertEqual(self.run_main(""), (0, ""))


if __name__ == "__main__":
    unittest.main()
