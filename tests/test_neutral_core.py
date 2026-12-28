"""The core belongs to nobody's environment: no person's home folder, mail address or company's server in what the setup
installs. What only one environment has goes to a layer. Hosts are refused unless they are listed here, so a new one needs
a reason, and no internal name has to be written into this test."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY / "layers" / "core" / "hooks"))

from test_support import HermeticTest  # noqa: E402

SHIPPED = ("ml_setup", "layers", "plugins", "native", "skills", "mcp", "setup.sh", "setup.ps1")
HOSTS = {
    "github.com": "the setup's own releases, the programs it downloads and the PRs of the gates",
    "ssh.github.com": "GitHub behind a closed port 22",
    "raw.githubusercontent.com": "the Homebrew installer",
    "cli.github.com": "gh: its packages and its site",
    "astral.sh": "the uv installer",
    "claude.ai": "the Claude Code installer",
    "downloads.claude.ai": "the Claude Code installer",
    "code.claude.com": "the Claude Code documentation",
    "chatgpt.com": "the Codex installer",
    "nodejs.org": "Node.js",
    "deb.nodesource.com": "Node.js packages",
    "registry.npmjs.org": "Claude Code when its installer is out of reach",
    "mcp.context7.com": "the context7 MCP server",
    "127.0.0.1": "this machine",
}
EXAMPLE = re.compile(r"(?:.*\.)?(?:example\.(?:com|org|net)|example|test|invalid)|<.*")
SAMPLES = {"host", "host-alias", "github-work", "b"}  # hosts of the examples in comments
HOME = re.compile(r"(?:/Users|/home|[A-Za-z]:[\\/]{1,2}Users)[\\/]{1,2}([A-Za-z0-9][\w.-]*)")
NO_ONES = {"linuxbrew", "Ann", "x"}  # Homebrew's own folder and the examples in comments
MAIL = re.compile(r"([\w.+-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
URL = re.compile(r"(?:https?|ssh|git|wss?)://(?:[^\s/@\"'`<>]+@)?([A-Za-z0-9][A-Za-z0-9.-]*)")
SCP = re.compile(r"\bgit@([A-Za-z0-9][A-Za-z0-9.-]*):")
# A host named without a scheme: only endings no file or attribute of the code has.
BARE = re.compile(r"(?<![\w.@/-])((?:[a-z0-9-]+\.)+(?:com|net|org|ru|io|dev|ai|app|team|cloud|tech|corp|internal|lan|co|uk|de|eu))\b(?![\w(])", re.I)


def offences(text: str) -> list[str]:
    found = [match.group(0) for match in HOME.finditer(text) if match.group(1) not in NO_ONES]
    found += [match.group(0) for match in MAIL.finditer(text)
              if not EXAMPLE.fullmatch(match.group(2).lower()) and match.group(1) != "git"]  # git@: an address of a repository
    hosts = (match.group(1).rstrip(".") for pattern in (URL, SCP, BARE) for match in pattern.finditer(text))
    return found + [host for host in hosts if host.lower() not in {*HOSTS, *SAMPLES} and not EXAMPLE.fullmatch(host.lower())]


def shipped() -> list[Path]:
    """What the setup is or installs; the installer skips test files."""
    files = [file for top in SHIPPED for file in ([REPOSITORY / top] if (REPOSITORY / top).is_file() else (REPOSITORY / top).rglob("*"))]
    return sorted(file for file in files if file.is_file() and not file.name.startswith("test_")
                  and not {"__pycache__", "tests", "node_modules"} & set(file.relative_to(REPOSITORY).parts))


class NeutralCoreTest(HermeticTest):
    def test_the_core_names_no_ones_environment(self):
        files = shipped()
        self.assertGreater(len(files), 80, "the shipped files are where this test looks")
        found = {str(file.relative_to(REPOSITORY)): bad for file in files
                 if (bad := offences(file.read_text(encoding="utf-8", errors="replace")))}
        self.assertEqual(found, {}, "move it to a layer, or list the host in HOSTS with its reason")

    def test_each_kind_is_found(self):
        for text in ("/Users/maria/dev", "/home/ann/.claude", r"C:\Users\ann\x", r'"C:\\Users\\ann"', "write to ann@corp-mail.ru", "ann@github.com",
                     "https://wiki.corp-name.net/page", "ssh://git@git.corp-name.net/x", "git@vcs:team/x", "http://tracker/API-1",
                     "see wiki.corp-name.ru", "tracker.corp"):
            with self.subTest(text=text):
                self.assertTrue(offences(text))

    def test_examples_and_known_hosts_pass(self):
        for text in ("~/.claude/hooks", "/home/linuxbrew/.linuxbrew/bin", "/Users/<name>/x", "ann@example.com", "https://docs.example.com/x",
                     "https://github.com/o/r.git", "git@github.com:o/r", "http://127.0.0.1:27124", "self.tools.items()", "layer.json, setup.sh"):
            with self.subTest(text=text):
                self.assertEqual(offences(text), [])

    def test_every_listed_host_is_still_used(self):
        text = "\n".join(file.read_text(encoding="utf-8", errors="replace") for file in shipped())
        self.assertEqual([host for host in HOSTS if host not in text], [])


if __name__ == "__main__":
    unittest.main()
