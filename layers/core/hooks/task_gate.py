"""Hook for Claude Code and Codex: a task's plan, approved by the person together with its spec, before the first edit
of a working copy.

Events:
- PostToolUse AskUserQuestion (Claude) / request_user_input (Codex): the answer "Утвердить" / "Approve" to a question
  headed "План" / "Plan" records one approval of plan.md and spec.md of the StateM run: the person approves once.
- Stop (Codex): remember the final plan question for one reply in the same session, or why it cannot be answered.
- UserPromptSubmit: accept a short answer (ANSWERS) to that question or the explicit "утверждаю план" / "approve plan".
  An answer that approves nothing though it looks like an approval is explained to the person and to the agent.
- PreToolUse Edit/Write/NotebookEdit (Claude) / apply_patch (Codex): editing a file inside a git or workplace working
  copy needs the approval of the active run with both files unchanged since, or the agent's recorded statement that
  the change keeps behaviour (`review_evidence.py no-spec "<why>"`). The agent's home folders are not gated.

An approval comes only from what the person answered or wrote: the agent cannot record one. Writes through the shell
(`sed -i`, `cat >`) are not seen: this guides the agent, it is no sandbox. Any error lets the command through; an edit
the hook could not check in time is refused.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_config import claude_dir  # noqa: E402
from hook_text import both, tr  # noqa: E402
from review_gate import deny, within  # noqa: E402
from task_run import STATE_ROOT, ProjectState, TaskRun, once, only_documentation  # noqa: E402

DEADLINE = 8  # seconds, inside the hook timeout of layer.json, past which nothing checks the edit (tests/test_hook_budgets.py)

# The question header and the answer that approve, in either language (a form may be asked in either).
HEADERS = tuple(word.casefold() for word in both("План"))
APPROVE_LABELS = frozenset(word.casefold() for word in (*both("Утверждаю"), *both("Утвердить")))
APPROVE_MESSAGES = both("утверждаю план")
ANSWERS = APPROVE_LABELS | {"y", *both("да")}  # as the whole reply, right after the question
PLAN_QUESTIONS = tuple(question.casefold() for question in both("Утвердить? (y/yes) / Отклонить (n/no)"))
APPROVAL_STEMS = both("утвер")
# plan.md and not plan.md.bak, plan.md~ or plan.md/x; Markdown and a full stop may follow.
PLAN_PATH = re.compile(r"(?<![\w.-])runs[/\\]([A-Za-z0-9_.-]+)[/\\]plan\.md(?![^\W_]|_\w|[%~/\\-]|\.\w)")
CHANGED = "План или ТЗ изменились. Покажи план заново и запроси утверждение."
PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.MULTILINE)
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"}
QUESTION_TOOLS = {"AskUserQuestion", "request_user_input"}
AGENT_HOMES = (".claude", ".codex")  # under the home folder, read at each check
AGENT_PARTS = ("agents", "commands", "plugins", "skills")  # of Claude Code's folder: may be repositories of their own


def approval_header(header: str) -> bool:
    return header.strip().casefold() in HEADERS


def approves(answer: str) -> bool:
    """Only the approving option itself: a free answer that starts with it may approve a part and ask to change the rest."""
    label = re.sub(r"\s*\(recommended\)\s*$", "", answer.strip(), flags=re.IGNORECASE)  # the form's own mark only
    return label.casefold() in APPROVE_LABELS


def bare(line: str) -> str:
    """A line of the agent's message without Markdown, the full stop at its end and case."""
    return re.sub(r"\s+", " ", re.sub(r"[*_`]", "", line)).strip(" >#-.").casefold()


def asks_for_plan(line: str) -> bool:
    """Whether a line asks to approve the plan, in its own words or in those of the question."""
    text = line.casefold()
    return bare(line) in PLAN_QUESTIONS or any(stem in text for stem in APPROVAL_STEMS) and any(word in text for word in HEADERS)


