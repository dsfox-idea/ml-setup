"""Codex's own review of the commits since a base: `codex exec review` that does not obey the code it reads.

Codex takes `.codex/config.toml` of a folder the person trusts, and starts its MCP servers outside the sandbox. The commits
under review may be somebody else's, so the folder is not trusted for this run (CodexReviewer.distrust).

    codex_review.py --base BRANCH [-o FILE] [--repo DIR]

Prints the report, and writes it to FILE. Exit code 0: the whole change was reviewed. 2: it was not, and the reason is printed;
the findings of a review that stopped short are printed as well.
The review of the fast mode (main_push.py review) is the same one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_config import HookConfig, other_vendor_review  # noqa: E402
from hook_text import tr  # noqa: E402
from review_common import CodexReviewer, LimitReached, ReviewPrompt, forget_git_context, run, run_tree  # noqa: E402
from review_evidence import ReviewerChoice  # noqa: E402

REVIEW_SECONDS = 1800
os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")  # Windows: a codex.cmd of the reviewed code is not Codex
# A finding starts its line with the priority; the text of a finding may quote another one.
BLOCKER = re.compile(r'^[\s>*-]*(?:\d+[.)]\s*)?[*_]*\[P[01]\]|"priority"\s*:\s*[01]\b', re.MULTILINE)
# Codex may stop short and still exit 0: it is asked to end a review of the whole diff with these words,
# a sentence of their own ("I cannot say REVIEW COMPLETE" is none).
COMPLETE = re.compile(r"(?:^|[.!?:]\s+)\W*REVIEW COMPLETE\W*$", re.MULTILINE)


def codex_review(root: Path, base: str) -> str:
    """Codex's report on the commits of `root` since `base`; RuntimeError when there is none. The report of a review that
    stopped short lacks COMPLETE."""
    if not other_vendor_review() and not ReviewerChoice.codex_alone():
        raise RuntimeError(tr("отдавать код другому вендору не разрешено (ответ меняется в setup, раздел «Ревью кода»)"))
    if not CodexReviewer.available():
        raise RuntimeError(tr("Codex не установлен или в него не выполнен вход"))
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "review.md"
        instructions = ("Review the diff yourself: start no other reviewer and no review skill. " + tr(ReviewPrompt.SCALE)
                        # Codex reads no AGENTS.md of a folder without trust.
                        + " " + tr(ReviewPrompt.PROJECT_RULES)
                        + " If you read the whole diff, end the overall explanation with the words REVIEW COMPLETE; if you could not, say why instead")
        command = [shutil.which("codex") or "codex", "exec", "review", "--base", base,
                   "-c", "model_reasoning_effort=medium", "-c", "sandbox_mode=read-only", *CodexReviewer.distrust(root),
                   "-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False),
                   "-o", str(report)]
        try:
            result = run_tree(command, "", REVIEW_SECONDS, {**os.environ, **HookConfig().review_child_env(), "REVIEW_CHILD": "1"}, root)
        except subprocess.TimeoutExpired:
            raise RuntimeError(tr("Codex не закончил ревью за {minutes} мин", minutes=REVIEW_SECONDS // 60)) from None
        text = report.read_text(encoding="utf-8").strip() if report.is_file() else ""
        if result.returncode != 0 or not text:
            raise LimitReached.error("codex", result.returncode, (result.stderr or result.stdout or text).strip())
        return text


def start_of(repo: Path, base: str) -> str:
    """The commit the change starts from. origin's branch comes first: a PR is compared with it, and a local main that was not
    pulled lacks what is merged already. A tag of the same name comes last: it could hide the commits."""
    def git(*arguments: str) -> str:
        return run(["git", *arguments], repo, 30).stdout.strip()

    found = next(filter(None, (git("rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}")
                               for name in (f"refs/remotes/origin/{base}", f"refs/heads/{base}", f"refs/remotes/{base}", base))), "")
    if not found:
        raise RuntimeError(tr("в {repo} нет ветки или коммита {base}", repo=repo, base=base))
    start = git("merge-base", found, "HEAD")
    if not start:
        raise RuntimeError(tr("нет общей базы с {default}", default=base))
    if start == git("rev-parse", "HEAD"):
        raise RuntimeError(tr("нет коммитов, которых еще нет в {base}", base=base))
    return start


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="codex_review.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True, help="the branch or commit the change is compared with")
    parser.add_argument("-o", "--output", type=Path, help="a file for the report, outside the repository")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="a folder of the repository (default: the current one)")
    options = parser.parse_args(arguments)
    forget_git_context()
    try:
        repo, output = options.repo.resolve(), options.output and options.output.expanduser().absolute()
        if output and not output.parent.is_dir():
            raise RuntimeError(tr("нет папки {folder} для отчета", folder=output.parent))
        os.chdir(Path(__file__).resolve().parent)  # Windows starts a git.exe of the current folder before the real one
        report = codex_review(repo, start_of(repo, options.base))
        print(report)
        if output:
            output.write_text(report + "\n", encoding="utf-8")
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(tr("Ревью Codex не состоялось: {error}", error=error), file=sys.stderr)
        if isinstance(error, LimitReached):
            print(tr("Лимит Codex исчерпан: сообщи об этом человеку."), file=sys.stderr)
        return 2
    if not COMPLETE.search(report):
        print(tr("Codex прочитал не весь дифф: находки выше верны только для его части, ревью не засчитано."), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
