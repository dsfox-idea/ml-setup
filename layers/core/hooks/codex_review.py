"""Codex's own review of the commits since a base: `codex exec review` that does not obey the code it reads.

Codex takes `.codex/config.toml` of a folder the person trusts, and starts its MCP servers outside the sandbox. The commits
under review may be somebody else's, so the folder is not trusted for this run (CodexReviewer.distrust).

    codex_review.py --base BRANCH [-o FILE] [--repo DIR]

Prints the report, and writes it to FILE. Exit code 0: the review took place. 2: it did not, and the reason is printed.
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
# A finding starts its line with the priority; the text of a finding may quote another one.
BLOCKER = re.compile(r'^[\s>*-]*(?:\d+[.)]\s*)?[*_]*\[P[01]\]|"priority"\s*:\s*[01]\b', re.MULTILINE)
# Codex may stop short and still exit 0: it is asked to end a review of the whole diff with these words,
# a sentence of their own ("I cannot say REVIEW COMPLETE" is none).
COMPLETE = re.compile(r"(?:^|[.!?:]\s+)\W*REVIEW COMPLETE\W*$", re.MULTILINE)


def codex_review(root: Path, base: str) -> str:
    """Codex's report on the commits of `root` since `base`; RuntimeError when there is none."""
    if not other_vendor_review() and not ReviewerChoice.codex_alone():
        raise RuntimeError(tr("отдавать код другому вендору не разрешено (ответ меняется в setup, раздел «Ревью кода»)"))
    if not CodexReviewer.available():
        raise RuntimeError(tr("Codex не установлен или в него не выполнен вход"))
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "review.md"
        instructions = ("Review the diff yourself: start no other reviewer and no review skill. " + tr(ReviewPrompt.SCALE)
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
        if result.returncode != 0 or not (COMPLETE.search(text) or BLOCKER.search(text)):
            raise LimitReached.error("codex", result.returncode, (result.stderr or result.stdout or text).strip())
        return text


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="codex_review.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True, help="the branch or commit the change is compared with")
    parser.add_argument("-o", "--output", type=Path, help="a file for the report, outside the repository")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="a folder of the repository (default: the current one)")
    options = parser.parse_args(arguments)
    forget_git_context()
    try:
        # Codex reviews something else when it does not find the base.
        found = run(["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{options.base}^{{commit}}"], options.repo, 30)
        if found.returncode != 0:
            raise RuntimeError(tr("в {repo} нет ветки или коммита {base}", repo=options.repo, base=options.base))
        report = codex_review(options.repo.resolve(), options.base)
        if options.output:
            options.output.write_text(report + "\n", encoding="utf-8")
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(tr("Ревью Codex не состоялось: {error}", error=error), file=sys.stderr)
        if isinstance(error, LimitReached):
            print(tr("Лимит Codex исчерпан: сообщи об этом человеку."), file=sys.stderr)
        return 2
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
