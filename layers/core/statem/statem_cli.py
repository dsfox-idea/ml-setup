"""StateM CLI with a per-project state directory (see ~/.claude/hooks/project_state.py)."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parent.parent / "hooks"))

from project_state import ProjectState  # noqa: E402

os.environ.update(ProjectState(Path.cwd()).environment())

from statem.cli import main  # noqa: E402

sys.exit(main())
