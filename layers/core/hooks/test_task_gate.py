"""task_gate.py: the person approves the plan together with the spec once, and only then the agent edits a working copy."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest  # noqa: E402

import review_evidence  # noqa: E402
import task_gate  # noqa: E402
import task_run  # noqa: E402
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

    def test_one_approval_of_the_plan_opens_the_gate_in_both_harnesses(self):
        self.assertTrue(self.denied(self.edit()), "no run")
        self.assertTrue(self.denied(self.patch()), "no run, Codex")
        run = self.start_run()
        refusal = self.edit()["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("runs/task/plan.md", refusal)
        self.claude_answer("План", "Утверждаю")
        self.assertTrue(run.approved("spec") and run.approved("plan"), "one answer approves both files")
        self.assertIsNone(self.edit())
        self.assertIsNone(self.patch())

    def test_no_approval_for_unbound_choices_or_conditional_messages(self):
        run = self.start_run()
        (run.directory / "state.json").write_text(json.dumps({"current": "plan"}))
        for prompt in ("Утвердить", "Approve", "Reject", "Отклонить", "Утверждаю план только после правки",
                       "approve plan if you fix step 2", "Утверждаю план, но пока ничего не меняй"):
            self.decide({"hook_event_name": "UserPromptSubmit", "prompt": prompt})
            self.assertTrue(self.denied(self.patch()), prompt)

    def show_plan(self, question="Утвердить? (y/yes) / Отклонить (n/no)", body="1. Add tests.\nruns/task/plan.md"):
        self.decide({"hook_event_name": "Stop", "session_id": "chat", "turn_id": "first",
                     "last_assistant_message": f"{body}\n{question}"})

    def reply(self, prompt, session="chat"):
        return self.decide({"hook_event_name": "UserPromptSubmit", "session_id": session,
                            "turn_id": "second", "prompt": prompt})

    def test_short_approval_opens_the_gate_once_for_the_displayed_documents(self):
        run = self.start_run()
        self.show_plan()
        self.reply("y", "another")
        self.assertTrue(self.denied(self.patch()))
        self.reply(" Y ")
        self.assertIsNone(self.patch())
        run.path("plan").write_text("revised")
        self.reply("yes")
        self.assertTrue(self.denied(self.patch()))
        self.show_plan("Approve? (y/yes) / Reject (n/no)")
        self.reply("YeS")
        self.assertIsNone(self.patch())

    def test_only_the_immediate_standalone_answer_counts(self):
        run = self.start_run()
        self.reply("yes")
        for answer in ("n", "NO", "yes but later", "change step two", "ok", ""):
            self.show_plan()
            self.reply(answer)
            self.reply("y")
            self.assertFalse(run.ready_to_edit(), answer)

    def test_short_answers_are_not_claude_or_subagent_approvals(self):
        run = self.start_run()
        self.show_plan()
        for extra in ({}, {"turn_id": "second", "agent_id": "child"}):
            self.decide({"hook_event_name": "UserPromptSubmit", "session_id": "chat", "prompt": "yes", **extra})
            self.assertFalse(run.ready_to_edit())
        self.reply("y")
        self.assertTrue(run.ready_to_edit())

    def test_short_approval_requires_the_same_question_run_and_documents(self):
        run = self.start_run()
        for kind in ("spec", "plan"):
            self.show_plan()
            run.path(kind).write_text("updated")
            self.reply("yes")
            self.assertFalse(run.ready_to_edit())
        for body in ("runs/task/plan.md", "steps\nruns/other/plan.md", "steps"):
            self.show_plan(body=body)
            self.reply("y")
            self.assertFalse(run.ready_to_edit())
        self.show_plan()
        self.show_plan("Continue?")
        self.reply("y")
        self.assertFalse(run.ready_to_edit())
        self.show_plan()
        (self.state / "active_run").write_text("other")
        self.reply("y")
        (self.state / "active_run").write_text("task")
        self.reply("y")
        self.assertFalse(run.ready_to_edit())

    def asked(self, message: str, answer: str, run: TaskRun) -> str:
        """What the person is told after `answer` to a message of Codex; "" when the hook keeps silent. A refusal names
        what to do: the phrase, or the plan again when the person has not seen the one it would approve."""
        self.decide({"hook_event_name": "Stop", "session_id": "chat", "turn_id": "first", "last_assistant_message": message})
        told = (self.reply(answer) or {}).get("systemMessage", "")
        self.assertFalse(told and not run.ready_to_edit() and "утверждаю план" not in told and "план задачи" not in told, f"no way out: {told}")
        return told

    QUESTION = "Утвердить? (y/yes) / Отклонить (n/no)"

    def test_the_agreed_answers_approve_the_shown_plan(self):
        for answer in ("y", "yes", "да", "Да.", "утвердить", "Утверждаю!", "approve", " YES "):
            with self.subTest(answer=answer):
                shutil.rmtree(self.state, ignore_errors=True)
                run = self.start_run()
                self.assertIn("утверждены", self.asked(f"1. Tests.\nruns/task/plan.md\n{self.QUESTION}", answer, run))
                self.assertIsNone(self.patch())

    def test_the_question_and_the_path_are_known_in_any_dress(self):
        def named(path: str, question: str = self.QUESTION, between: str = "") -> str:
            return f"# План\n1. Tests.\n\n{path}\n{between}\n{question}"
        project = self.state.name  # the folder of the project's runs
        for message in (*(named("runs/task/plan.md", question) for question in (
                            f"**{self.QUESTION}**", f"`{self.QUESTION}`", f"> {self.QUESTION}.", self.QUESTION.upper(), "**Approve? (y/yes) / Reject (n/no)**")),
                        *(named(path) for path in (
                            "`runs/task/plan.md`", str(self.state / "runs/task/plan.md"), f"~/.local/state/statem/{project}/runs/task/plan.md",
                            f"[план](file:{self.state}/runs/task/plan.md)", f"План: [runs/task/plan.md]({self.state}/runs/task/plan.md).",
                            "$STATEM_STATE_DIR/runs/task/plan.md", f"C:\\Users\\Me Too\\{project}\\runs\\task\\plan.md")),
                        named("runs/task/plan.md", between="Код пока не меняла.\n"), f"```\n{named('runs/task/plan.md')}\n```"):
            with self.subTest(message=message):
                shutil.rmtree(self.state, ignore_errors=True)
                run = self.start_run()
                self.assertIn("утверждены", self.asked(message, "y", run))

    def test_an_answer_that_is_not_recorded_says_why(self):
        run = self.start_run()
        for message, why in ((f"1. Tests.\n{self.QUESTION}", "нет пути runs/task/plan.md"),
                             (f"1. Tests.\nruns/<id>/plan.md\n{self.QUESTION}", "нет пути runs/task/plan.md"),
                             (f"runs/task/plan.md\n{self.QUESTION}", "нет текста плана"),
                             ("runs/task/plan.md\n" + "Another text.\n" * 9 + self.QUESTION, "нет пути runs/task/plan.md"),
                             (f"1. Tests.\ndocs/reruns/task/plan.md\n{self.QUESTION}", "нет пути runs/task/plan.md"),
                             *((f"1. Tests.\nruns/task/plan.md{more}\n{self.QUESTION}", "нет пути runs/task/plan.md")
                               for more in (".bak", ".old", "~", "_old", "-2", "/x", "%20x", "x")),
                             ("1. Tests.\nruns/task/plan.md\nЖду утверждения плана.", "последняя строка"),
                             (f"1. Tests.\nruns/task/plan.md\n{self.QUESTION}\nКод пока не меняла.", "последняя строка"),
                             ("План с `y/yes` пока не утверждён. Ничего не меняла.", "последняя строка"),
                             ("1. Tests.\nruns/task/plan.md\nApprove the plan?", "последняя строка")):
            for answer in ("y", "да", "Утвердить"):
                with self.subTest(message=message, answer=answer):
                    self.assertIn(why, self.asked(message, answer, run))
                    self.assertFalse(run.ready_to_edit())
            for answer in ("n", "нет", "да, но поменяй пункт 3", "покажи diff", "~~да~~", "!yes", "> y", "да...", "-y"):
                self.assertEqual(self.asked(message, answer, run), "", answer)
        self.assertIn("утверждены", self.reply("утверждаю план")["systemMessage"], "the way out it names works")

    def test_a_message_that_names_another_plan_approves_none(self):
        run = self.start_run()
        for lines in ("runs/other/plan.md", "`runs/other/plan.md`\nПосле него вернусь к runs/task/plan.md.", "runs/other/plan.md (заменяет runs/task/plan.md)",
                      "[runs/other/plan.md](runs/task/plan.md)", "runs/other/plan.md\n<!-- runs/task/plan.md -->", "runs/other/plan.md\n<!--runs/task/plan.md-->", "~/.local/state/statem/elsewhere/runs/task/plan.md",
                      f"/s/.{self.state.name}/runs/task/plan.md", "/s/.other/runs/task/plan.md", "/s/e/runs/task/plan.md", "$OTHER/runs/task/plan.md",
                      "/s/other(1)/runs/task/plan.md", "docs/runs/task/plan.md"):
            with self.subTest(lines=lines):
                told = self.asked(f"1. Удалить базу.\n{lines}\n{self.QUESTION}", "y", run)
                self.assertIn("рядом с вопросом назван план другой задачи", told)
                self.assertNotIn("утверждаю план", told, "the person has not seen the plan it would approve")
                self.assertFalse(run.ready_to_edit())

    def test_the_steps_of_a_plan_may_name_other_plans(self):
        for steps in ("1. Continue runs/old/plan.md.\n2. Add tests.", "1. Fix docs/runs/task/plan.md.", "1. runs/old/plan.md\n" + "2. Test.\n" * 5 + "Итого:"):
            for path in ("runs/task/plan.md", f"[план]({self.state}/runs/task/plan.md)"):
                with self.subTest(steps=steps, path=path):
                    shutil.rmtree(self.state, ignore_errors=True)
                    run = self.start_run()
                    self.assertIn("утверждены", self.asked(f"{steps}\n{path}\n{self.QUESTION}", "y", run))

    def test_a_reason_is_not_given_for_a_plan_that_changed_since(self):
        run = self.start_run()
        for prepare, why in ((lambda: run.path("plan").write_text("drop database"), "изменились"),
                             (lambda: (self.state / "active_run").write_text("other"), "другая задача")):
            shutil.copytree(run.directory, self.state / "runs" / "other", dirs_exist_ok=True)
            self.show_plan(body="1. Add tests.")
            prepare()
            told = self.reply("y")["systemMessage"]
            self.assertIn(why, told)
            self.assertNotIn("утверждаю план", told)

    def test_a_reply_that_takes_the_phrase_back_or_quotes_it_approves_nothing(self):
        run = self.start_run()
        for prompt in ("~~утверждаю план~~", "> утверждаю план", "!утверждаю план", "утверждаю план?", "утверждаю план..."):
            self.assertIsNone(self.decide({"hook_event_name": "UserPromptSubmit", "prompt": prompt}), prompt)
        self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "утверждаю план", "agent_id": "child"})
        self.assertFalse(run.ready_to_edit())
        self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "Утверждаю план."})
        self.assertTrue(run.ready_to_edit())

    def test_a_long_message_is_read_in_time(self):
        run, started = self.start_run(), time.monotonic()
        for filler in ("A" * 80_000, "runs/" * 20_000, "a/" * 40_000, "runs/task/plan.md " * 5_000, "." * 80_000):
            self.assertIn("утверждены", self.asked(f"1. x\n{filler}\nruns/task/plan.md\n{self.QUESTION}", "y", run))
        for prompt in ("!" * 80_000 + "x", " " * 80_000 + "x" + " " * 80_000 + "y"):
            self.reply(prompt)
        self.assertLess(time.monotonic() - started, 8)

    def test_an_answer_after_the_task_changed_says_so(self):
        run = self.start_run()
        self.show_plan()
        other = self.state / "runs" / "other"
        shutil.copytree(run.directory, other)
        (self.state / "active_run").write_text("other")
        told = self.reply("да")["systemMessage"]
        self.assertIn("другая задача", told)
        self.assertIn("other", told)
        self.assertNotIn("утверждаю план", told, "its plan has not been shown")
        self.assertFalse(run.ready_to_edit() or TaskRun(other).ready_to_edit())
        shutil.rmtree(self.state)
        self.show_plan()
        self.assertIn("нет активного запуска", self.reply("да")["systemMessage"])

    def test_an_approving_word_without_a_question_is_explained_in_both_harnesses(self):
        self.assertIsNone(self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "Утвердить"}), "no task: about something else")
        run = self.start_run(plan=None)
        self.assertIsNone(self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "Утвердить"}), "no plan yet")
        run.path("plan").write_text("steps\n")
        for codex in ({}, {"session_id": "chat", "turn_id": "second"}):
            for prompt in ("Утвердить", "утверждаю", "Approve."):
                answer = self.decide({"hook_event_name": "UserPromptSubmit", "prompt": prompt, **codex})
                self.assertIn("не менялся, напиши «утверждаю план», иначе попроси показать", answer["systemMessage"], prompt)
                self.assertFalse(run.ready_to_edit())
            for prompt in ("y", "да", "Отклонить", "Утвердить список файлов"):
                self.assertIsNone(self.decide({"hook_event_name": "UserPromptSubmit", "prompt": prompt, **codex}), prompt)
        self.assertIsNone(self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "Утвердить", "agent_id": "child"}))
        self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "утверждаю план"})
        self.assertTrue(run.ready_to_edit())
        self.assertIsNone(self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "Утвердить"}), "it is approved already")

    def test_a_short_answer_to_an_ordinary_question_stays_unnoticed(self):
        run = self.start_run()
        self.assertEqual(self.asked("Готово.\nЗапустить тесты?", "y", run), "")
        self.assertEqual(self.asked("План утвердили вчера.\nСписок файлов ниже.\na.py\nb.py\nПродолжить?", "да", run), "", "far above the question")
        self.assertEqual(self.asked("The reviewer approved PR #12.\nDeploy it?", "y", run), "")
        self.assertEqual(self.asked("Письмо утвердил Петр.\nОтправить его клиенту?", "да", run), "")
        self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "утверждаю план"})
        self.assertEqual(self.asked("План утвержден.\nНачинаю?", "да", run), "")
        shutil.rmtree(self.state)
        self.assertEqual(self.asked("Утвердить этот текст письма?", "да", run), "", "no task")

    def test_the_agent_learns_what_the_person_is_told(self):
        """Codex drops an answer with a field it does not know: only these two."""
        run = self.start_run()
        self.show_plan(body="1. Add tests.")
        refused, _ = self.reply("y"), self.show_plan()
        for event, answer in (("UserPromptSubmit", refused), ("UserPromptSubmit", self.reply("y")),
                              ("PostToolUse", self.claude_answer("План", "Утвердить")), ("PostToolUse", self.codex_answer("План", "Утвердить"))):
            self.assertEqual(set(answer), {"systemMessage", "hookSpecificOutput"})
            self.assertEqual(set(answer["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
            self.assertEqual(answer["hookSpecificOutput"]["hookEventName"], event)
            self.assertIn(answer["systemMessage"], answer["hookSpecificOutput"]["additionalContext"])
        self.assertTrue(run.ready_to_edit())

    def test_a_refused_edit_names_the_phrase_that_works(self):
        run = self.start_run()
        self.assertIn("«утверждаю план»", self.edit()["hookSpecificOutput"]["permissionDecisionReason"])
        self.claude_answer("План", "Утвердить")
        run.path("plan").write_text("drop database")
        self.assertNotIn("утверждаю план", self.edit()["hookSpecificOutput"]["permissionDecisionReason"], "it changed after the approval: show it")

    def test_plan_choices(self):
        for answer in (self.claude_answer, self.codex_answer):
            shutil.rmtree(self.state, ignore_errors=True)
            self.start_run()
            answer("План", "Отклонить")
            self.assertTrue(self.denied(self.patch()))
            answer("План", "Утвердить")
            self.assertIsNone(self.patch())

    def test_the_spec_alone_is_approved_no_more(self):
        run = self.start_run()
        self.claude_answer("ТЗ", "Утверждаю")
        self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "утверждаю ТЗ"})
        self.assertFalse(run.approved("spec") or run.approved("plan"))
        self.assertTrue(self.denied(self.edit()))

    def test_codex_form_and_the_persons_message_approve_too(self):
        for approve in (lambda: self.codex_answer("План", "Утверждаю"),
                        lambda: self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "Утверждаю план"}),
                        lambda: self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "approve plan"})):
            with self.subTest():
                shutil.rmtree(self.state, ignore_errors=True)
                self.start_run()
                approve()
                self.assertIsNone(self.patch())

    def answer_plan(self, question: str) -> dict | None:
        return self.decide({"hook_event_name": "PostToolUse", "tool_name": "AskUserQuestion",
                            "tool_input": {"questions": [{"question": question, "header": "План", "options": []}]},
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
            (folder / "plan.md").write_text(f"{run_id}\n", encoding="utf-8")
        (root / "other-project" / "active_run").write_text("second", encoding="utf-8")
        with mock.patch("task_run.STATE_ROOT", root):
            self.answer_plan("План (runs/first/plan.md): утверждаешь?")
            self.assertTrue(TaskRun(first).approved("plan"))
            self.assertFalse(TaskRun(root / "other-project" / "runs" / "second").approved("plan"))
            message = self.answer_plan("План (runs/missing/plan.md): утверждаешь?")["systemMessage"]
        self.assertIn("missing", message)
        self.assertFalse(session_run.approved("plan"), "a named run that is not found approves nothing else")

    def test_other_answers_and_other_tools_approve_nothing(self):
        run = self.start_run()
        self.claude_answer("План", "Нужны правки")
        self.claude_answer("Охват", "Утверждаю")
        self.decide({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "echo Утверждаю"},
                     "tool_response": {"answers": {"План": "Утверждаю"}}})
        self.decide({"hook_event_name": "UserPromptSubmit", "prompt": "я не утверждаю план"})
        self.assertFalse(run.approved("plan"))

    def test_only_the_approving_option_approves(self):
        run = self.start_run()
        for partial in ("Утверждаю, но поменяй пункт 3", "Утверждаю (кроме пункта 3)"):
            self.claude_answer("План", partial)
            self.assertFalse(run.approved("plan"), partial)
        self.claude_answer("План", "Утверждаю (Recommended)")
        self.assertTrue(run.approved("plan"))

    def test_a_finished_or_cancelled_task_approves_nothing(self):
        run = self.start_run()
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

    def test_an_edit_of_either_file_after_approval_closes_the_gate(self):
        for kind in ("spec", "plan"):
            with self.subTest(kind=kind):
                shutil.rmtree(self.state, ignore_errors=True)
                run = self.start_run()
                self.claude_answer("План", "Утверждаю")
                self.assertIsNone(self.edit())
                run.path(kind).write_text("changed\n", encoding="utf-8")
                self.assertTrue(self.denied(self.edit()))

    def test_a_missing_or_empty_file_records_no_approval(self):
        for spec, plan, missing in ((None, "steps\n", "spec.md"), ("goal\n", "  \n", "plan.md")):
            with self.subTest(missing=missing):
                shutil.rmtree(self.state, ignore_errors=True)
                run = self.start_run(spec=spec, plan=plan)
                message = self.claude_answer("План", "Утверждаю")["systemMessage"]
                self.assertIn(missing, message)
                self.assertFalse(run.approved("spec") or run.approved("plan"))
                self.assertFalse((run.directory / TaskRun.APPROVALS).exists())

    def test_a_change_that_keeps_behaviour_is_declared_and_passes(self):
        self.start_run(spec=None, plan=None)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(review_evidence.main(["approved", "spec", "--repo", str(self.repo)]), 1)
            self.assertEqual(review_evidence.main(["no-spec", "rename a variable", "--repo", str(self.repo)]), 0)
            self.assertEqual(review_evidence.main(["approved", "spec", "--repo", str(self.repo)]), 0)
        self.assertIsNone(self.edit())

    def statem(self, code: int = 0, error: str = "") -> list[tuple[list[str], str]]:
        """The `statem` wrapper as `start` leaves things: the run's folder and the marker. Returns the calls it got."""
        real, calls = subprocess.run, []

        def run(command, *args, **kwargs):
            if command[0] != str(task_run.statem_command()):
                return real(command, *args, **kwargs)
            calls.append((command[1:], str(kwargs["cwd"])))
            if code == 0:
                state, run_id = Path(kwargs["env"]["STATEM_STATE_DIR"]), command[command.index("--run-id") + 1]
                (state / "runs" / run_id).mkdir(parents=True)
                (state / "runs" / run_id / "state.json").write_text('{"current": "spec"}', encoding="utf-8")
                (state / "active_run").write_text(run_id, encoding="utf-8")
            return subprocess.CompletedProcess(command, code, "", error)

        self.enterContext(mock.patch.object(subprocess, "run", run))
        return calls

    def no_spec(self, folder: Path) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = review_evidence.main(["no-spec", "rename a variable", "--repo", str(folder)])
        return code, out.getvalue(), err.getvalue()

    def test_no_spec_starts_the_run_it_needs(self):
        calls = self.statem()
        folder = self.repo / "src"
        folder.mkdir()
        code, out, _ = self.no_spec(folder)
        self.assertEqual(code, 0)
        run = TaskRun.active(self.repo)
        self.assertEqual(run.exception(), "rename a variable")
        self.assertIn(str(run.directory), out, "the Stop hook knows the session's run by its name")
        self.assertIn(f"cd {shlex.quote(str(self.repo))} && statem goto build --yes", out)
        (words, cwd), = calls
        self.assertEqual((words[0], Path(words[1]).name, cwd), ("start", "dev-task.yaml", str(self.repo)))
        self.assertIsNone(self.edit())
        self.assertEqual(self.no_spec(self.repo)[0], 0)
        self.assertEqual(len(calls), 1, "an active run is used, not replaced")
        (run.directory / "state.json").write_text('{"current": "build"}', encoding="utf-8")
        self.assertNotIn("statem goto", self.no_spec(self.repo)[1])

    def test_no_spec_without_a_started_run_records_nothing_and_says_why(self):
        code, _, err = self.no_spec(self.repo)  # no statem on this machine
        self.assertEqual(code, 1)
        self.assertIn("запуск StateM не начат", err)
        self.statem(code=1, error="statem: bad spec")
        code, _, err = self.no_spec(self.repo)
        self.assertEqual(code, 1)
        self.assertIn("bad spec", err)
        self.assertTrue(self.denied(self.edit()))

    def test_no_spec_is_not_recorded_in_the_run_another_session_started_meanwhile(self):
        self.statem()
        started = subprocess.run

        def run(command, *args, **kwargs):
            result = started(command, *args, **kwargs)
            if command[0] == str(task_run.statem_command()):
                self.start_run()
            return result

        with mock.patch.object(subprocess, "run", run):
            code, _, err = self.no_spec(self.repo)
        self.assertEqual(code, 1)
        self.assertIn("is not the active run", err)
        self.assertIsNone(TaskRun.active(self.repo).exception())

    def test_a_refusal_names_the_working_copy_of_the_file(self):
        other = self.repo.parent / "other repo"
        (other / "src").mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=other, check=True, timeout=30)
        root = shlex.quote(str(other))
        reason = self.edit(other / "src" / "a.py")["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(f"cd {root} && statem start", reason)
        self.assertIn(f"--repo {root}", reason)
        self.start_run()
        reason = self.edit(other / "src" / "a.py")["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(f"--repo {root}", reason)

    def test_files_outside_working_copies_and_agent_homes_are_not_gated(self):
        self.assertIsNone(self.edit(self.outside))
        self.assertIsNone(self.edit(self.state / "runs" / "task" / "spec.md"))
        home_repo = Path.home() / ".claude"
        home_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=home_repo, check=True, timeout=30)
        self.assertIsNone(self.edit(home_repo / "CLAUDE.md"))

    def test_prose_outside_the_agents_own_files_needs_no_run(self):
        for name in ("README.md", "docs/guide.md", "notes.txt", "results/RESULTS.md", "docs/howto.rst"):
            with self.subTest(name=name):
                self.assertIsNone(self.edit(self.repo / name))
        for name in ("CLAUDE.md", "AGENTS.md", "skills/review/SKILL.md", "layers/core/rules/core.md",
                     "layers/core/phases/build.md", "layers/core/phases.en/build.md", ".claude/commands/x.md",
                     ".codex/x.md", "agents/reviewer.md", "commands/run.md", "app.py",
                     "AGENTS.override.md", "docs/CLAUDE.local.md", "hooks/review_checklist.md",
                     # macOS and Windows file systems ignore case: agents.md opens AGENTS.md
                     "agents.md", "Claude.md", "Skills/x/skill.md", "RULES/core.md"):
            with self.subTest(name=name):
                self.assertTrue(self.denied(self.edit(self.repo / name)))

    def test_only_the_path_inside_the_repository_is_judged(self):
        self.repo = self.repo.parent / "agents" / "rules" / "client"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True, timeout=30)
        for name in ("README.md", "new/folder/guide.md", "docs/../README.md"):
            self.assertIsNone(self.edit(self.repo / name), name)
        for name in ("AGENTS.md", "rules/core.md", "docs/../rules/core.md", "app.py"):
            self.assertTrue(self.denied(self.edit(self.repo / name)), name)

    def test_a_repository_inside_another_is_judged_by_its_place_there_too(self):
        def git(*argv, cwd=self.repo):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *argv], cwd=cwd, check=True,
                           timeout=30, capture_output=True)

        git("commit", "-q", "--allow-empty", "-m", "base")
        for folder in (".claude/commands", "skills/foo", "vendored"):
            (self.repo / folder).mkdir(parents=True)
            git("init", "-q", cwd=self.repo / folder)
        git("worktree", "add", "-q", "-b", "other", ".claude/worktrees/other")  # the same repository, its own folder
        for name, free in ((".claude/commands/deploy.md", False), ("skills/foo/references/howto.md", False),
                           ("vendored/README.md", True), ("vendored/rules/core.md", False),
                           (".claude/worktrees/other/README.md", True), (".claude/worktrees/other/rules/core.md", False)):
            with self.subTest(name=name):
                self.assertEqual(self.edit(self.repo / name) is None, free)
        shared = self.repo.parent / "shared"
        shared.mkdir()
        git("init", "-q", cwd=shared)
        try:
            (self.repo / ".claude" / "agents").symlink_to(shared)
        except OSError as error:
            self.skipTest(f"no symlinks here: {error}")
        self.assertTrue(self.denied(self.edit(self.repo / ".claude/agents/reviewer.md")))
        self.assertIsNone(self.edit(shared / "README.md"))
        config = self.repo.parent / "config"  # the folder above the inner repository is the link
        (config / "commands").mkdir(parents=True)
        git("init", "-q", cwd=config / "commands")
        (self.repo / ".codex").symlink_to(config)
        self.assertTrue(self.denied(self.edit(self.repo / ".codex/commands/deploy.md")))
        # A project inside another repository: its worktree is judged by the project's place, not by its own folder.
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=self.repo / "vendored")
        git("worktree", "add", "-q", "-b", "other", ".claude/worktrees/other", cwd=self.repo / "vendored")
        self.assertIsNone(self.edit(self.repo / "vendored/.claude/worktrees/other/README.md"))
        home = self.repo.parent / "agents" / "link"  # a link outside any working copy is only another spelling
        home.parent.mkdir()
        home.symlink_to(self.repo)
        self.assertIsNone(self.edit(home / "README.md"))

    def test_a_link_is_judged_by_the_file_it_changes_and_by_its_own_name(self):
        try:
            (self.repo / "probe").symlink_to("nothing")
        except OSError as error:
            self.skipTest(f"no symlinks here: {error}")
        for folder in ("docs", "rules", ".cache"):
            (self.repo / folder).mkdir()
        (self.repo / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        for name in ("AGENTS.md", "rules/core.md", "docs/real.md", "app.py"):
            (self.repo / name).write_text("text\n", encoding="utf-8")
        outside = self.repo.parent / "outside.md"
        outside.write_text("text\n", encoding="utf-8")
        for link, target, free in (("docs/agents-link.md", "../AGENTS.md", False), ("docs/rule.md", "../rules/core.md", False),
                                   ("docs/more", "../rules", False), (".cache/code.txt", "../app.py", False),
                                   ("docs/new.md", "../rules/not-yet.md", False),
                                   ("CLAUDE.md", "docs/real.md", False), ("SKILL.md", "../outside.md", False),
                                   ("docs/same.md", "real.md", True), ("docs/away.md", "../../outside.md", True)):
            (self.repo / link).symlink_to(target)
            path = self.repo / link / "core.md" if link == "docs/more" else self.repo / link
            with self.subTest(link=link, target=target):
                self.assertEqual(self.edit(path) is None, free)
        into = self.repo.parent / "shortcut.md"  # the link itself stands outside any working copy
        into.symlink_to(self.repo / "app.py")
        self.assertTrue(self.denied(self.edit(into)))

    def link(self, name: str, target: str, repo: Path | None = None) -> None:
        """A tracked symbolic link."""
        repo = repo or self.repo
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        try:
            (repo / name).symlink_to(target)
        except OSError as error:
            self.skipTest(f"no symlinks here: {error}")
        subprocess.run(["git", "add", name], cwd=repo, check=True, timeout=30)

    def files(self, *names: str, repo: Path | None = None) -> None:
        for name in names:
            path = (repo or self.repo) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("text\n", encoding="utf-8")

    def test_a_document_the_agents_own_files_lead_to_is_one_of_them(self):
        self.files("docs/agents-guide.md", "docs/chained.md", "docs/v2/skill.txt", "docs/orders/deploy.md", "docs/v3.md",
                   "docs/plain.md", "README.md")
        self.link("CLAUDE.md", "docs/agents-guide.md")
        self.link("AGENTS.md", "docs/middle.md")
        self.link("docs/middle.md", "chained.md")
        self.link("docs/current", "v2")
        self.link("skills/x/notes.txt", "../../docs/current/skill.txt")  # through a linked folder
        self.link(".claude/commands", "../docs/orders")
        self.link(".claude/skills/whole", "../..")  # the repository is a skill: its README stays a document
        self.files("docs/shared.md", "docs/deep/er.md")
        self.link("docs/orders/shared.md", "../shared.md")  # inside a folder the agents' link leads to
        self.link("docs/orders/more", "../deep")
        self.files("docs/back.md", "docs/\u0439.md")
        self.link("rules/back.md", "../docs/current/../back.md")  # `..` counts from where the link before it leads
        self.link("rules/letters.md", "../docs/\u0438\u0306.md")  # one letter, spelled with two characters
        self.link("docs/latest.md", "v3.md")
        self.link("sub/CLAUDE.md", "../missing.md")
        for name, free in (("docs/agents-guide.md", False), ("docs/Agents-Guide.md", False), ("docs/middle.md", False),
                           ("docs/chained.md", False), ("docs/v2/skill.txt", False), ("docs/orders/deploy.md", False),
                           ("docs/orders/new.md", False), ("missing.md", False), ("docs/shared.md", False),
                           ("docs/deep/er.md", False), ("docs/back.md", False), ("docs/\u0439.md", False),
                           ("docs/v3.md", True), ("docs/latest.md", True), ("docs/plain.md", True), ("README.md", True),
                           ("docs/orders.md", True)):
            with self.subTest(name=name):
                self.assertEqual(self.edit(self.repo / name) is None, free)

    def test_a_link_git_checked_out_as_a_text_file_leads_to_its_target_too(self):
        """core.symlinks=false, the usual state on Windows: the file holds the path the link would have."""
        self.files("docs/guide.md", "docs/other.md", "docs/v2/skill.txt")
        links = {"AGENTS.md": "docs/guide.md", "CLAUDE.md": "AGENTS.md", "docs/current": "v2",
                 "skills/x/notes.txt": "../../docs/current/skill.txt"}
        for name, target in links.items():
            self.link(name, target)
        for name, target in links.items():
            (self.repo / name).unlink()
            (self.repo / name).write_text(target, encoding="utf-8")
        self.assertTrue(self.denied(self.edit(self.repo / "docs/guide.md")))
        self.assertTrue(self.denied(self.edit(self.repo / "docs/v2/skill.txt")))
        self.assertIsNone(self.edit(self.repo / "docs/other.md"))

    def test_links_git_could_not_list_free_no_document(self):
        self.files("README.md")
        real = subprocess.run

        def run(argv, *args, **options):
            if argv[:2] == ["git", "ls-files"]:
                raise subprocess.TimeoutExpired(argv, 5)
            return real(argv, *args, **options)

        with mock.patch.object(subprocess, "run", run):
            self.assertTrue(self.denied(self.edit(self.repo / "README.md")))
            self.assertTrue(self.denied(self.patch("README.md\n@@\n-a\n+b\n*** Update File: app.py")))
        (self.repo / ".git" / "index").write_bytes(b"broken")
        self.assertTrue(self.denied(self.edit(self.repo / "README.md")))

    def test_a_link_of_the_repository_around_counts_for_the_one_inside(self):
        inner = self.repo / "vendored"
        inner.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=inner, check=True, timeout=30)
        self.files("docs/guide.md", "README.md", repo=inner)
        self.link("AGENTS.md", "vendored/docs/guide.md")
        self.assertTrue(self.denied(self.edit(inner / "docs/guide.md")))
        self.assertIsNone(self.edit(inner / "README.md"))

    def test_links_that_lead_nowhere_stop_nothing(self):
        self.files("README.md")
        self.link("CLAUDE.md", "AGENTS.md")
        self.link("AGENTS.md", "CLAUDE.md")
        self.link("SKILL.md", "docs/guide.md")
        self.assertIsNone(self.edit(self.repo / "README.md"))
        (self.repo / "SKILL.md").unlink()  # still in the index: a sparse checkout looks the same
        self.assertIsNone(self.edit(self.repo / "README.md"))
        self.assertTrue(self.denied(self.edit(self.repo / "docs/guide.md")))

    def test_files_git_ignores_need_no_run(self):
        (self.repo / ".gitignore").write_text(".cache/\n*.log\n", encoding="utf-8")
        for name in (".cache/tonight.sh", "run.log"):
            with self.subTest(name=name):
                self.assertIsNone(self.edit(self.repo / name))
        self.assertTrue(self.denied(self.edit(self.repo / "tools/tonight.sh")))

    def test_receipts_and_run_records_are_not_edited_by_hand(self):
        run = self.start_run()
        for path in (Path.home() / ".claude" / "review-gate" / "receipts" / "review" / "x.json", run.directory / "approvals.json",
                     run.directory / "no-spec.json"):
            with self.subTest(path=path.name):
                self.assertTrue(self.denied(self.edit(path)))
        self.assertIsNone(self.edit(run.directory / "spec.md"), "the spec is the agent's to write")

    def answer(self, payload: dict) -> str:
        """What the hook prints for a payload read from its input."""
        stdout = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"cwd": str(self.repo), **payload}))), contextlib.redirect_stdout(stdout):
            task_gate.main()
        return stdout.getvalue()

    def test_an_edit_git_answers_too_late_about_is_refused(self):
        real = task_run.ProjectState.working_copy

        def slow(state):
            time.sleep(1)
            return real(state)

        edit = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": str(self.repo / "README.md")}}
        self.assertEqual(self.answer(edit), "")
        with mock.patch.object(task_run.ProjectState, "working_copy", slow), mock.patch.object(task_gate, "DEADLINE", 0.3):
            started = time.monotonic()
            answer = self.answer(edit)
            self.assertLess(time.monotonic() - started, 0.9)
        self.assertIn('"deny"', answer)
        self.assertIn("не проверил ее за", answer)

    def test_a_long_edit_is_read_to_its_end(self):
        self.assertIn('"deny"', self.answer({"hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {
            "content": "x" * 1_100_000, "file_path": str(self.repo / "app.py")}}))

    def test_links_are_listed_once_and_not_at_all_with_an_approved_plan(self):
        self.files("docs/guide.md")
        self.link("CLAUDE.md", "docs/guide.md")
        names = "\n*** Update File: ".join(f"docs/{number}.md" for number in range(5))
        with mock.patch.object(task_run, "_tracked_links", wraps=task_run._tracked_links) as listed:
            self.assertIsNone(self.patch(names))
            self.assertEqual(listed.call_count, 1)
            self.start_run().approve("test")
            self.assertIsNone(self.edit(self.repo / "docs/guide.md"))
            self.assertEqual(listed.call_count, 1)
        with mock.patch.object(task_run.ProjectState, "_probe", autospec=True, side_effect=task_run.ProjectState._probe) as asked:
            self.assertIsNone(self.patch("\n*** Update File: ".join(f"src/{number}.py" for number in range(50))))
            self.assertLess(asked.call_count, 10, "git is asked once per folder, not per file")

    def test_the_spec_of_a_run_is_written_whatever_git_says(self):
        spec = task_gate.STATE_ROOT / "project" / "runs" / "x" / "spec.md"
        with mock.patch.object(task_run.ProjectState, "working_copy", side_effect=AssertionError("asked")):
            self.assertIsNone(self.edit(spec))
        self.assertTrue(self.denied(self.edit(spec.with_name("approvals.json"))))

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
