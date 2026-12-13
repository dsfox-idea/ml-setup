"""Exit 0 when review_evidence holds a passing run of a suite, exactly as the pre-push hook runs it, on a commit.

    python -I .githooks/tested.py <repository root> <commit> <suite folder>

The receipt must be of `uv run --no-project --python 3.12 python -m unittest discover -s <suite>`, run in a clean
copy of this repository at that commit. Anything else (another command, a dirty copy, a failed run) exits 1, and
the hook runs the suite itself.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "layers" / "core" / "hooks"))

from review_evidence import ReceiptStore  # noqa: E402

RUNNER = ["uv", "run", "--no-project", "--python", "3.12", "python", "-m", "unittest", "discover", "-s"]


def tested(root: Path, commit: str, suite: str) -> bool:
    for receipt in ReceiptStore().tests(commit):
        try:
            same_copy = Path(receipt.get("cwd", "")).resolve() == root.resolve()
        except OSError:
            continue
        if receipt.get("exit_code") == 0 and receipt.get("clean") is True and same_copy \
                and receipt.get("command") == [*RUNNER, suite]:
            return True
    return False


if __name__ == "__main__":
    root, commit, suite = sys.argv[1:4]
    sys.exit(0 if tested(Path(root), commit, suite) else 1)