def reply(prompt: str) -> str:
    """What the person wrote, without case and the mark at its end. Nothing else is dropped: `~~yes~~`, `!yes` and
    `> yes` take the word back or quote it, `yes...` hesitates."""
    text = prompt.strip().casefold()
    return text if text.endswith("..") else text.rstrip(".!").rstrip()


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
    """(the run an answer approves, why none). A question that names runs/<id>/plan.md approves that run only (the
    session may sit in another project); without a path, the session folder's active run."""
    match = RUN_PATH.search(question)
    if not match:
        return TaskRun.active(cwd), ""
    run = TaskRun.named(match.group(1))
    return run, "" if run else tr("утверждение не записано: незавершенный запуск {run} не найден или их несколько", run=match.group(1))


def unrecorded(run: TaskRun, why: str) -> str:
    """Why an answer approved nothing, and the phrase that approves the plan of the active run. Whether the person has
    seen that plan only they know."""
    return tr("утверждение не записано: {why}. Если план задачи {run} показан тебе целиком и с тех пор не менялся, "
              "напиши «утверждаю план», иначе попроси показать его", why=why, run=run.directory.name)


def show_again(run: TaskRun, why: str) -> str:
    """Why an answer approved nothing, when the person has not seen the plan of the active run: no phrase to approve it."""
    return tr("утверждение не записано: {why}. Попроси показать план задачи {run} заново", why=why, run=run.directory.name)


def without_files(run: TaskRun, missing: str) -> str:
    return tr("утверждение не записано: в запуске {run} нет {missing} или файл пуст", run=str(run.directory), missing=missing)


def told(event: str, text: str) -> dict:
    """The person sees systemMessage, the agent reads additionalContext: neither sees the other's."""
    return {"systemMessage": text,
            "hookSpecificOutput": {"hookEventName": event, "additionalContext": tr("Гейт правок сообщил человеку: {said}", said=text)}}


def record(run: TaskRun | None, source: str, expected: dict | None = None) -> str:
    if run is None:
        return tr("утверждение плана не записано: нет активного запуска StateM (statem start ~/.claude/statem/dev-task.yaml --run-id <задача>)")
    missing = run.approve(source, expected)
    if missing:
        if expected is not None:
            return tr(CHANGED)
        return without_files(run, missing)
    return tr("план и ТЗ утверждены человеком") + f" [{run.directory}]"


class PlanQuestion:
    """Keep only the latest Codex question, even when a session changes working directories."""

    def __init__(self, session: str):
        key = hashlib.sha256(session.encode()).hexdigest()
        self.path = Path.home() / ".codex" / "pending-plans" / f"{key}.json"

    def show(self, cwd: Path, message: str) -> None:
        """Remembers the question the message ends with; for one that asks for an approval in another way, the reason an
        answer to it will approve nothing."""
        self.path.unlink(missing_ok=True)
        lines = [line for line in message.splitlines() if bare(line)]
        asked = bool(lines) and bare(lines[-1]) in PLAN_QUESTIONS
        run = TaskRun.active(cwd)
        if not asked and not (run and run.awaits_approval() and any(map(asks_for_plan, lines[-3:]))):
            return
        digests = {kind: run.digest(kind) for kind in run.FILES} if run else {}
        why = self._unanswerable(run, digests, lines, asked)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps([str(run.directory) if run else "", digests, why]), encoding="utf-8")

    @staticmethod
    def _of_project(before: str, run: TaskRun) -> bool:
        """Whether the text before `runs/<id>/plan.md` leads to the project of the run: its whole folder name, the variable
        of the state folder, or nothing."""
        if not before.endswith(("/", "\\")):
            return True
        folder = before[:-1]
        if re.search(r"(?:^|[\s`'\"(\[<])(?:\.|\$STATEM_STATE_DIR|\$\{STATEM_STATE_DIR\})$", folder):
            return True
        own = run.directory.parent.parent.name
        return any(re.search(r"(?:^|[/\\\s`'\"(\[<])" + re.escape(own) + "$", text) for text in (folder, unquote(folder)))

    @classmethod
    def _unanswerable(cls, run: TaskRun | None, digests: dict, lines: list[str], asked: bool) -> str:
        """Why the message does not show the plan of the active run and ask to approve it; "" when it does."""
        if run is None:
            return record(None, "message")
        missing = ", ".join(run.FILES[kind] for kind, digest in digests.items() if digest is None)
        if missing:
            return without_files(run, missing)
        if not asked:
            return unrecorded(run, tr("последняя строка сообщения не вопрос «Утвердить? (y/yes) / Отклонить (n/no)»"))
        # The path stands on a line of its own right before the question, or in the few lines there: the steps of the plan
        # may name other plans.
        alone = len(lines) > 1 and PLAN_PATH.search(lines[-2]) and not re.search(r"[\s<]", lines[-2].strip())  # `<!--` hides it
        near = "\n".join(lines[-2:-1] if alone else lines[-5:-1])
        named = [(match.group(1), near[max(0, match.start() - 1000):match.start()]) for match in PLAN_PATH.finditer(near)]
        if any(run_id != run.directory.name or not cls._of_project(before, run) for run_id, before in named):
            return show_again(run, tr("рядом с вопросом назван план другой задачи"))
        if not named:
            return unrecorded(run, tr("перед вопросом нет пути runs/{run}/plan.md", run=run.directory.name))
        return "" if len(lines) > 2 else show_again(run, tr("в сообщении с вопросом нет текста плана"))

    def answer(self, cwd: Path, prompt: str) -> str | None:
        """What to say of the reply to the remembered question; None when it is no approval or there was no question."""
        try:
            content = self.path.read_text(encoding="utf-8")
            self.path.unlink()
        except FileNotFoundError:
            return None
        if reply(prompt) not in ANSWERS:
            return None
        question, run = json.loads(content), TaskRun.active(cwd)
        directory, digests, why = question
        if run and str(run.directory) != directory:
            return show_again(run, tr("после вопроса активной стала другая задача"))
        if run and why and {kind: run.digest(kind) for kind in run.FILES} == digests:
            return why
        return tr(CHANGED) if run and why else record(run, "message", digests)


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
    receipts = (claude_dir() / "review-gate").resolve()
    if (Path.home() / ".codex" / "pending-plans").resolve() in resolved.parents:
        return True
    return receipts == resolved or receipts in resolved.parents or (resolved.name in RUN_RECORDS and "runs" in resolved.parts)


