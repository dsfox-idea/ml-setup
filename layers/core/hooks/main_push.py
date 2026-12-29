"""The fast mode: commits go straight to the main branch, and what a pull request checked is a stage of the push.

Without arguments it is a PreToolUse hook for Claude Code and Codex. A `git push` to main, master or the remote's
default branch passes only when:
- the push stands alone and sends HEAD (the hook sees the repository as it is before the line runs);
- every address it goes to has the main branch where this copy last saw it: the commits are counted from there;
- the repository is the person's: on github.com, owned by their account or by an organization they administer, or
  exempt in review_gate's terms (`direct_push_repos`, the topic agent-direct-push). Any other takes code through a PR;
- every commit that goes out changes at most MAX_LINES lines or says why not in a `Large-Commit: <reason>` line;
- none of them is a merge;
- the diff that goes out has a review on record.
Refused too: a push that deletes or forces the main branch, and a write to code or refs through `gh api`. A forced push of
another branch and a repository topic are asked of the person (Codex, whose hooks cannot ask, refuses them).
Every other command passes. A failure to check stops the push: nothing else stands between it and the main branch.

    main_push.py review [--to REMOTE/BRANCH] [--repo DIR]
        Codex reviews the commits that are not in the main branch yet
    main_push.py reviewed NOTE [--to REMOTE/BRANCH] [--repo DIR]
        records a review made another way, or how its P0-P1 were settled

A record belongs to the content of the diff: the same change split into other commits keeps it, a change of code
needs another.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_config import HookConfig, other_vendor_review  # noqa: E402
from hook_text import tr  # noqa: E402
from review_common import SHELL_TOOLS, CodexReviewer, LimitReached, ReviewPrompt, ShellCommand, hidden_commands, posix_spelling, program_name, reads_powershell, run, run_tree  # noqa: E402
from review_evidence import EvidenceError, Repository, ReviewerChoice, gate_dir  # noqa: E402
from review_gate import DEADLINE, PUSH_OPTIONS_WITH_VALUE, UNREADABLE, UNRESOLVED_PUSH, GhApiCall, ProtectedBranches, ask, command_of, deny, gh_actions, git_arguments, hidden_topic, matches_branch, protected_push, push_positional, push_switches, repository_slug, topic_question, unreadable, unresolved, within  # noqa: E402

MAX_LINES = 500  # added and removed in one commit, all files together
REASON = re.compile(r"^Large-Commit:[ \t]*\S", re.MULTILINE)
# What may accompany a push to the main branch; --no-verify, --force, --all and the like may not.
PUSH_OPTIONS = {"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--progress", "--porcelain"}
# The others an agent may use. The value of an option that is not known here would be taken for the remote or a branch;
# --repo names another remote, and --receive-pack a program to run there.
OTHER_OPTIONS = (PUSH_OPTIONS_WITH_VALUE - {"--repo", "--receive-pack", "--exec"}) | {
    "--all", "--branches", "--mirror", "--tags", "--follow-tags", "--no-follow-tags", "--delete", "-d", "--prune", "--dry-run", "-n",
    "--force", "-f", "--force-with-lease", "--force-if-includes", "--atomic", "--no-atomic", "--thin", "--no-thin", "--signed", "--no-signed",
    "--verify", "--no-verify", "--no-recurse-submodules", "--no-progress", "-4", "--ipv4", "-6", "--ipv6"}
# Programs that may read what the push prints: none of them makes a commit.
READERS = {"tail", "head", "cat", "grep", "rg", "wc", "tee", "echo", "printf", "true"}
REVIEW_SECONDS = 1800
# A finding starts its line with the priority; the text of a finding may quote another one.
BLOCKER = re.compile(r'^[\s>*-]*(?:\d+[.)]\s*)?[*_]*\[P[01]\]|"priority"\s*:\s*[01]\b', re.MULTILINE)
# Codex may stop short and still exit 0: it is asked to end a review of the whole diff with these words,
# a sentence of their own ("I cannot say REVIEW COMPLETE" is none).
COMPLETE = re.compile(r"(?:^|[.!?:]\s+)\W*REVIEW COMPLETE\W*$", re.MULTILINE)


def ls_remote(protected: ProtectedBranches, directory: Path, *arguments: str) -> subprocess.CompletedProcess:
    """An address may name a program to run (`ext::`): only plain protocols are allowed."""
    command = ["git", "ls-remote", *arguments]
    try:
        return run(command, directory if directory.is_dir() else Path.home(), 20,
                   env={**os.environ, "GIT_ALLOW_PROTOCOL": protected.allowed_protocols()})
    except subprocess.TimeoutExpired:  # its text would show the address, which may hold a token
        return subprocess.CompletedProcess(command, 124, "", "")


class NotOwned(ProtectedBranches):
    """The protected branches with no repository exempt: which ones may be pushed to directly is decided later."""

    def __init__(self):
        super().__init__()
        self._defaults: dict[tuple[str, str], set[str]] = {}

    def _addresses(self, directory: Path, remote: str) -> list[str]:
        listed = self._git(directory, ["remote", "get-url", "--push", "--all", remote])
        return listed.splitlines() if listed else []

    def names(self, directory: Path, remote: str) -> set[str]:
        """The default branch is asked of the addresses of the push: this copy may know none, or an old one."""
        key = (str(directory), remote)
        if key not in self._defaults:
            answers = [ls_remote(self, directory, "--symref", "--", url, "HEAD") for url in self._addresses(directory, remote)]
            if any(answer.returncode or (answer.stdout and not answer.stdout.startswith("ref: ")) for answer in answers):
                raise EvidenceError(tr("git ls-remote не ответил, какая ветка в {remote} основная", remote=remote))
            self._defaults[key] = {name for answer in answers for name in re.findall(r"^ref: refs/heads/(\S+)\tHEAD$", answer.stdout, re.MULTILINE)}
        return super().names(directory, remote) | self._defaults[key]

    def exempt(self, directory: Path, remote_or_url: str) -> bool:
        return False

    def remote_has_branches(self, directory: Path, remote: str) -> bool:
        """Only a first push is free, so the addresses that get it are asked: the fetched one may be another."""
        addresses = self._addresses(directory, remote)
        return not addresses or any(self.url_has_branches(directory, url) for url in addresses)


@dataclass
class Commit:
    sha: str
    subject: str
    lines: int
    merge: bool
    explained: bool


class Outgoing:
    """The commits of HEAD that the remote's branch does not have."""

    def __init__(self, directory: Path, remote: str, branch: str):
        self.repository = Repository(directory)
        self.root = self.repository.root
        self.base = f"refs/remotes/{remote}/{branch}"
        self.fetched = self._git("rev-parse", "--verify", "--quiet", self.base + "^{commit}").stdout.strip()
        if not self.fetched:
            raise EvidenceError(tr("ветка {branch} с {remote} не скачана: сначала git fetch {remote}", branch=branch, remote=remote))

    @classmethod
    def of(cls, directory: Path, to: str | None = None) -> "Outgoing":
        """Against `to` (remote/branch), or the main branch of the remote this copy pushes to."""
        if to:
            return cls(directory, *(to.partition("/")[::2]))
        protected, root = ProtectedBranches(), Repository(directory).root
        remote = protected.push_remote(root, protected.current(root)) or "origin"
        head = run(["git", "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD"], root, 20).stdout.strip()
        for name in filter(None, (head.removeprefix(f"{remote}/"), "main", "master")):
            if run(["git", "show-ref", "--verify", "--quiet", f"refs/remotes/{remote}/{name}"], root, 20).returncode == 0:
                return cls(directory, remote, name)
        raise EvidenceError(tr("не найдена основная ветка {remote}: сделай git fetch {remote} или назови ее: --to {remote}/<ветка>", remote=remote))

    def _git(self, *arguments: str) -> subprocess.CompletedProcess:
        return run(["git", *arguments], self.root, 60)

    def sends_head(self, source: str) -> bool:
        return self._git("rev-parse", "--verify", "--quiet", source + "^{commit}").stdout.strip() == self.repository.head()

    def commits(self) -> list[Commit]:
        result = self._git("log", "--numstat", "-M", "--no-color", "--no-ext-diff", "--no-textconv", "--format=%x00%H%x1f%P%x1f%B%x1f", f"{self.base}..HEAD")
        if result.returncode != 0:
            raise EvidenceError(f"git log: {result.stderr.strip()[-300:]}")
        found = []
        for entry in result.stdout.split("\0")[1:]:
            sha, parents, message, stat = entry.split("\x1f", 3)
            counts = [line.split("\t")[:2] for line in stat.splitlines() if line.count("\t") >= 2]
            found.append(Commit(sha, message.strip().split("\n")[0], sum(int(count) for pair in counts for count in pair if count.isdigit()),
                                len(parents.split()) > 1, bool(REASON.search(message))))
        return found

    def digest(self) -> str:
        """Of the whole diff, documents included (rules and skills are documents), as git makes it without the colours and
        external tools of the person's settings. Commits that cancel each other out have no diff: HEAD names them."""
        merge_base = self._git("merge-base", self.base, "HEAD").stdout.strip()
        result = self._git("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--submodule=short",
                           "--full-index", "--binary", merge_base, "HEAD")
        if not merge_base or result.returncode != 0:
            raise EvidenceError(f"git diff: {result.stderr.strip()[-300:]}")
        return hashlib.sha256((result.stdout or self.repository.head()).encode()).hexdigest()

    @property
    def target(self) -> str:
        return self.base.removeprefix("refs/remotes/")


