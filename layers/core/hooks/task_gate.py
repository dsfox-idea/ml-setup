"""Hook for Claude Code and Codex: a task's spec and plan, approved by the person, before the first edit of a working copy.

Events:
- PostToolUse AskUserQuestion (Claude) / request_user_input (Codex): the answer "Утверждаю" / "Approve" to a question
  headed "ТЗ" / "Spec" or "План" / "Plan" records the approval of spec.md or plan.md of the project's active StateM run.
- UserPromptSubmit: the person's own message that starts with "утверждаю ТЗ" / "approve spec" (or the plan) does the
  same; a question form is not offered in every Codex mode.
- PreToolUse Edit/Write/NotebookEdit (Claude) / apply_patch (Codex): editing a file inside a git or workplace working
  copy needs both approvals of the active run with the files unchanged since, or the agent's recorded statement that
  the change keeps behaviour (`review_evidence.py no-spec "<why>"`). The agent's home folders are not gated.

An approval comes only from what the person answered or wrote: the agent cannot record one. Writes through the shell
(`sed -i`, `cat >`) are not seen: this guides the agent, it is no sandbox. Any error lets the command through.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_text import both, tr  # noqa: E402
from task_run import ProjectState, TaskRun  # noqa: E402

# Question headers and the answer that approves, in either language (a form may be asked in either).
KINDS = {**{word.casefold(): "spec" for word in both("ТЗ")}, **{word.casefold(): "plan" for word in both("План")}}
APPROVE_WORDS = tuple(word.casefold() for word in both("Утверждаю"))
PROMPT = re.compile(r"^\s*(?:" + "|".join(map(re.escape, APPROVE_WORDS)) + r")d?\s+(" + "|".join(map(re.escape, KINDS)) + r")(?!\w)",
                    re.IGNORECASE)
PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.MULTILINE)
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"}
QUESTION_TOOLS = {"AskUserQuestion", "request_user_input"}
AGENT_HOMES = (".claude", ".codex")  # under the home folder, read at each check


def kind_of(header: str) -> str | None:
    return KINDS.get(header.strip().casefold())


def approves(answer: str) -> bool:
    """Only the approving option itself: a free answer that starts with it may approve a part and ask to change the rest."""
    label = re.sub(r"\s*\(recommended\)\s*$", "", answer.strip(), flags=re.IGNORECASE)  # the form's own mark only
    return label.casefold() in APPROVE_WORDS


def _loaded(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def answers_of(payload: dict) -> list[tuple[str, list[str]]]:
    """(header, answers) for each question of a form the person answered, from the tool's own response."""
    questions = (payload.get("tool_input") or {}).get("questions") or []
    response = _loaded(payload.get("tool_response"))
    given = response.get("answers") if isinstance(response, dict) else None
    found = []
    for question in questions:
        if not isinstance(question, dict):
            continue
        answer = None
        if isinstance(given, dict):
            for key in (question.get("id"), question.get("question"), question.get("header")):
                if key is not None and key in given:
                    answer = given[key]
                    break
        if isinstance(answer, dict):  # Codex: {"answers": ["label"]}
            answer = answer.get("answers")
        if isinstance(answer, str):  # several options of a multi-select question come joined by commas
            answer = [part.strip() for part in answer.split(",")] if question.get("multiSelect") else [answer]
        if answer is None and isinstance(response, str):  # Claude's text form: "question"="answer"
            match = re.search(re.escape(f'"{question.get("question", "")}"') + r'="([^"]*)"', response)
            answer = [match.group(1)] if match else None
        found.append((str(question.get("header") or ""), str(question.get("question") or ""), [str(item) for item in answer or []]))
    return found


RUN_PATH = re.compile(r"runs/([A-Za-z0-9_.-]+)/(?:spec|plan)\.md")


def run_for(question: str, cwd: Path) -> tuple[TaskRun | None, str]:
    """(the run an answer approves, why none). A question that names runs/<id>/spec.md approves that run only (the
    session may sit in another project); without a path, the session folder's active run."""
    match = RUN_PATH.search(question)
    if not match:
        return TaskRun.active(cwd), ""
    run = TaskRun.named(match.group(1))
    return run, "" if run else tr("утверждение не записано: незавершенный запуск {run} не найден или их несколько", run=match.group(1))