def gated_folder(path: Path, known: dict) -> tuple[Path, Path] | None:
    """The existing folder of a file inside a working copy that is not an agent home, and that copy's root; None when it
    is not gated. The spec and the plan of a run are written before any approval, whatever git says of their folder."""
    if STATE_ROOT.resolve() in path.resolve().parents:
        return None
    folder = path.parent
    while not folder.is_dir() and folder != folder.parent:
        folder = folder.parent
    root = once(known, ("copy", folder), ProjectState(folder).working_copy)
    if root is None:
        return None
    resolved = root.resolve()
    # Only these of a folder CLAUDE_CONFIG_DIR names: projects may lie in it as well.
    homes = [home.resolve() for home in (*(Path.home() / name for name in AGENT_HOMES), *(claude_dir() / name for name in AGENT_PARTS))]
    if resolved == claude_dir().resolve() or any(resolved == home or home in resolved.parents for home in homes):
        return None
    return folder, root


def inside(path: Path, root: Path) -> Path:
    """The path from the root of its working copy, whatever spelling of the root it goes through; whole when none."""
    for parent in path.parents:
        try:
            if parent.samefile(root):
                return path.relative_to(parent)
        except OSError:  # a folder that is not there yet
            continue
    return path


def through_links(path: Path, known: dict) -> list[tuple[Path, Path]]:
    """(path as written, root) for every working copy a linked folder of the path stands in: `.claude/commands` may be
    a link to another repository, whose own path says nothing of the agents."""
    found = []
    for link in path.parents:
        if link.is_symlink():
            root = once(known, ("copy", link.parent), ProjectState(link.parent).working_copy)
            if root is not None:
                found.append((link.parent.resolve().relative_to(root) / path.relative_to(link.parent), root))
    return found


