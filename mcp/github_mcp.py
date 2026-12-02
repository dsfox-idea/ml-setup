"""Starts github-mcp-server with the GitHub CLI's token, read at start and never written anywhere.

    python github_mcp.py <path to github-mcp-server>
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: github_mcp.py <github-mcp-server>", file=sys.stderr)
        return 2
    gh = shutil.which("gh")
    if gh is None:
        print("github MCP: the GitHub CLI (gh) is not on PATH", file=sys.stderr)
        return 1
    token = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, check=False).stdout.strip()
    if not token:
        print("github MCP: gh is not logged in; run `gh auth login`", file=sys.stderr)
        return 1
    environment = {**os.environ, "GITHUB_PERSONAL_ACCESS_TOKEN": token}
    command = [sys.argv[1], "stdio"]
    if os.name == "nt":
        return subprocess.run(command, env=environment, check=False).returncode
    os.execve(command[0], command, environment)
    return 1


if __name__ == "__main__":
    sys.exit(main())