def record(run: TaskRun | None, kind: str, source: str) -> str:
    name = TaskRun.FILES[kind]
    if run is None:
        return tr("утверждение {name} не записано: нет активного запуска StateM (statem start ~/.claude/statem/dev-task.yaml --run-id <задача>)", name=name)
    digest = run.approve(kind, source)
    if digest is None:
        return tr("утверждение не записано: в запуске нет {path}", path=str(run.path(kind)))
    return tr("{name} утвержден человеком ({digest})", name=name, digest=digest[:12]) + f" [{run.directory}]"


def edited_files(payload: dict) -> list[str]:
    tool_input = payload.get("tool_input") or {}
    if payload.get("tool_name") == "apply_patch":
        command = tool_input.get("command") or tool_input.get("input") or ""
        text = "\n".join(command) if isinstance(command, list) else str(command)
        return [first or second for first, second in PATCH_FILE.findall(text)]
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    return [path] if isinstance(path, str) and path else []


RUN_RECORDS = ("approvals.json", "no-spec.json")


def evidence_file(path: Path) -> bool:
    """A receipt of the tests or the review, or a run's record of the person's approval: only the tools write them."""
    resolved = path.resolve()
    receipts = (Path.home() / ".claude" / "review-gate").resolve()
    return receipts == resolved or receipts in resolved.parents or (resolved.name in RUN_RECORDS and "runs" in resolved.parts)


def gated_folder(path: Path) -> Path | None:
    """The existing folder of a file inside a working copy that is not an agent home; None when it is not gated."""
    folder = path.parent
    while not folder.is_dir() and folder != folder.parent:
        folder = folder.parent
    root = ProjectState(folder).working_copy()
    if root is None:
        return None
    resolved = root.resolve()
    homes = [(Path.home() / name).resolve() for name in AGENT_HOMES]
    if any(resolved == home or home in resolved.parents for home in homes):
        return None
    return folder


def refusal(path: Path, run: TaskRun | None) -> str:
    if run is None:
        return tr("Правка {path} остановлена: у задачи нет запуска StateM с утвержденными ТЗ и планом (правило 41). "
                  "Начни запуск: statem start ~/.claude/statem/dev-task.yaml --run-id <задача>, запиши в его каталог "
                  "spec.md и plan.md и получи утверждение: вопрос формой с заголовком «ТЗ» или «План», путем "
                  "runs/<id>/spec.md (plan.md) в тексте и вариантом «Утверждаю», либо сообщение человека «утверждаю ТЗ». "
                  "Правка без смены поведения: "
                  "review_evidence.py no-spec \"<почему>\" (после statem start).", path=str(path))
    missing = [TaskRun.FILES[kind] for kind in ("spec", "plan") if not run.approved(kind)]
    return tr("Правка {path} остановлена: в запуске {run} не утверждены {missing} (или файл изменен после "
              "утверждения). Покажи их человеку и спроси формой: заголовок «ТЗ» или «План», путь runs/<id>/spec.md "
              "(plan.md) в тексте вопроса, вариант «Утверждаю». "
              "Правка без смены поведения: review_evidence.py no-spec \"<почему>\".",
              path=str(path), run=str(run.directory), missing=", ".join(missing))


def decide(payload: dict) -> dict | None:
    cwd = Path(str(payload.get("cwd") or os.getcwd()))
    event = payload.get("hook_event_name") or ""
    tool = payload.get("tool_name") or ""
    if event == "UserPromptSubmit":
        match = PROMPT.match(str(payload.get("prompt") or ""))
        if not match:
            return None
        return {"systemMessage": record(TaskRun.active(cwd), KINDS[match.group(1).casefold()], "message")}
    if event == "PostToolUse" and tool in QUESTION_TOOLS:
        notes = []
        for header, question, answers in answers_of(payload):
            if kind_of(header) and any(approves(answer) for answer in answers):
                run, why = run_for(question, cwd)
                notes.append(why or record(run, kind_of(header), tool))
        return {"systemMessage": "; ".join(notes)} if notes else None
    if event == "PreToolUse" and tool in EDIT_TOOLS:
        for name in edited_files(payload):
            path = Path(name).expanduser()
            path = path if path.is_absolute() else cwd / path
            if evidence_file(path):
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": tr("{path} пишут только review_evidence.py и хуки: квитанции и утверждения человека не правятся вручную.", path=str(path))}}
            folder = gated_folder(path)
            if folder is None:
                continue
            run = TaskRun.active(folder)
            if run is None or not run.ready_to_edit():
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": refusal(path, run)}}
    return None


def main() -> None:
    try:
        decision = decide(json.loads(sys.stdin.read(1_000_000) or "{}"))
    except Exception as error:  # noqa: BLE001 - a guide must not stop work because of its own bug
        print(f"task_gate failed open: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if decision:
        print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