def free_to_edit(path: Path, folder: Path, root: Path, known: dict) -> bool:
    """Small work that needs no spec (rule 41): documentation and text results outside the agents' own files, and
    files git ignores."""
    if all(only_documentation([written], copy, known) for written, copy in [(inside(path, root), root), *through_links(path, known)]):
        return True
    try:
        ignored = subprocess.run(["git", "-C", str(folder), "check-ignore", "-q", str(path)],
                                 capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return ignored.returncode == 0


def refusal(path: Path, copy: Path, run: TaskRun | None) -> str:
    """The commands name the working copy of the file: a run started in another folder does not open it."""
    root = shlex.quote(str(copy))
    if run is None:
        return tr("Правка {path} остановлена: у задачи нет запуска StateM с утвержденным планом (правило 41). "
                  "Начни запуск: cd {root} && statem start ~/.claude/statem/dev-task.yaml --run-id <задача>, запиши в его каталог "
                  "spec.md и plan.md и запроси утверждение обоих по правилу 41. "
                  "Правка без смены поведения (запуск начнется сам): "
                  "python3 ~/.claude/hooks/review_evidence.py no-spec \"<почему>\" --repo {root}",
                  path=str(path), root=root)
    return tr("Правка {path} остановлена: в запуске {run} не утвержден план (или spec.md или plan.md изменен после "
              "утверждения). Покажи полный план и запроси утверждение по правилу 41 с путем runs/{id}/plan.md. "
              "Правка без смены поведения: python3 ~/.claude/hooks/review_evidence.py no-spec \"<почему>\" --repo {root}",
              path=str(path), run=str(run.directory), id=run.directory.name, root=root) + (
        "" if run.was_approved() else  # else the plan changed since: the person has not seen it
        " " + tr("Если человек уже ответил на показанный план и план с тех пор не менялся, попроси его написать «утверждаю план»."))


def decide(payload: dict) -> dict | None:
    cwd = Path(str(payload.get("cwd") or os.getcwd()))
    event = payload.get("hook_event_name") or ""
    tool = payload.get("tool_name") or ""
    session = payload.get("session_id")
    question = PlanQuestion(session) if session and payload.get("turn_id") and not payload.get("agent_id") else None
    if event == "Stop" and question:
        question.show(cwd, payload.get("last_assistant_message") or "")
    if event == "UserPromptSubmit" and not payload.get("agent_id"):  # a subagent's prompt is not the person's
        prompt = str(payload.get("prompt") or "").strip()
        if question:
            result = question.answer(cwd, prompt)
            if result:
                return told(event, result)
        if reply(prompt) in APPROVE_MESSAGES:
            return told(event, record(TaskRun.active(cwd), "message"))
        if reply(prompt) in APPROVE_LABELS:  # a button's name, sent as a message
            run = TaskRun.active(cwd)
            if run and run.awaits_approval():
                return told(event, unrecorded(run, tr("перед ответом не было вопроса об утверждении плана")))
        return None
    if event == "PostToolUse" and tool in QUESTION_TOOLS:
        notes = []
        for header, question, answers in answers_of(payload):
            if approval_header(header) and len(answers) == 1 and approves(answers[0]):
                run, why = run_for(question, cwd)
                notes.append(why or record(run, tool))
        return told(event, "; ".join(notes)) if notes else None
    if event == "PreToolUse" and tool in EDIT_TOOLS:
        known: dict = {}
        for name in edited_files(payload):
            path = Path(name).expanduser()
            path = path if path.is_absolute() else cwd / path
            if evidence_file(path):
                return deny(tr("{path} пишут только review_evidence.py и хуки: квитанции и утверждения человека не правятся вручную.", path=str(path)))
            # Through a link the edit changes another file: both the name as written and that file have to be free.
            for place in dict.fromkeys((path, path.resolve())):
                gated = gated_folder(place, known)
                if gated is None:
                    continue
                folder, root = gated
                run = once(known, ("run", root), lambda: TaskRun.active(root))
                if not (run and run.ready_to_edit()) and not free_to_edit(place, folder, root, known):
                    return deny(refusal(place, root, run))
    return None


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if payload.get("hook_event_name") == "PreToolUse":
            finished, decision = within(DEADLINE, lambda: decide(payload))
            if not finished:
                decision = deny(tr("Правка остановлена: гейт правок не проверил ее за {deadline} с. Повтори ее, а патч из многих файлов "
                                   "раздели. Если отказ повторяется, git или программа рабочей системы не отвечает: скажи об этом человеку.",
                                   deadline=DEADLINE))
        else:
            decision = decide(payload)
    except Exception as error:  # noqa: BLE001 - a guide must not stop work because of its own bug
        print(f"task_gate failed open: {type(error).__name__}: {error}", file=sys.stderr)
        return
    if decision:
        print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
