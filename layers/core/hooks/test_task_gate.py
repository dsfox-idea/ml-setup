"""task_gate.py: the person approves the spec and the plan, and only then the agent edits a working copy."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest  # noqa: E402

import review_evidence  # noqa: E402
import task_gate  # noqa: E402
from task_run import TaskRun  # noqa: E402


class TaskGateTest(HermeticTest):
    real_programs = ("git",)

    def setUp(self):
        super().setUp()
        temp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, temp, True)  # rm is not a program on Windows
        self.repo = temp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True, timeout=30)
        self.state = temp / "state"
        patcher = mock.patch.dict(os.environ, {"STATEM_STATE_DIR": str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.outside = temp / "notes.txt"

    def start_run(self, spec: str | None = "goal\n", plan: str | None = "steps\n") -> TaskRun:
        directory = self.state / "runs" / "task"
        directory.mkdir(parents=True)
        (self.state / "active_run").write_text("task", encoding="utf-8")
        if spec is not None:
            (directory / "spec.md").write_text(spec, encoding="utf-8")
        if plan is not None:
            (directory / "plan.md").write_text(plan, encoding="utf-8")
        return TaskRun(directory)

    def decide(self, payload: dict) -> dict | None:
        return task_gate.decide({"cwd": str(self.repo), **payload})

    def edit(self, path: Path | None = None) -> dict | None:
        return self.decide({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                            "tool_input": {"file_path": str(path or self.repo / "a.py")}})

    def patch(self, name: str = "a.py") -> dict | None:
        return self.decide({"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                            "tool_input": {"command": f"*** Begin Patch\n*** Update File: {name}\n@@\n-a\n+b\n*** End Patch"}})

    def denied(self, answer: dict | None) -> bool:
        return bool(answer) and answer["hookSpecificOutput"]["permissionDecision"] == "deny"

    def claude_answer(self, header: str, answer: str) -> dict | None:
        question = f"{header}: утверждаешь?"
        return self.decide({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion",
                            "tool_input": {"questions": [{"question": question, "header": header, "options": []}]},
                            "tool_response": {"answers": {question: answer}}})

    def codex_answer(self, header: str, answer: str) -> dict | None:
        return self.decide({"hook_event_name": "PostToolUse", "tool_name": "request_user_input",
                            "tool_input": {"questions": [{"id": "approve", "header": header, "question": "?", "options": []}]},
                            "tool_response": json.dumps({"answers": {"approve": {"answers": [answer]}}})})

    def test_an_edit_needs_a_run_with_an_approved_spec_and_plan_in_both_harnesses(self):
        self.assertTrue(self.denied(self.edit()), "no run")
        self.assertTrue(self.denied(self.patch()), "no run, Codex")
        self.start_run()
        refusal = self.edit()["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("spec.md, plan.md", refusal)
        self.claude_answer("ТЗ", "Утверждаю")
        self.assertIn("plan.md", self.edit()["hookSpecificOutput"]["permissionDecisionReason"])
        self.claude_answer("План", "Утверждаю")
        self.assertIsNone(self.edit())
        self.assertIsNone(self.patch())

    def test_codex_form_and_the_persons_message_approve_too(self):
        run = self.start_run()
        self.codex_answer("ТЗ", "Утверждаю")
        self.assertTrue(run.approved("spec"))
        self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "Утверждаю план, поехали"})
        self.assertTrue(run.approved("plan"))
        self.assertIsNone(self.patch())

    def answer_spec(self, question: str) -> dict | None:
        return self.decide({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion",
                            "tool_input": {"questions": [{"question": question, "header": "ТЗ", "options": []}]},
                            "tool_response": {"answers": {question: "Утверждаю"}}})

    def test_a_question_that_names_the_run_approves_that_run_only(self):
        session_run = self.start_run()  # the session's project has a run of its own
        root = self.state.parent / "statem"
        first = root / "other-project" / "runs" / "first"
        for run_id in ("first", "second"):  # a second task of that project moved its active marker
            folder = root / "other-project" / "runs" / run_id
            folder.mkdir(parents=True)
            (folder / "state.json").write_text(json.dumps({"current": "spec"}), encoding="utf-8")
            (folder / "spec.md").write_text(f"{run_id}\n", encoding="utf-8")
        (root / "other-project" / "active_run").write_text("second", encoding="utf-8")
        with mock.patch("task_run.STATE_ROOT", root):
            self.answer_spec("ТЗ (runs/first/spec.md): утверждаешь?")
            self.assertTrue(TaskRun(first).approved("spec"))
            message = self.answer_spec("ТЗ (runs/missing/spec.md): утверждаешь?")["systemMessage"]
        self.assertIn("missing", message)
        self.assertFalse(session_run.approved("spec"), "a named run that is not found approves nothing else")

    def test_other_answers_and_other_tools_approve_nothing(self):
        run = self.start_run()
        self.claude_answer("ТЗ", "Нужны правки")
        self.claude_answer("Охват", "Утверждаю")
        self.decide({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "echo Утверждаю"},
                     "tool_response": {"answers": {"ТЗ": "Утверждаю"}}})
        self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "я не утверждаю ТЗ"})
        self.assertFalse(run.approved("spec"))

    def test_only_the_approving_option_approves(self):
        run = self.start_run()
        for partial in ("Утверждаю, но поменяй пункт 3", "Утверждаю (кроме пункта 3)"):
            self.claude_answer("ТЗ", partial)
            self.assertFalse(run.approved("spec"), partial)
        self.claude_answer("ТЗ", "Утверждаю (Recommended)")
        self.assertTrue(run.approved("spec"))

    def test_a_finished_or_cancelled_task_approves_nothing(self):
        run = self.start_run()
        self.claude_answer("ТЗ", "Утверждаю")
        self.claude_answer("План", "Утверждаю")
        self.assertIsNone(self.edit())
        for final in ("report", "cancel"):
            (run.directory / "state.json").write_text(json.dumps({"current": final}), encoding="utf-8")
            with self.subTest(final=final):
                self.assertTrue(self.denied(self.edit()))

    def test_a_transition_check_reads_the_run_statem_names(self):
        self.start_run()
        other = self.state / "runs" / "other"
        other.mkdir()
        (other / "no-spec.json").write_text(json.dumps({"reason": "rename"}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(review_evidence.main(["approved", "spec", "--repo", str(self.repo)]), 1)
            with mock.patch.dict(os.environ, {"STATEM_RUN_ID": "other"}):
                self.assertEqual(review_evidence.main(["approved", "spec", "--repo", str(self.repo)]), 0)

    def test_an_edit_of_the_spec_after_approval_closes_the_gate(self):
        run = self.start_run()
        self.claude_answer("ТЗ", "Утверждаю")
        self.claude_answer("План", "Утверждаю")
        self.assertIsNone(self.edit())
        run.path("spec").write_text("another goal\n", encoding="utf-8")
        self.assertTrue(self.denied(self.edit()))

    def test_a_missing_spec_cannot_be_approved(self):
        run = self.start_run(spec=None)
        message = self.claude_answer("ТЗ", "Утверждаю")["systemMessage"]
        self.assertIn("spec.md", message)
        self.assertFalse(run.approved("spec"))

    def test_a_change_that_keeps_behaviour_is_declared_and_passes(self):
        self.start_run(spec=None, plan=None)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(review_evidence.main(["approved", "spec", "--repo", str(self.repo)]), 1)
            self.assertEqual(review_evidence.main(["no-spec", "rename a variable", "--repo", str(self.repo)]), 0)
            self.assertEqual(review_evidence.main(["approved", "spec", "--repo", str(self.repo)]), 0)
        self.assertIsNone(self.edit())

    def test_files_outside_working_copies_and_agent_homes_are_not_gated(self):
        self.assertIsNone(self.edit(self.outside))
        self.assertIsNone(self.edit(self.state / "runs" / "task" / "spec.md"))
        home_repo = Path.home() / ".claude"
        home_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=home_repo, check=True, timeout=30)
        self.assertIsNone(self.edit(home_repo / "CLAUDE.md"))

    def test_receipts_and_run_records_are_not_edited_by_hand(self):
        run = self.start_run()
        for path in (Path.home() / ".claude" / "review-gate" / "receipts" / "review" / "x.json", run.directory / "approvals.json",
                     run.directory / "no-spec.json"):
            with self.subTest(path=path.name):
                self.assertTrue(self.denied(self.edit(path)))
        self.assertIsNone(self.edit(run.directory / "spec.md"), "the spec is the agent's to write")

    def test_the_hook_fails_open(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(task_gate, "decide", side_effect=RuntimeError("bug")), \
                mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            task_gate.main()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("bug", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
