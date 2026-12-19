"""Whether a pushed commit needs the Windows VM: exit 10 when it does not, anything else (0, an error) when it does.

    python3 -I .githooks/windows_relevant.py <base> <commit>

Hooks, the wizard, the setup scripts, the plugins and the permissions behave differently on Windows (paths, encodings,
processes, two shells). A change to them
that only rewords text does not: a document, the English catalog of the hooks, the reviewer's checklist, or Python
whose syntax tree is the same once docstrings and the strings passed to tr(...) are left out (comments are not in the
tree). Anything else needs the VM, and so does any doubt: a new or deleted file, another kind of file, a file that does
not parse, a failing git.
"""

from __future__ import annotations

import ast
import subprocess
import sys

WINDOWS_PATHS = ("layers/core/hooks/", "ml_setup/", ".githooks/", "bench/", "plugins/", "native/")
WINDOWS_FILES = ("setup.sh", "setup.ps1", "layers/core/layer.json")
TEXT_FILES = ("layers/core/hooks/hook_text_en.py", "layers/core/hooks/review_checklist.md")
NO_VM = 10  # its own code: a Python that fails before main() exits 1, which must not read as "no VM"


class Unworded(ast.NodeTransformer):
    """The tree without what is only text for a person: docstrings and the strings tr() translates."""

    def _drop_docstring(self, node):
        body = getattr(node, "body", None)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            node.body = body[1:] or [ast.Pass()]
        return node

    def generic_visit(self, node):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            self._drop_docstring(node)
        return super().generic_visit(node)

    def visit_Call(self, node):
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id == "tr":
            node.args = [ast.Constant("") if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else arg
                         for arg in node.args]
        return node


def unworded(source: str) -> str:
    return ast.dump(Unworded().visit(ast.parse(source)))


def git(*argv: str) -> str:
    return subprocess.run(["git", *argv], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def exists(revision: str, name: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{revision}:{name}"], capture_output=True).returncode == 0


def needs_windows(name: str, base: str, commit: str) -> bool:
    if not (name.startswith(WINDOWS_PATHS) or name in WINDOWS_FILES):
        return False
    if name in TEXT_FILES:
        # the catalog and the checklist are read by the hooks: a change of their text needs no VM, their loss does
        return not (exists(base, name) and exists(commit, name))
    if name.endswith(".md"):
        return False
    if not name.endswith(".py"):
        return True
    try:
        return unworded(git("show", f"{base}:{name}")) != unworded(git("show", f"{commit}:{name}"))
    except (subprocess.CalledProcessError, SyntaxError, ValueError):
        return True  # new, deleted or not parsing: checked


def main(argv: list[str]) -> int:
    base, commit = argv
    # without renames: a module renamed to a document is a deleted module
    names = [name for name in git("diff", "--name-only", "--no-renames", base, commit).splitlines() if name]
    return 0 if any(needs_windows(name, base, commit) for name in names) else NO_VM


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:  # noqa: BLE001 - when the difference cannot be told, the commit is checked
        sys.exit(0)
