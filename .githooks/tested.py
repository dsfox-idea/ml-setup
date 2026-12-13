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
    """The latest run of the suite in this copy decides: a pass followed by a failure is a failure."""
    latest = None
    for receipt in ReceiptStore().tests(commit):  # oldest first
        try:
            same_copy = Path(receipt.get("cwd", "")).resolve() == root.resolve()
        except OSError:
            continue
        if same_copy and receipt.get("command") == [*RUNNER, suite]:
            latest = receipt
    return latest is not None and latest.get("exit_code") == 0 and latest.get("clean") is True


if __name__ == "__main__":
    root, commit, suite = sys.argv[1:4]
    sys.exit(0 if tested(Path(root), commit, suite) else 1)