class ReviewRecord:
    """Which diffs were reviewed: one file per diff, named by its digest."""

    def __init__(self, digest: str):
        self.path = gate_dir() / "main-push" / f"{digest}.json"

    def exists(self) -> bool:
        return self.path.is_file()

    def write(self, head: str, note: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_suffix(".tmp")
        partial.write_text(json.dumps({"head": head, "note": note, "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                      ensure_ascii=False, indent=2), encoding="utf-8")
        partial.replace(self.path)


class Ownership:
    """The repositories a remote pushes to: whether all are the person's, and what their branch is at."""

    def __init__(self, protected: ProtectedBranches):
        self.protected = protected

    @staticmethod
    def _urls(directory: Path, remote: str) -> list[str]:
        listed = run(["git", "remote", "get-url", "--push", "--all", remote], directory, 20)
        return listed.stdout.splitlines() if listed.returncode == 0 else []

    def _published(self, directory: Path, url: str, branch: str) -> str:
        """The commit the branch is at there, "" when there is no such branch."""
        result = ls_remote(self.protected, directory, "--", url, f"refs/heads/{branch}")
        if result.returncode != 0:
            raise EvidenceError(tr("git ls-remote не ответил, где сейчас {branch}", branch=branch))  # its error may show the address with a token
        return result.stdout.partition("\t")[0]

    def at(self, commit: str, directory: Path, remote: str, branch: str) -> bool:
        """Whether the branch is at this commit at every address of the push."""
        return all(self._published(directory, url, branch) == commit for url in self._urls(directory, remote))

    @staticmethod
    def _ask(path: str, field: str) -> str | None:
        """The field of GitHub's answer, "" when GitHub says there is no such thing for this account."""
        result = run(["gh", "api", "--hostname", "github.com", path, "-q", field], Path.home(), 10)
        if result.returncode == 0:
            return result.stdout.strip()
        if re.search(r"HTTP 40[34]", result.stderr):
            return ""
        raise EvidenceError(tr("GitHub не ответил, чей это репозиторий: {error}", error=result.stderr.strip()[-200:]))

    def _owner(self, slug: str) -> bool:
        owner = self._ask(f"repos/{slug}", ".owner.login")  # GitHub redirects the old address of a repository handed over
        if not owner:
            return False
        if owner.lower() == self._ask("user", ".login").lower():
            return True
        return self._ask(f"user/memberships/orgs/{owner}", '.state + " " + .role') == "active admin"

    def personal(self, directory: Path, remote: str) -> bool:
        urls = self._urls(directory, remote)
        return bool(urls) and all(self._is_personal(url) for url in urls)

    def _is_personal(self, url: str) -> bool:
        slug, on_github = repository_slug(url), self.protected.on_github(url)
        if not slug:
            return False
        return (slug.lower() in self.protected.config.direct_push_repos() or (on_github and self._owner(slug))
                or self.protected.exempt_slug(slug, on_github))


@dataclass
class Push:
    directory: Path
    remote: str
    source: str

    @classmethod
    def alone(cls, command: str, cwd: Path, protected: ProtectedBranches) -> "Push | None":
        """The push of the line when nothing but `cd` runs before it, only readers of its output after it, and it
        plainly sends one ref; None otherwise. A program before it may make a commit this check does not see."""
        line = ShellCommand(command)
        programs = line.programs(cwd)
        names = [program_name(words[0]) for words, _directory in programs]
        if names.count("git") != 1 or line.substitutions() or re.search(r"\bGIT_\w+=", command):
            return None
        position = names.index("git")
        if set(names[:position]) - {"cd"} or set(names[position + 1:]) - READERS:
            return None
        words, directory = programs[position]
        subcommand, arguments, directory = git_arguments(words, directory)
        if subcommand != "push":
            return None
        positional = [word for word in arguments if not word.startswith("-")]
        if any(word not in PUSH_OPTIONS for word in arguments if word.startswith("-")) or len(positional) > 2:
            return None
        remote = positional[0] if positional else protected.push_remote(directory, protected.current(directory))
        if len(positional) == 2:
            return cls(directory, remote, positional[1].split(":", 1)[0])
        # Settings may send other refs than the checked-out branch.
        configured = protected.configured_targets(directory, remote, protected.current(directory))
        own_refspec = run(["git", "config", "--get-all", f"remote.{remote}.push"], directory, 20).stdout.strip()
        return None if own_refspec or len(configured) != 1 or configured[0] == "*" else cls(directory, remote, "HEAD")


class Question(str):
    """What the person may allow: asked in Claude Code, refused in Codex."""


def forbidden(command: str, cwd: Path, protected: ProtectedBranches) -> str | None:
    """What no review makes acceptable, and a push of any form but the plain one: where it goes is told by git's rules,
    and this check follows only the simple ones. A Question only when nothing on the line is refused."""
    question = None
    actions = {action for action, _slug, _host, _directory in gh_actions(command, cwd)}
    if "topic" in actions:
        question = Question(topic_question())
    if "hidden topic" in actions:
        return hidden_topic()
    if "unresolved" in actions:
        return tr("`gh api` с путем или запросом из переменной, файла или stdin заблокирован: гейт не видит, что он меняет. Подставь путь и текст запроса прямо в команду (`-f query='...'`).")
    if "write" in actions or any(words[1:2] == ["api"] and GhApiCall(words).action() == "merge"
                                 for words, _directory in ShellCommand(command).launched(cwd, {"gh"})):
        return tr("Запись кода или веток через `gh api` остановлена: код попадает в репозиторий через git push.")
    # The settings are read here before the line runs; what it changes in them is not seen.
    changed = bool(re.search(r"\bGIT_(?:CONFIG|DIR)\w*=", command))
    for words, directory in ShellCommand(command).launched(cwd, {"git"}):
        subcommand, arguments, directory = git_arguments(words, directory)
        if subcommand != "push":
            changed = changed or subcommand in ("config", "remote") or (
                subcommand == "branch" and any(word.startswith(("-u", "--set-up")) for word in arguments))
            continue
        if changed:
            return tr("Push остановлен: в этой же строке меняются настройки git, и проверка не видит, куда он уйдет. Запусти его отдельной командой.")
        options = words[1:len(words) - len(arguments) - 1]
        if len(options) % 2 or set(options[::2]) - {"-C"}:
            return tr("Push остановлен: перед push может стоять только -C. С другими параметрами git читает не те настройки, которые видит проверка.")
        switches = push_switches(arguments)
        unknown = [word for word in switches if not (word.partition("=")[0] in PUSH_OPTIONS | OTHER_OPTIONS if word.startswith("--")
                                                     else re.fullmatch(r"-[vqndfu46]+|-o.*", word))]
        if unknown:
            return tr("Push остановлен: параметр {option} проверка не принимает. Напиши его полностью или убери.", option=unknown[0])
        remote, *named = push_positional(arguments) or [protected.push_remote(directory, protected.current(directory)) or ""]
        if remote not in (protected._git(directory, ["remote"]) or "").split():
            return tr("Push остановлен: назови в нем репозиторий по имени из git remote. Адрес, переменную и remote, которого еще нет, проверка не принимает.")
        flags = "".join(word[1:] for word in switches if not word.startswith(("--", "-o")))
        configured = protected._config(directory, f"remote.{remote}.push", "--get-all")
        refs = named or configured
        if "f" in flags or any(word.startswith("--forc") for word in switches) or any(ref.startswith("+") for ref in refs):
            question = Question(tr("Принудительная отправка переписывает историю ветки: только с согласия человека."))
        if "d" in flags or any(word.startswith("--de") for word in switches):
            # Nothing is written, so protected_push does not see it.
            if any(unresolved(ref) or any(matches_branch(ref, main) for main in protected.names(directory, remote)) for ref in refs):
                return tr("Push остановлен: агент не удаляет основную ветку.")
            continue
        # With these settings git sends `feature` to the branch they name, not to feature.
        short = [ref for ref in named if ":" not in ref and not ref.startswith("refs/tags/")]
        if short and (configured or protected._config(directory, "push.default")[:1] in (["upstream"], ["tracking"])):
            return tr("Push остановлен: настройки git могут отправить {ref} в другую ветку. Назови ее в команде: {ref}:<ветка>", ref=short[0])
    return question


def main_branch(command: str, cwd: Path, protected: ProtectedBranches) -> str | None:
    """The main branch the line pushes to. Each push is judged by the line, whose earlier commands may move HEAD or
    the remote, and by the repository as it is: those commands may fail and the shell goes on."""
    pushes = [(words, directory) for words, directory in ShellCommand(command).launched(cwd, {"git"})
              if git_arguments(words, directory)[0] == "push"]
    return protected_push(command, cwd, protected) or next(
        filter(None, (protected_push(shlex.join(words), directory, protected) for words, directory in pushes)), None)


def problems(push: Push, branch: str, protected: ProtectedBranches) -> list[str]:
    """Everything that stops the push, at once: each answer costs the agent a round."""
    outgoing = Outgoing(push.directory, push.remote, branch)
    if not outgoing.sends_head(push.source):
        return [tr("push отправляет не текущий HEAD, а проверяется он: переключись на ветку {source}", source=push.source)]
    if not Ownership(protected).at(outgoing.fetched, push.directory, push.remote, branch):
        return [tr("{branch} там, куда уходит push, стоит не на том коммите, что {target} здесь: сделай git fetch {remote}, а если {remote} отправляет в другой репозиторий, публикуй через PR",
                   branch=branch, target=outgoing.target, remote=push.remote)]
    commits = outgoing.commits()
    if not commits:
        return []
    if not Ownership(protected).personal(push.directory, push.remote):
        return [tr("репозиторий не личный: код попадает в {branch} через рабочую ветку и PR, как в режиме native", branch=branch)]
    found = []
    merges = [commit.sha[:10] for commit in commits if commit.merge]
    if merges:
        found.append(tr("среди коммитов есть слияние ({commits}): сделай git pull --rebase", commits=", ".join(merges)))
    for commit in commits:
        if commit.lines > MAX_LINES and not commit.explained and not commit.merge:
            found.append(tr("в коммите {sha} «{subject}» {lines} строк, можно до {limit}: раздели его по смыслу, а если нельзя, добавь в сообщение строку Large-Commit: <причина>",
                            sha=commit.sha[:10], subject=commit.subject[:80], lines=commit.lines, limit=MAX_LINES))
    if not ReviewRecord(outgoing.digest()).exists():
        found.append(tr("для этих изменений нет ревью: python3 ~/.claude/hooks/main_push.py review --to {target}", target=outgoing.target))
    return found


def decide(payload: dict, protected: ProtectedBranches | None = None) -> dict | None:
    if payload.get("tool_name") not in SHELL_TOOLS:
        return None
    if unreadable(command_of(payload.get("tool_input") or {})):
        return deny(tr(UNREADABLE))
    command = command_of(payload.get("tool_input") or {})
    if not re.search(r"push|\bgh\b", command):
        return None
    try:
        branches = NotOwned()  # one for both readings: it remembers what the remotes answered
        found = refusals(payload, protected or ProtectedBranches(), branches)
        # No push to main in the line as it is.
        if (found is None or isinstance(found, Question)) and reads_powershell(payload["tool_name"], command):
            with hidden_commands():
                found = refusals(payload, protected or ProtectedBranches(), branches, hidden=True) or found
    except Exception as error:  # noqa: BLE001 - nothing else checks this push
        found = [tr("проверка не удалась: {error}", error=f"{type(error).__name__}: {error}")]
    if isinstance(found, Question):
        return ask(payload, found)
    if isinstance(found, str):
        return deny(found)
    return deny(tr("Push в основную ветку остановлен:") + "".join(f"\n- {problem}" for problem in found)) if found else None


def refusals(payload: dict, protected: ProtectedBranches, branches: NotOwned, hidden: bool = False) -> str | list[str] | None:
    """Why the line is refused: a ready answer or the problems of its push to main; None when it has no such push."""
    tool_input = payload.get("tool_input") or {}
    command = posix_spelling(payload["tool_name"], command_of(tool_input))
    cwd = Path(str(tool_input.get("workdir") or payload.get("cwd") or os.getcwd()))
    refused = forbidden(command, cwd, branches)
    if refused and not isinstance(refused, Question):
        return refused
    branch = main_branch(command, cwd, branches)
    if not branch or refused:
        return refused and (tr("Push остановлен: в основную ветку агент не отправляет принудительно, а обычный push в нее запускай отдельной командой.") if branch else refused)
    push = None if hidden else Push.alone(command, cwd, protected)
    if push is None or branch == UNRESOLVED_PUSH:
        return [tr("push в основную ветку запускай отдельной командой без других программ и лишних параметров: git push или git push origin HEAD:<ветка>")]
    return problems(push, branch, protected)


def codex_review(outgoing: Outgoing) -> str:
    """Codex's report on the outgoing commits; RuntimeError when there is none."""
    if not other_vendor_review() and not ReviewerChoice.codex_alone():
        raise RuntimeError(tr("отдавать код другому вендору не разрешено (ответ меняется в setup, раздел «Ревью кода»)"))
    if not CodexReviewer.available():
        raise RuntimeError(tr("Codex не установлен или в него не выполнен вход"))
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "review.md"
        instructions = ("Review the diff yourself: start no other reviewer and no review skill. " + tr(ReviewPrompt.SCALE)
                        + " If you read the whole diff, end the overall explanation with the words REVIEW COMPLETE; if you could not, say why instead")
        command = [shutil.which("codex") or "codex", "exec", "review", "--base", outgoing.fetched,
                   "-c", "model_reasoning_effort=medium", "-c", "sandbox_mode=read-only",
                   "-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False),
                   "-o", str(report)]
        try:
            result = run_tree(command, "", REVIEW_SECONDS, {**os.environ, **HookConfig().review_child_env(), "REVIEW_CHILD": "1"},
                              outgoing.root)
        except subprocess.TimeoutExpired:
            raise RuntimeError(tr("Codex не закончил ревью за {minutes} мин", minutes=REVIEW_SECONDS // 60)) from None
        text = report.read_text(encoding="utf-8").strip() if report.is_file() else ""
        if result.returncode != 0 or not (COMPLETE.search(text) or BLOCKER.search(text)):
            raise LimitReached.error("codex", result.returncode, (result.stderr or result.stdout or text).strip())
        return text


def ready(directory: Path, to: str | None) -> tuple[Outgoing, str]:
    """The outgoing commits and their digest, before a review is made or recorded."""
    outgoing = Outgoing.of(directory, to)
    if outgoing.repository.is_clean(untracked=False) is not True:
        raise EvidenceError(tr("есть незакоммиченные правки: ревью относится к коммитам, сначала закоммить их"))
    if not outgoing.commits():
        raise EvidenceError(tr("нет коммитов, которых еще нет в {base}", base=outgoing.target))
    return outgoing, outgoing.digest()


def review(directory: Path, to: str | None = None) -> int:
    """0: no P0-P1, on record. 1: P0-P1 found, nothing recorded. 2: no review took place."""
    outgoing, digest = ready(directory, to)
    head = outgoing.repository.head()
    option = f" --to {to}" if to else ""
    try:
        report = codex_review(outgoing)
    except (RuntimeError, OSError) as error:
        print(tr("Ревью Codex не состоялось: {error}", error=error), file=sys.stderr)
        if isinstance(error, LimitReached):
            print(tr("Лимит Codex исчерпан: сообщи об этом человеку."), file=sys.stderr)
        if ReviewerChoice.codex_alone():
            print(tr("Повтори, когда Codex снова сможет: отдавать код другому вендору не разрешено (ответ меняется в setup, раздел «Ревью кода»)"), file=sys.stderr)
            return 2
        print(tr("Проведи /code-review high и запиши его: python3 ~/.claude/hooks/main_push.py reviewed \"<кто проверил, что решено по P0–P1>\"{to}", to=option), file=sys.stderr)
        return 2
    print(report)
    if BLOCKER.search(report):
        ReviewRecord(digest).path.unlink(missing_ok=True)  # an earlier review of the same diff saw less
        print(tr("\nЕсть P0–P1: отметки о ревью нет. Сверь их с кодом, подтвержденные исправь, проведи второй круг {review} и запиши его: python3 ~/.claude/hooks/main_push.py reviewed \"<кто проверил, что решено по P0–P1>\"{to}",
                 review="/review" if ReviewerChoice.codex_alone() else "/code-review high", to=option))
        return 1
    now, digest_now = ready(directory, to)
    if (now.repository.head(), digest_now) != (head, digest):
        raise EvidenceError(tr("Пока шло ревью, коммиты изменились: отметки нет, проведи его заново."))
    ReviewRecord(digest).write(head, "codex")
    print(tr("\nP0–P1 нет: ревью записано для {head}.", head=head[:10]))
    return 0


def reviewed(directory: Path, note: str, to: str | None = None) -> int:
    if not note.strip():
        raise EvidenceError(tr("напиши, кто проверил и что решено по P0–P1"))
    outgoing, digest = ready(directory, to)
    head = outgoing.repository.head()
    ReviewRecord(digest).write(head, note.strip())
    print(tr("Ревью записано для {head}.", head=head[:10]))
    return 0


def main(arguments: list[str]) -> int:
    if not arguments:
        finished, decision = within(DEADLINE, lambda: decide(json.loads(sys.stdin.read() or "{}")))
        if not finished:
            decision = deny(tr("Команда остановлена: гейт публикации не проверил ее за {deadline} с. Повтори команду.", deadline=DEADLINE))
        if decision:
            print(json.dumps(decision, ensure_ascii=False))
        return 0
    parser = argparse.ArgumentParser(prog="main_push.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("review", "reviewed"):
        command = commands.add_parser(name)
        command.add_argument("--repo", type=Path, default=Path.cwd())
        command.add_argument("--to", metavar="REMOTE/BRANCH", help="the branch the push goes to; the main branch without it")
        if name == "reviewed":
            command.add_argument("note")
    options = parser.parse_args(arguments)
    try:
        return review(options.repo, options.to) if options.command == "review" else reviewed(options.repo, options.note, options.to)
    except EvidenceError as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
