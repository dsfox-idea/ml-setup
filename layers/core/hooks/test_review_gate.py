"""review_gate: which commands publish code to reviewers, and what happens without evidence."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest  # noqa: E402

import hook_config  # noqa: E402
import review_common  # noqa: E402
import review_gate  # noqa: E402
from review_evidence import EvidenceError  # noqa: E402


class Topics:
    """GitHub topics by `owner/name`, without the network."""

    def __init__(self, topics: dict | None = None):
        self.topics, self.asked = {key.lower(): set(value) for key, value in (topics or {}).items()}, []

    def of(self, slug: str) -> set[str]:
        self.asked.append(slug)
        return self.topics.get(slug.lower(), set())


class Branches:
    """A repository on `current` whose remote names `default` as its default branch; `exempt` lists remote names
    or URLs whose repository may take direct pushes."""

    NAMES = review_gate.ProtectedBranches.NAMES

    def __init__(self, current="feature", default="main", remote_empty=False, exempt=(), local=("main", "feature", "fix")):
        self.current_branch, self.default, self.remote_empty, self.exempted = current, default, remote_empty, set(exempt)
        self.local = set(local)

    @staticmethod
    def root(directory: Path) -> str:
        path = os.path.normpath(str(directory))
        repo = os.path.normpath("/tmp/repo")
        return repo if path == repo or path.startswith(repo + os.sep) else path

    def branch_exists(self, directory: Path, name: str) -> bool:
        return name in self.local

    def local_branch(self, directory: Path, name: str) -> bool:
        return name in self.local

    def push_remote(self, directory: Path, branch: str | None) -> str:
        return "origin"

    def push_remotes(self, directory: Path) -> set[str]:
        return {"origin"}

    def only_copy(self, directory: Path, name: str, gone: set[str]) -> bool:
        return False

    def holds(self, directory: Path, revision: str, branch: str) -> bool:
        return False

    def is_here(self, directory: Path, remote: str) -> bool:
        return remote == "."

    def unsaved_changes(self, directory: Path, name: str) -> bool:
        return False

    def current(self, directory: Path) -> str | None:
        return self.current_branch

    def configured_targets(self, directory: Path, remote: str, branch: str | None) -> list[str | None]:
        return [None]

    def names(self, directory: Path, remote: str) -> set[str]:
        return self.NAMES | {self.default}

    def sends_elsewhere(self, directory: Path, remote: str) -> bool:
        return False

    def remote_has_branches(self, directory: Path, remote: str) -> bool:
        return not self.remote_empty

    def url_has_branches(self, directory: Path, url: str, missing_is_empty: bool = False) -> bool:
        return not self.remote_empty

    def exempt(self, directory: Path, remote_or_url: str) -> bool:
        return remote_or_url in self.exempted

    def exempt_slug(self, slug: str | None, on_github: bool = True) -> bool:
        return slug in self.exempted


class ReviewGateTest(HermeticTest):
    def decide(self, command, evidence=None, open_in=(), tool="Bash", key="command", branches=None, agent=None) -> dict | None:
        """The gate decides from the line alone: evidence, open PRs and the agent no longer matter."""
        payload = {"tool_name": tool, "tool_input": {key: command}, "cwd": "/tmp/repo"}
        return review_gate.decide(payload, branches or Branches())

    def test_pr_commands_go_through_the_evidence_tool_in_both_harnesses(self):
        for command in ("gh pr create --fill", "gh pr new --fill", "gh pr create --draft", "gh pr ready 5", "gh -R o/r pr ready 5",
                        "gh pr merge 5 --squash", "git commit -m x && gh pr create", 'URL="$(gh pr create --fill)"',
                        "bash -c 'gh pr merge 3'", "gh api -X PUT repos/o/r/pulls/3/merge"):
            for tool, key in (("Bash", "command"), ("exec_command", "cmd")):
                with self.subTest(command=command, tool=tool):
                    reason = self.decide(command, tool=tool, key=key)["hookSpecificOutput"]["permissionDecisionReason"]
                    self.assertIn("review_evidence.py", reason)
        self.assertIn("merge", self.decide("gh pr merge 5")["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_command_with_a_nul_byte_is_refused(self):
        for command in ("git push origin main\0", "git push \0 origin main", "git -C /tmp/a\0b push origin main",
                        "cd /tmp/\0x && git push", "git status \0", "cd /tmp/\ud800; git push origin main"):
            for tool in ("Bash", "PowerShell"):
                with self.subTest(command=command, tool=tool):
                    self.assertIn("NUL", self.decide(command, tool=tool)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertFalse(self.denied(self.decide("printf 'a\\0b' | xargs -0 ls")), "the two characters are no NUL byte")

    def test_powershell_is_read_like_bash(self):
        for command in ("git push origin main", "Set-Location C:\\dev\\repo; git push origin main",
                        "& 'C:\\Program Files\\Git\\cmd\\git.exe' push origin main", "if ($?) { git push origin main }",
                        "try { git push origin main } catch { Write-Output $_ }", "git push origin `\n  main",
                        'Write-Output "C:\\dir\\"; git push origin main', 'Write-Output "a `" b"; git push origin main',
                        "foreach ($name in 'main') { git push origin $name }", "gh pr merge 5 --squash", "git reset --hard",
                        "$out = git push origin main 2>&1", "$env:OUT = git push origin main", "$r.Url = gh pr merge 5",
                        "$r['x'] = git push origin main", "[string[]]$a, $b = git push origin main", "# {x} it's\ngit push origin main # that's",
                        "pwsh -Command \"gh pr merge 5\"", "iex 'git push origin main'",
                        "git reset (git merge-base HEAD main) --hard", "git -C (Resolve-Path ..\\repo) push origin main", "<# note #> git push origin main",
                        "git commit -m @'\nIt's done\n'@\ngit push origin main"):
            with self.subTest(command=command):
                self.assertTrue(self.stopped(self.decide(command, tool="PowerShell")))
        for command in ("git push origin feature", "git status", "Get-Content 'C:\\dev\\x.txt'", 'Write-Output "git push origin main"',
                        "Get-ChildItem | Where-Object { $_.Name -match 'main' }", "git commit -m 'why git push origin main fails'",
                        "git log --format='%h {x}' -3", "<# git push origin main #> git status",
                        "git status # if ($ok) { git push origin main }", "$x -match 'a=git push origin main'",
                        "git push origin feature *>&1", "git push origin feature *> log.txt", "Get-Content r\\approvals.json | ConvertFrom-Json",
                        "git commit -m @'\nWhy it's wrong to run\ngit push origin main\n'@",
                        'git commit -m @"\nsay "hi"\ngit push origin main\n"@; git push origin feature'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, tool="PowerShell"))

    def test_powershell_hides_no_command_behind_its_own_syntax(self):
        for command in ("git reset `\r\n  --hard", "git push origin `\r\n  HEAD:main", "return gh pr create --fill",
                        "function Publish { return gh pr create --fill }", "if ($a) { 1 } return git push origin main",
                        "@{Url = gh pr create --fill}", "$r = [pscustomobject]@{\n  Name = 'x'\n  Url = gh pr create --fill\n}",
                        "@{ 'a b' = 1; Url = git push origin main }", 'Invoke-Expression -Command "gh pr merge 5"',
                        "iex -Command:'git push origin main'", "iex '-1; git push origin main'", "iex \"-not `$x; gh pr merge 5\"",
                        '@{"$(git push origin main)" = 1}', '@{a = 1; "$(git reset --hard)" = 2}', "git -c @{a=1} reset --hard",
                        "git push -o @{a=1} origin main", "if (1) {} $r[(gh pr merge 5)] = 1", "git -c ${a}$b=1 push origin main",
                        '$h = @{"a`"=" = 1}; gh pr merge 5; $k = @{"b`"=" = 1}'):
            with self.subTest(command=command):
                self.assertTrue(self.stopped(self.decide(command, tool="PowerShell")))
        for command in ("return git push origin feature", "@{Url = 'gh pr create --fill'}", "@{ Note = 'x'; Url = git status }",
                        "Write-Output return; git status", "Invoke-Expression -Command 'git push origin feature'"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, tool="PowerShell"))

    def test_powershell_git_and_gh_start_a_command_wherever_they_stand(self):
        for command in ("if ($skip) { return } $url = gh pr create --fill", "if ($skip) {return}return gh pr create --fill",
                        '@{"$branch" = gh pr create --fill}', "Invoke-Expression -Verbose 'gh pr merge 5'",
                        "Write-Information -Tags git -MessageData @{Url = gh pr create --fill}",
                        "iex -ErrorAction Stop 'git push origin main'", "iex 'if ($a) {return}return gh pr merge 5'",
                        "pwsh -Command 'if ($a) {return}return git push origin main'",
                        '@{"$branch" = git push origin main}', '@{"$k" = git reset --hard}',
                        "iex -ErrorAction Stop -Command:'gh pr merge 5'", "if ($a) {return}return C:\\Git\\cmd\\git.exe push origin main",
                        "if ($a) {return}return iex 'gh pr merge 5'", "if ($a) { return } $url = pwsh -c 'git push origin main'",
                        # git and gh as arguments or text: the reading of the line as it is still holds
                        'git push gh -o $(Get-Date) main', "sudo -u git bash -c 'git push origin main'",
                        'Write-Host git "$(Get-Date)"; git push origin main; Write-Host git "$(Get-Date)"',
                        "Write-Host Tip: gh repo create x --source .; git push origin main",
                        "git push git main", "git push gh HEAD:main 2>&1", "git -C gh push origin main",
                        "git push git feature; git push origin main", "$x = (git -C git push origin main)"):
            with self.subTest(command=command):
                self.assertTrue(self.stopped(self.decide(command, tool="PowerShell")))
        for command in ("Get-Command git -ErrorAction SilentlyContinue", "winget install --id Git.Git; git status",
                        "if (Get-Command gh -ErrorAction SilentlyContinue) { gh auth status }", "Get-Process git | Stop-Process",
                        "$sha = git rev-parse HEAD; Write-Output $sha", "Write-Host 'Running git push origin main'",
                        "git add git.md; git commit -m 'docs: gh pr merge is refused'; git push origin feature",
                        "iex -Verbose 'git status'", "git push git feature", "git -C C:\\src\\git push origin feature", "git -C gh push origin feature 2>&1 | Out-Null"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, tool="PowerShell"))

    def test_a_folder_named_git_is_no_command(self):
        with review_common.hidden_commands():
            for command in ("git -C C:/src/git push origin HEAD", "git -C git status"):
                self.assertEqual(review_gate.posix_spelling("PowerShell", command), command)

    def test_a_printed_switch_of_the_branch_is_not_relied_on(self):
        for command in ("Write-Host git switch -c topic; git push origin HEAD", "iex Write-Host 'git switch -c topic'; git push"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, tool="PowerShell", branches=Branches(current="main"))))

    def test_a_branch_switched_to_under_a_condition_is_not_relied_on(self):
        on_main = Branches(current="main")
        for tool, command in (("PowerShell", "if ($make) { git switch -c topic }; git push origin HEAD"),
                              ("PowerShell", "try { git switch -c topic } catch { }\ngit push origin HEAD"),
                              ("PowerShell", "if ($a) { if ($b) { git switch -c topic } }; git push origin HEAD"),
                              ("Bash", "pwsh -Command 'if ($make) { git switch -c topic }; git push origin HEAD'")):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, tool=tool, branches=on_main)))
        for tool in ("PowerShell", "Bash"):
            self.assertIsNone(self.decide("git switch -c topic; git push origin HEAD", tool=tool, branches=on_main))
        for command in ("git switch -c topic; if ($?) { git push origin HEAD }", "if ($make) { git switch -c topic; git push origin HEAD }",
                        "if (Test-Path VERSION) { Get-Content VERSION }; git switch -c topic; git push origin HEAD"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, tool="PowerShell", branches=on_main))

    def test_powershell_directory_commands_are_followed(self):
        for line, expected in (("Push-Location C:/other; try { git push } finally { Pop-Location }", "other"), ("if ($v) { 1 } Set-Location C:/other; git push", "$unknown_cd"),
                               ("sl C:/other; git push", "other"), ("pushd -Path C:/other; git push", "other"),
                               ("Push-Location C:/other; Pop-Location; git push", "$unknown_cd"), ("popd; git push", "$unknown_cd")):
            with self.subTest(line=line):
                command = review_gate.ShellCommand(review_gate.posix_spelling("PowerShell", line))
                self.assertEqual(command.launched(Path("/tmp/repo"), {"git"})[-1][1].name, expected)

    def test_a_command_inside_a_windows_shell_is_read(self):
        for command in ('cmd /c "git push origin main"', "powershell.exe -NoProfile -Command 'git push origin main'", 'cmd.exe //c "gh pr merge 5"',
                        "timeout 60 pwsh -c 'cd x; git push origin main'"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command)))
        self.assertIsNone(self.decide("powershell -NoProfile -Command 'git push origin feature'"))
        self.assertIsNone(self.decide('cmd /c git commit -m "docs; git push origin main is refused"'))
        self.assertTrue(self.denied(self.decide("powershell -File x.ps1 -Command cat review-gate/x")), "x.ps1 may write the receipt")

    def test_a_program_named_with_exe_is_the_same_program(self):
        for command in ("git.exe push origin main", "/c/git/cmd/git.exe push origin main", "sudo git.exe push origin main",
                        "gh.exe pr merge 5", "bash.exe -c 'git push origin main'"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command)))
        self.assertIsNone(self.decide("git.exe push origin feature"))

    def test_a_request_of_a_layers_hosting_goes_through_publish(self):
        class Forge(review_common.HostingAdapter):
            names, hosts, publishing = ("forge",), ("git.example.test",), (("request", "create"), ("open",))

        def asked(command):
            decision = review_gate.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/tmp/repo"}, Branches())
            return (decision or {}).get("hookSpecificOutput", {}).get("permissionDecision")

        module = types.ModuleType("vcs_workplace")
        module.adapters = lambda: [Forge()]
        with mock.patch.dict(sys.modules, {"vcs_workplace": module}):
            for command in ("forge request create --title x", "url=$(/opt/forge open)", "git push -u origin feature && forge request create",
                            "forge request -R o/r create", "forge --verbose request create", "forge -C /tmp --json request --web create", "forge --state open"):
                self.assertEqual(asked(command), "deny", command)
            for command in ("forge request list", "forge", "forge list --state open", "forge request list create", "echo forge open", "git push -u origin feature"):
                self.assertIsNone(asked(command), command)
            self.assertEqual(asked("forge " + "-v " * 2000 + "request create"), "deny", "many options hold nothing up")
            module.adapters = lambda: 1 / 0
            self.assertIsNone(asked("forge open"))
            for command in ("gh pr create", "glab mr create"):
                self.assertEqual(asked(command), "deny", "a layer that does not load takes nothing else away")

    def test_a_merge_request_on_gitlab_goes_through_publish(self):
        for command in ("glab mr create --fill", "glab mr new -t x", "glab mr for 42", "git push -u origin feature && glab -R o/r mr create",
                        "glab mr new-for 34", "glab mr create-for 34", "glab mr for-issue 34", "glab stack sync", "glab mr update 7 --title x --ready",
                        "glab mr update -r", "glab mr update 7 -yr", "glab mr update 7 --ready=true"):
            with self.subTest(command=command):
                self.assertIn("publish", self.decide(command)["hookSpecificOutput"]["permissionDecisionReason"])
        for command in ("glab mr merge 7 --yes", "glab mr accept 7", "glab api -X PUT projects/1/merge_requests/7/merge",
                        "glab api graphql -f query='mutation { mergeRequestAccept(input: {iid: \"7\"}) { errors } }'"):
            with self.subTest(command=command):
                self.assertIn("вливает человек", self.decide(command)["hookSpecificOutput"]["permissionDecisionReason"])
        for command in ("glab mr list", "glab mr view 7", "glab mr rebase 7", "glab api projects/1/merge_requests/7", "glab issue create -t x", "glab mr note 7 -m create"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))

    def told(self, command, directory="/tmp/repo", **payload) -> tuple[str, str]:
        """(allow, ask or deny; the reason)."""
        answer = review_gate.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(directory), **payload}, Branches())
        answer = (answer or {}).get("hookSpecificOutput", {})
        return answer.get("permissionDecision", "allow"), answer.get("permissionDecisionReason", "")

    def test_a_request_opened_or_made_ready_through_an_api_goes_through_publish(self):
        for command in ("gh api repos/o/r/pulls -f title=x -f head=feature -f base=main", "gh api -X POST repos/{owner}/{repo}/pulls --input body.json",
                        "gh api repositories/1/pulls -f title=x", "gh api graphql -f query='mutation { createPullRequest(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { revertPullRequest(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) { clientMutationId } }' -f id=x",
                        "glab api projects/1/merge_requests -f title=x -f source_branch=feature", "glab api -X POST 'projects/1/merge_requests?title=x'",
                        "glab -R o/r api projects/:id/merge_requests --form title=x",
                        "glab api graphql -f query='mutation { mergeRequestCreate(input: {title: \"Draft: x\"}) { errors } }'",
                        "glab api graphql -f query='mutation { mergeRequestSetDraft(input: {iid: \"7\", draft: false}) { errors } }'",
                        "glab api graphql -f query='mutation($d: Boolean!) { mergeRequestSetDraft(input: {iid: \"7\", draft: $d}) { errors } }' -F d=false",
                        "git push -o merge_request.create origin feature", "git push -omerge_request.create -u origin feature",
                        "git push -uo mr.create origin feature", "git push origin feature --push-option=merge_request.create",
                        "git push --push-option merge_request.create -o merge_request.draft origin feature",
                        "git -c push.pushOption=merge_request.create push origin feature", "git push -o $'merge_request.create' origin feature", "gh pr revert 5",
                        "glab mr update 7 -rd 'New text'", "glab mr update 7 -yrt 'Draft: x'",
                        "glab api graphql -f query='mutation { a: mergeRequestSetDraft(input: {iid: \"7\", draft: true}) { errors } b: mergeRequestSetDraft(input: {iid: \"8\", draft: false}) { errors } }'"):
            with self.subTest(command=command):
                decision, reason = self.told(command)
                self.assertEqual(decision, "deny")
                self.assertIn("publish", reason)
        for command in ("gh api repos/o/r/pulls", "gh api -X GET repos/o/r/pulls -f state=open", "gh api repos/o/r/pulls/7/comments -f body=x",
                        "gh api graphql -f query='mutation { addPullRequestReview(input: {body: \"x\"}) { clientMutationId } }'",
                        "gh api graphql -f query='query { repository { pullRequest { title } } }'",
                        "gh api graphql -f query='{ search(query: \"createPullRequest\", type: ISSUE, first: 5) { issueCount } }'",
                        "glab api projects/1/merge_requests", "glab api -X GET projects/1/merge_requests -f state=opened", "glab api projects/1/issues -f title=x",
                        "glab api graphql -f query='mutation { mergeRequestSetDraft(input: {iid: \"7\", draft: true}) { errors } }'",
                        "glab api graphql -f query='query { project(fullPath: \"o/r\") { mergeRequests { nodes { title } } } }'",
                        "git push -o ci.skip origin feature", "git push -o merge_request.label=x origin feature", "git push -o merge_request.draft origin feature",
                        "git log --grep merge_request.create"):
            with self.subTest(command=command):
                self.assertEqual(self.told(command)[0], "allow")

    def test_a_repository_that_takes_direct_writes_takes_no_pull_request_beside_one(self):
        command = "gh api graphql -f query='mutation { createRef(input: {}) { clientMutationId } createPullRequest(input: {}) { clientMutationId } }'"
        self.assertTrue(self.denied(self.decide(command, branches=Branches(exempt={"origin"}))))

    def test_a_long_text_for_gitlab_is_read_in_time(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "q.graphql").write_text("mutation { createNote(input: {}) }" + '\\"' * 160_000, encoding="utf-8")
            for command in ("glab api graphql -F query=@q.graphql", "; ".join(["glab mr note 7 -m ok"] * 100 + ["echo x | glab mr note 7"] * 20)):
                started = time.monotonic()
                self.assertEqual(self.told(command, folder)[0], "allow")
                self.assertLess(time.monotonic() - started, 10, command[:40])

    def test_a_call_that_hides_what_it_does_to_a_request_is_refused(self):
        for command in ('glab api -X POST "projects/1/$RESOURCE" -f title=x', 'glab api graphql -f query="$Q"', "glab api graphql -F query=@missing.graphql", 'glab api graphql -f query="$(./make-query)"', 'glab api -X POST "$URL"',
                        'glab api -X PUT "projects/1/merge_requests/7/$ACTION"', 'glab api "$URL" -f title=x -f source_branch=feature'):
            with self.subTest(command=command):
                decision, reason = self.told(command)
                self.assertEqual(decision, "deny")
                self.assertIn("`glab api` с путем", reason)
        for command in ('glab api "$URL"', 'glab api -X PUT "projects/$ID/merge_requests/$IID" -f labels=x', 'glab api "projects/$ID/merge_requests/7/notes" -f body=ok',
                        'glab api "projects/$ID/issues/$N/notes" -f body=ok'):
            with self.subTest(command=command):
                self.assertEqual(self.told(command)[0], "allow")

    def test_the_user_a_command_runs_as_is_no_program(self):
        for command in ("sudo -u git glab mr merge 7", "sudo -u git glab mr create --fill", "sudo -u glab git push -o merge_request.create origin feature"):
            self.assertEqual(self.told(command)[0], "deny", command)

    def test_a_request_on_gitlab_is_merged_by_the_person_however_it_is_asked_for(self):
        for command in ("git push -o merge_request.auto_merge origin feature", "git push -o merge_request.merge_when_pipeline_succeeds origin feature",
                        "glab api -X POST projects/1/merge_trains/merge_requests/7"):
            with self.subTest(command=command):
                self.assertIn("вливает человек", self.told(command)[1])

    def test_a_line_gitlab_carries_out_is_refused_in_a_text_sent_to_a_request(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "body.md").write_text("Checked.\r\n/Ready\r\n", encoding="utf-8")
            Path(folder, "body.json").write_text('{"body": "Checked.\\n/merge"}', encoding="utf-8")
            Path(folder, "query.graphql").write_text('mutation { createNote(input: {body: """\n/ready\n"""}) { errors } }', encoding="utf-8")
            Path(folder, "docs").mkdir()
            Path(folder, "docs", "note.md").write_text("/merge", encoding="utf-8")
            Path(folder, "plain.md").write_text("Write /ready:\n```\n/ready\n```\n", encoding="utf-8")
            for command in ("glab mr note 7 -m /ready", "glab mr note 7 -m/ready", "glab mr note create 7 --message='Checked.\n/merge'", "glab mr note 7 -m $'Checked.\\n/merge'",
                            "glab -R o/r mr note 7 -m '/title Add cache'", "glab mr comment 7 -m '/MERGE now'", "glab mr update 7 -d /ready",
                            "glab mr update 7 --description '/merge ' --draft", "echo /ready | glab mr note 7", "printf '%s\\n' ok /ready | glab mr note 7",
                            "glab mr note 7 <<'EOF'\nChecked.\n/ready\nEOF", "glab mr note 7 <<-EOF\n\t/ready\n\tEOF", "glab mr note 7 <<< /ready",
                            "bash -c 'glab mr note 7 -m /ready'", "glab mr note 7 < body.md", "cat body.md | glab mr note 7", 'glab mr note 7 -m "$(cat body.md)"',
                            "glab mr update 7 --description-file body.md", "glab mr update 7 --description-file=body.md", "cd /tmp && glab mr note 7 < '" + folder + "/body.md'",
                            "glab api projects/1/merge_requests/7/notes -f body=/ready", "glab api -X PUT projects/1/merge_requests/7 -f description=/merge",
                            "glab api -X POST 'projects/1/merge_requests/7/notes?body=%2Fmerge'", "glab api projects/1/merge_requests/7/notes -F body=@body.md",
                            "glab api -X POST projects/1/merge_requests/7/notes --input body.json",
                            "echo '{\"body\": \"/ready\"}' | glab api -X POST projects/1/merge_requests/7/discussions --input -",
                            "glab api graphql -f query='mutation { createNote(input: {noteableId: \"x\", body: \"ok\\n/ready\"}) { errors } }'",
                            "glab api graphql -f query='mutation($b: String!) { createNote(input: {body: $b}) { errors } }' -f b=/merge",
                            "glab api graphql -F query=@query.graphql", "glab mr note 7 -m $'/ready'", "glab mr note 7 -m$'/merge\\nthanks'",
                            "glab api projects/1/merge_requests/7/notes -f body=$'/ready\\n'", "glab mr note 7 <<\\EOF\n/ready\nEOF", "glab mr note 7 <<'END-OF'\n/ready\nEND-OF",
                            "glab api -X POST projects/1/merge_requests/7/notes --input - <<'EOF'\n{\"body\": \"/ready\"}\nEOF", "bash -c 'glab mr note 7 < body.md'",
                            "bash -c 'glab mr note 7 <<< /ready'", "glab mr note 7 <\\\n body.md", 'glab mr note 7 -m "$(head -5 body.md)"', "cd docs && cat note.md | glab mr note 7",
                            "cd docs && glab mr note 7 < note.md", "cat body.md | glab mr update 7 --description-file -", "glab mr note 7 -m '```a``` is done\n/ready\n```\nb\n```'",
                            "glab mr note 7 -m '```\na\n  ```\n/ready\n```\nb\n```'", "glab mr note 7 -m '```\na\n````\n/ready\n```\nb\n```'",
                            "glab mr note 7 -m \"$(cat <<'EOF'\nChecked.\n/ready\nEOF\n)\"", "glab mr update 7 -d \"$(cat <<'EOF'\n/merge\nEOF\n)\"", 'glab mr note 7 -m "$(<body.md)"',
                            "glab api projects/1/merge_requests/7/notes -f body=\"$(cat <<'EOF'\n/ready\nEOF\n)\"",
                            "cat > new.md <<'EOF'\n/ready\nEOF\nglab mr update 7 --description-file new.md", "echo /ready > new.md && glab api projects/1/merge_requests/7/notes -F body=@new.md",
                            "glab mr note 7 -m $'Checked.\\r\\n/ready\\r\\n'", "jq -Rs '{body: .}' body.md | glab api -X POST projects/1/merge_requests/7/notes --input -",
                            "jq -n --arg b /ready '{body: $b}' | glab api -X POST projects/1/merge_requests/7/notes --input -",
                            "glab mr note 7 -m '```\na\n``` \n/ready\n```\nb\n```'", "git push -o merge_request.description='Adds cache\\n/ready' origin feature"):
                with self.subTest(command=command):
                    decision, reason = self.told(command, folder)
                    self.assertEqual(decision, "deny")
                    self.assertIn("выполнит ее как команду", reason)
            for command in ("Get-Content body.md | glab mr note 7", "gc body.md | glab mr note 7", "Write-Output /ready | glab mr note 7", "'/ready' | glab mr note 7",
                            "@'\nChecked.\n/ready\n'@ | glab mr note 7"):
                with self.subTest(powershell=command):
                    self.assertIn("выполнит ее как команду", self.told(command, folder, tool_name="PowerShell")[1])
            for command in ("glab mr note 7 -m 'Write /ready when it is done, or /merge'", "glab mr note 7 -m '/merge_requests/7 is the old one'", "glab mr note 7 -m '/draft'",
                            "glab mr note 7 -m 'a=/ready'", "glab mr note 7 -m '/title Draft: Add cache'", "glab mr note 7 < plain.md", "glab mr note 7 < missing.md",
                            "glab mr note 7 -m \"it's\" < '", "glab mr note 7 -m \"$BODY\"", 'glab mr note 7 -m "Fixed in $(git rev-parse HEAD)"', "echo 'see /ready' | glab mr note 7", "glab mr note 7 -m '````\n```\n/ready\n````'", "glab mr view 7", "echo /ready", "glab mr note 7 -m ok && echo /ready", "cat body.md; glab mr update 7 --label x", "glab issue note 7 -m /ready",
                            "glab api projects/1/issues/7/notes -f body=/ready", "glab api projects/1/merge_requests/7/notes -f body='Fixed in abc'",
                            "git push -o merge_request.description='Adds /ready' origin feature"):
                with self.subTest(command=command):
                    self.assertEqual(self.told(command, folder)[0], "allow")

    def test_a_new_title_that_may_end_a_draft_is_the_persons_to_allow(self):
        for command in ("glab mr update 7 --title 'Add cache'", "glab mr update 7 --title='Add cache'", "glab mr update 7 -yt 'Add cache'", "glab mr update -tready 7",
                        'glab mr update 7 --title "$TITLE"', "glab mr update 7 --fill --yes", "glab mr update 7 -fy", "glab mr update 7 --fill-title",
                        "glab mr update 7 --title x --draft=false", "glab mr update 7 -d draft --title x", "glab api -X PUT projects/1/merge_requests/7 -f title=x",
                        "glab api -X PUT 'projects/1/merge_requests/7?title=x'", "echo '{\"title\": \"x\"}' | glab api -X PUT projects/1/merge_requests/7 --input -",
                        "glab api graphql -f query='mutation { mergeRequestUpdate(input: {iid: \"7\", title: \"x\"}) { errors } }'",
                        "jq -n --arg title 'Add cache' '{title: $title}' | glab api -X PUT projects/1/merge_requests/7 --input -",
                        "glab api graphql -f query='mutation { mergeRequestUpdate(input: {iid: \"7\", title:\n  \"x\"}) { errors } }'",
                        "glab api graphql -f query='mutation { a: mergeRequestUpdate(input: {title: \"Draft: x\"}) { errors } b: mergeRequestUpdate(input: {title: \"x\"}) { errors } }'",
                        "glab api graphql -f query='mutation($t: String!) { mergeRequestUpdate(input: {iid: \"7\", title: $t}) { errors } }' -f t=x",
                        "git push -o merge_request.title='Add cache' origin feature", "git push -o merge_request.title=x -o merge_request.draft origin feature"):
            with self.subTest(command=command):
                decision, reason = self.told(command)
                self.assertEqual(decision, "ask")
                self.assertIn("Draft:", reason)
                self.assertEqual(self.told(command, turn_id="1")[0], "deny", "a hook cannot ask in Codex")
        for command in ("glab mr update 7 --title 'Draft: Add cache'", "glab mr update 7 -t '[draft] Add cache'", "glab mr update 7 --draft --title x", "glab mr update 7 --title x --wip",
                        "glab mr update 7 --fill --draft", "glab mr update 7 --fill-description", "glab mr update 7 --label title", "glab mr update 7 -d 'New title'",
                        "glab mr update 7 --fill --title 'Draft: x'", "glab mr update 7 --title $'Draft: x'", "echo '{\"labels\": \"x\"}' | glab api -X PUT projects/1/merge_requests/7 --input -",
                        "glab api graphql -f query='mutation($title: String!) { mergeRequestUpdate(input: {iid: \"7\", title: $title}) { errors } }' -f title='Draft: x'", "glab api -X PUT projects/1/merge_requests/7 -f title=\"Draft: $(date)\"",
                        "glab api graphql -f query='mutation($t: String!) { mergeRequestUpdate(input: {iid: \"7\", title: $t}) { errors } }' -f t='Draft: x'", "glab api -X PUT projects/1/merge_requests/7 -f title='Draft: x'",
                        "glab api -X PUT projects/1/merge_requests/7 -f labels=x", 
                        "glab api graphql -f query='mutation { mergeRequestUpdate(input: {iid: \"7\", title: \"Draft: x\"}) { mergeRequest { title } } }'"):
            with self.subTest(command=command):
                self.assertEqual(self.told(command)[0], "allow")
        self.assertEqual(self.told("glab mr update 7 --title x && glab mr note 7 -m /merge")[0], "deny", "a yes to the title lets nothing refused through")

    def test_a_published_branch_takes_its_commits_through_publish(self):
        def config(args, cwd, timeout=300, env=None):
            if args[:3] == ["git", "rev-parse", "--abbrev-ref"]:
                return subprocess.CompletedProcess(args, 0, "feature\n", "")
            marked = args[:3] == ["git", "config", "--get"] and args[3] == "branch.feature.ml-setup-published"
            return subprocess.CompletedProcess(args, 0 if marked else 1, "true\n" if marked else "", "")

        with mock.patch.object(review_gate, "run", side_effect=config):
            for command in ("git push", "git push origin feature", "git push -u origin HEAD", "git push origin fix:feature"):
                with self.subTest(command=command):
                    self.assertIn("publish", self.decide(command)["hookSpecificOutput"]["permissionDecisionReason"])
            for command in ("git push --force-with-lease=refs/heads/topic origin topic feature", "git push origin +topic feature",
                            "git push --force-with-lease=topic:abc123 origin feature"):
                with self.subTest(command=command):
                    self.assertTrue(self.denied(self.decide(command)), "feature goes out as usual, whatever is forced beside it")
            for command in ("git push --force origin feature", "git push origin +feature", "git push --force-with-lease",
                            "git push --force-with-lease=feature:abc123 origin feature", "git push --force-with-lease=refs/heads/feature origin"):
                with self.subTest(command=command):
                    self.assertEqual(self.decide(command)["hookSpecificOutput"]["permissionDecision"], "ask")
            self.assertIsNone(self.decide("git push origin other"))
            self.assertIsNone(self.decide("git push --dry-run"))

    def test_receipts_and_approvals_are_written_only_by_the_tools(self):
        for command in ("echo '{}' > ~/.claude/review-gate/receipts/test/x/1.json",
                        "python3 -c \"open('runs/t/approvals.json','w').write('{}')\"",
                        "rm ~/.local/state/statem/p/runs/t/no-spec.json", "cp a.json ~/.claude/review-gate/receipts/review/"):
            with self.subTest(command=command):
                self.assertIn("review_evidence.py", self.decide(command)["hookSpecificOutput"]["permissionDecisionReason"])
        for command in ("cat ~/.claude/review-gate/receipts/review/x.json", "jq . runs/t/approvals.json",
                        "python3 ~/.claude/hooks/review_evidence.py status"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))

    def test_the_person_is_asked_in_claude_code_and_codex_is_refused(self):
        for command in ("git reset --hard", "git push --force origin feature", "git stash drop",
                        "gh repo edit o/r --add-topic agent-direct-push"):
            for extra, expected in (({}, "ask"), ({"turn_id": "t1"}, "deny")):
                with self.subTest(command=command, extra=extra):
                    answer = review_gate.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/tmp/repo", **extra},
                                                Branches())["hookSpecificOutput"]
                    self.assertEqual(answer["permissionDecision"], expected)
                    self.assertEqual("Codex" in answer["permissionDecisionReason"], expected == "deny")

    def test_a_question_does_not_let_through_what_the_line_is_refused_for(self):
        for refused in ("git push origin main", "gh pr merge 5", "gh pr create --fill", "gh api -X PUT repos/o/r/contents/f -f content=eA=="):
            for command in (f"git reset --hard; {refused}", f"{refused}; git reset --hard", f"gh repo edit --add-topic x; {refused}"):
                for tool in ("Bash", "PowerShell"):
                    with self.subTest(command=command, tool=tool):
                        self.assertTrue(self.denied(self.decide(command, tool=tool)))

    def test_a_topic_question_covers_nothing_else(self):
        for command in ("gh api graphql -f query='mutation { updateTopics(input: {}) { x } mergePullRequest(input: {}) { x } }'",
                        "gh api graphql -f query='mutation { updateTopics(input: {}) { x } deleteRef(input: {}) { x } }'",
                        "gh api graphql -f query='mutation { updateTopics(input: {}) { x } }' -F query=@more.graphql",
                        "gh api -X PUT repos/o/r/contents/repos/a/b/topics -f message=x -f content=eA==",
                        "gh api -X PATCH repos/o/r/git/refs/heads/repos/a/b/topics -f sha=1", "A=pr; B=merge; gh $A $B 5",
                        "gh repo sync o/r --add-topic x", 'gh repo "$ACTION" o/r', 'gh repo edit o/r --add-topic docs "$MORE"'):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command)))
        self.assertFalse(self.denied(self.decide("gh api graphql -f query='mutation { updateTopics(input: {}) { x } }'")))

    def test_one_question_names_everything_the_yes_allows(self):
        answer = self.decide("git stash drop; gh repo edit --add-topic agent-direct-push")["hookSpecificOutput"]
        self.assertEqual(answer["permissionDecision"], "ask")
        self.assertIn("stash drop", answer["permissionDecisionReason"])
        self.assertIn("agent-direct-push", answer["permissionDecisionReason"])

    def test_an_exempt_repository_lets_no_topic_through_beside_a_write(self):
        command = "gh api graphql -f query='mutation { updateTopics(input: {}) { x } createRef(input: {}) { x } }'"
        self.assertTrue(self.denied(self.decide(command, branches=Branches(exempt={"origin"}))))

    def test_a_forced_push_that_may_reach_main_is_no_question(self):
        for command in ("git push --mirr -f origin", "git push --delete --force origin main", "git push -fd origin main",
                        "git push -f origin {feature,main}", "git push -f origin HEAD:{main,x}", "git push -f {origin,main}",
                        "git push origin {feature,main}", "git -c push.default=upstream push -f origin feature",
                        "git config push.default upstream; git push -f origin feature"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command)))
        elsewhere = Branches()
        elsewhere.sends_elsewhere = lambda *_: True
        self.assertTrue(self.denied(self.decide("git push -f origin feature", branches=elsewhere)))
        self.assertFalse(self.denied(self.decide("git push -f origin feature:feature", branches=elsewhere)))

    def test_history_rewrites_are_left_to_the_person(self):
        for command in ("git commit --amend --no-edit", "git -C sub reset --hard HEAD~1", "git checkout -- a.py",
                        "git push --force origin feature", "git push -f", "git push origin +feature",
                        "git push --force-with-lease", "cd x && git checkout -- .", "git push -fu origin feature",
                        "git push -uf origin feature", "git push origin feature -qf", "git push --force-with-l origin x",
                        "git commit --amen", "git reset --har", "git reset -q --hard"):
            with self.subTest(command=command):
                reason = self.decide(command)["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn("PUB-2", reason)
                self.assertNotIn("a.py", reason, "no command to copy: it would lose -C and the quoting")
        for command in ("git commit -m 'amend the docs'", "git reset HEAD a.py", "git checkout main", "git checkout -b x",
                        "git checkout main -- a.txt",
                        "git push origin feature", "git revert HEAD", "git push -ofoo origin feature", "git push -u origin fix-f",
                        "git push --follow-tags", "git reset --soft HEAD~1", "git commit --all -m x"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))

    def test_dropping_uncommitted_work_is_left_to_the_person(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "a.py").write_text("x")
            for command in ("git checkout HEAD -- a.py", "git checkout @ -- a.py", "git checkout feature -- a.py",
                            "git checkout HEAD a.py", "git checkout .", "git -C sub checkout .", "sh -c 'git checkout .'",
                            f"git -C {shlex.quote(Path(folder).as_posix())} checkout a.py", "git checkout -f main", "git checkout --force",
                            "git switch -f main", "git switch --discard-changes main", "git restore a.py",
                            "git restore --worktree a.py", "git restore --staged --worktree a.py", "git restore -SW a.py",
                            "git restore --source=HEAD~1 a.py", "git clean -fd", "git clean -f", "git clean -xfd",
                            "git stash drop", "git stash drop stash@{1}", "git stash clear", "cd x && git stash clear",
                            # round 1 of the review: bundles, option values, patterns, substitutions, lists from files,
                            # a branch switched earlier in the line, full refs, a directory named like a subcommand
                            "git checkout a.py b.py", "git switch -qf fix", "git checkout -qf fix", "git clean -fd -e.env",
                            "git restore -sSTABLE a.py", 'git checkout "*.py"', 'file=a.py && git checkout "$file"',
                            "git checkout --pathspec-from-file=paths", "git checkout --conflict merge -- a.py",
                            "git switch -c topic && git checkout topic -- a.py", "git checkout fix && git checkout main -- a.txt",
                            "git checkout refs/heads/main -- a.py", "git checkout main~0 -- a.py", "git -C stash stash drop",
                            "git clean -nfd", "git clean -fd --dry-run --no-dry-run", "git restore --staged --work a.py",
                            "git switch --discard fix", "git checkout -- -backup", "git restore --no-staged a.py"):
                with self.subTest(command=command):
                    reason = self.decide(command)["hookSpecificOutput"]["permissionDecisionReason"]
                    self.assertIn("PUB-2", reason)
        for command in ("git restore --staged a.py", "git restore -S a.py", "git restore --staged -- a.py", "git clean -n",
                        "git clean --dry-run -d", "git clean -n -d", "git checkout main", "git checkout -b x",
                        "git checkout -b x main", "git checkout --track origin/x", "git checkout -q fix",
                        "git checkout -B x", "git switch -C y", "git checkout --orphan z", "git checkout --detach",
                        "git checkout --no-track -b w origin/w", "git switch --guess fix", "git switch --no-guess fix",
                        "git restore -q --staged a.py",
                        "git switch -", "git checkout -", "git checkout -q -",
                        "git switch fix", "git switch -c y", "git stash", "git stash pop", "git stash list",
                        "git checkout main -- a.txt", "git checkout fix a.txt", "git checkout v1.2"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))

    def test_the_previous_branch_is_no_way_to_its_files(self):
        self.assertIn("PUB-2", self.decide("git checkout - -- a.py")["hookSpecificOutput"]["permissionDecisionReason"])

    def test_pushes_of_working_branches_views_and_mentions_pass_without_asking_anyone(self):
        def local_only(args, cwd, timeout=300, env=None):
            if args[0] != "git" or args[1:2] not in (["rev-parse"], ["config"]):
                raise AssertionError(f"the gate ran {args}")
            return subprocess.CompletedProcess(args, 1, "", "")

        with mock.patch.object(review_gate, "run", side_effect=local_only):
            for command in ("git push", "git push -u origin feature", "git push --dry-run", "gh pr view", "gh pr list",
                            "gh pr checks 5", "echo 'gh pr ready'", "git commit -m 'never `gh pr create` here'",
                            "git status"):
                with self.subTest(command=command):
                    self.assertIsNone(self.decide(command))
        self.assertIsNone(self.decide("gh pr create", tool="Read"))

    def test_a_crash_lets_the_command_through(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(review_gate, "protected_push", side_effect=ValueError("parser bug")), \
                mock.patch.object(sys, "stdin", io.StringIO('{"tool_name": "Bash", "tool_input": {"command": "ls"}}')), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            review_gate.main()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("parser bug", stderr.getvalue())

    def test_a_push_to_a_protected_branch_is_denied_even_with_evidence(self):
        on_main, unknown = Branches(current="main"), Branches(current=None)
        for command, branches in (("git push", on_main), ("git push origin HEAD", on_main), ("git push origin @", on_main),
                                  ("git push -u origin main", Branches()), ("git push origin heads/main", Branches()),
                                  ("git push origin feature:master", Branches()), ("git push origin HEAD:trunk", Branches(default="trunk")),
                                  ("git push origin :", Branches()), ("git push origin 'refs/heads/*:refs/heads/*'", Branches()),
                                  ("git push origin 'refs/*:refs/*'", Branches()), ("git push origin '+refs/*:refs/*'", Branches()),
                                  ("git push --all", Branches()), ("git commit -m x && git push", on_main),
                                  ("git -C ../other push origin main", Branches()), ("git push --follow-tags", on_main),
                                  ("git checkout main && git merge feature && git push", Branches()),
                                  ("git switch main && git push origin HEAD", Branches()),
                                  ("git branch -M main && git push -u origin HEAD", Branches()),
                                  ('cd "$REPO" && git push', unknown), ("git push origin HEAD", unknown),
                                  ('git push origin "$BRANCH"', Branches()), ("git push -u origin $(git branch --show-current)", Branches()),
                                  ('git checkout "$BRANCH" && git push', Branches()), ("git push --mirror", Branches()),
                                  ("git push origin --branches", Branches()),
                                  ("git checkout README.md && git commit -am x && git push", on_main),
                                  ("git checkout -t origin/main && git push", Branches()), ("git checkout - && git push", Branches()),
                                  ("git switch - && git push", Branches()),
                                  ("git checkout main && git merge feature && cd frontend && git push", Branches()),
                                  ("cd sub && git checkout main && cd .. && git push", Branches()),
                                  ("git push 2>&1 | tail -5", on_main), ("git push origin 2>&1", on_main),
                                  ("git push > /tmp/log", on_main), ("git push &>/dev/null", on_main),
                                  ("git checkout main -- && git merge feature && git push", Branches()),
                                  ("git push \\\n  origin HEAD:main", Branches()),
                                  ('git commit -m "rename a -> b" && git push 2>&1 | grep -v "remote:"', on_main),
                                  ('git commit -m "x\n\nCo-Authored-By: A <a@b.c>" && git push 2>&1', on_main),
                                  ("# sync with the remote \\\ngit push origin main", Branches()),
                                  ('grep -c "\\<TODO\\>" notes.txt; git push origin main; echo "done"', Branches()),
                                  ("echo $'x\\' > \"' ; git push origin main; echo \"y\"", Branches()), ('grep -q x <<< "$(git push origin main 2>&1)"', Branches()),
                                  # The push inside "$(...)" keeps its own quotes, and runs before the command it is in.
                                  ('out="$(git commit -m "a -> b" && git push origin main)"', Branches()),
                                  ('x="$(git push origin HEAD)" && git switch -c fix', on_main),
                                  ("git switch --force-create main && git push origin HEAD", Branches()),
                                  ("git -c push.default=upstream push", Branches()), ("git --config-env=push.default=MODE push", Branches()),
                                  ("git -c remote.pushDefault=up push", Branches()), ("git -c branch.feature.remote=up push", Branches()),
                                  ("git -c remote.origin.mirror=true push", Branches()),
                                  ('out="$(printf ")"; git push origin main)"', Branches()),
                                  ("git push origin 'refs/heads/*' '^main' '^master'", on_main),
                                  ("git -c remote.pushDefault=up push", Branches(exempt={"origin"})),
                                  ("git -c remote.pushDefault=up push --all", Branches(exempt={"origin"})),
                                  ("eval git push origin $(echo main)", Branches()), ("sh -c \"git push origin $(echo main)\"", Branches()),
                                  ('echo $(echo "$(git push origin main)")', Branches())):
            with self.subTest(command=command):
                answer = self.decide(command, self.present, branches=branches)
                self.assertTrue(self.denied(answer))
                self.assertIn("только через PR", answer["hookSpecificOutput"]["permissionDecisionReason"])

    def test_creating_a_branch_that_exists_leaves_the_old_one_checked_out(self):
        for create in ("git switch -c fix", "git switch --create fix", "git switch --create=fix", "git checkout -b fix",
                       "git checkout -bfix", "git checkout --orphan fix"):
            command = f"{create}; git push origin HEAD"
            with self.subTest(command=command):
                answer = self.decide(command, self.present, branches=Branches(current="main"))
                self.assertTrue(self.denied(answer), "the create fails and HEAD is still main")
                self.assertIn("Назови ветку явно", answer["hookSpecificOutput"]["permissionDecisionReason"])
                self.assertIsNone(self.decide(command, self.present, branches=Branches(current="main", local=("main",))))
                self.assertIsNone(self.decide(command, self.present, branches=Branches(current="fix")), "on it already")
                self.assertIsNone(self.decide(f"{create}; git push origin fix", self.present, branches=Branches(current="main")))
        for reset in ("git switch -C fix", "git switch --force-create=fix", "git checkout -B fix"):
            with self.subTest(command=reset):
                self.assertIsNone(self.decide(f"{reset}; git push origin HEAD", self.present, branches=Branches(current="main")))

    def test_a_branch_only_the_remote_has_can_be_created(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            identity = ["-c", "user.name=T", "-c", "user.email=t@example.org"]
            for argv in (["init", "-q", "-b", "main"], [*identity, "commit", "-q", "--allow-empty", "-m", "x"],
                         ["update-ref", "refs/remotes/origin/topic", "HEAD"], ["branch", "old"]):
                subprocess.run(["git", *argv], cwd=repo, check=True, timeout=30)
            state = review_gate.LineState(review_gate.ProtectedBranches())
            self.assertEqual(state._switched_to("switch", ["-c", "topic"], repo), "topic")
            self.assertEqual(state._switched_to("switch", ["-c", "old"], repo), review_gate.UNKNOWN)

    def test_a_check_that_hangs_refuses_the_command(self):
        stdout, released = io.StringIO(), threading.Event()
        self.addCleanup(released.set)
        with mock.patch.object(review_gate, "decide", side_effect=lambda payload: released.wait(30)), \
                mock.patch.object(review_gate.decide_in_time, "__defaults__", (0.1, None)), \
                mock.patch.object(sys, "stdin", io.StringIO('{"tool_name": "Bash", "tool_input": {"command": "git push"}}')), \
                contextlib.redirect_stdout(stdout):
            review_gate.main()
        self.assertTrue(self.denied(json.loads(stdout.getvalue())))

    def test_pushes_that_do_not_send_code_to_a_protected_branch_pass(self):
        on_main = Branches(current="main", local=("main", "feature"))
        for command, branches in (("git push -u origin feature", on_main), ("git push", Branches()), ("git push --tags", on_main),
                                  ("git push origin v1.2", Branches()), ("git push --dry-run", on_main), ("git push --all -n", on_main),
                                  ("git push origin --delete old", on_main), ("git push -u origin main", Branches(remote_empty=True)),
                                  ("git push origin feature", Branches(current=None)), ("git push origin 'refs/heads/feat-*'", on_main),
                                  ("git checkout -b fix && git commit -am x && git push -u origin HEAD", on_main),
                                  ("git switch -c fix main && git push -u origin fix", on_main),
                                  ("git checkout main -- a.txt && git push", Branches()),
                                  ("git checkout main package-lock.json && git commit -qam x && git push", Branches()),
                                  ("git push origin main", Branches(exempt={"origin"})), ("git push", Branches(current="main", exempt={"origin"})),
                                  ("git commit -m 'git push origin main'", on_main),
                                  ("git switch --create hotfix && git push -u origin HEAD", on_main),
                                  ("git switch --create=hotfix && git push origin HEAD", on_main),
                                  ("git checkout -bhotfix && git push origin HEAD", on_main),
                                  ('git switch -c fix && out="$(git push -u origin HEAD)" && git switch main', on_main),
                                  ("git status  # don't forget\ngit push origin feature  # not main", on_main),
                                  ("git -c user.name=x push origin feature", on_main),
                                  ("git push origin '<configured>'", on_main),
                                  ("git push origin 'refs/heads/*' '^refs/heads/main' '^refs/heads/master'", on_main)):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present, branches=branches))

    def test_a_remote_added_in_the_same_line_is_checked_by_its_url(self):
        self.assertIsNone(self.decide("git remote add origin git@github.com:o/new.git && git push -u origin main", self.present,
                                      branches=Branches(remote_empty=True)))
        self.assertTrue(self.denied(self.decide("git remote add up git@github.com:o/r.git && git push up main", self.present)))
        self.assertIsNone(self.decide("git remote add up git@github.com:o/r.git && git push up main", self.present,
                                      branches=Branches(exempt={"git@github.com:o/r.git"})))

    def test_only_a_person_adds_the_direct_push_topic(self):
        for command in ("gh repo edit o/r --add-topic agent-direct-push", "gh repo edit --add-topic=docs,agent-direct-push",
                        "gh repo edit o/r --add-topic Agent-Direct-Push", 'gh repo edit o/r --add-topic "$T"',
                        "gh repo edit o/r --add-topic $(cat topic.txt)", "gh repo edit o/r --add-topic {agent-direct-push,docs}",
                        "gh repo edit o/r --add-topic agent-direct-*", "gh repo edit o/r --add-topic '\"agent-direct-push\"'",
                        "echo agent-direct-push | xargs gh repo edit o/r --add-topic", "gh repo edit o/r --add-topic docs",
                        "gh api -X PUT repos/o/r/topics -f 'names[]=agent-direct-push'", 'gh api -X PUT repos/o/r/topics -f "names[]=$T"',
                        "gh api -X PUT repos/o/r/topics --input topics.json",
                        "gh api -X PUT repos/o/r/topics --input - <<'EOF'\n{\"names\": [\"agent-direct-push\"]}\nEOF",
                        "echo '{\"names\": []}' | gh api --method PUT repos/o/r/topics --input -",
                        "gh api graphql -f query='mutation { updateTopics(input: {repositoryId: \"x\", topicNames: [\"a\"]}) { clientMutationId } }'",
                        "gh repo --add-topic agent-direct-push edit", "gh repo edit o/r $OPT agent-direct-push",
                        'gh repo edit o/r "--add-$T" agent-direct-push', "gh repo $(echo edit) o/r --add-topic x",
                        'gh repo --description demo edit o/r "--add-$T" agent-direct-push',
                        'gh repo --description demo "$SUB" o/r "--add-$T" agent-direct-push',
                        "gh api -X PUT repositories/123/topics -f 'names[]=agent-direct-push'",
                        "gh api --method PUT /repositories/123/topics --input topics.json"):
            with self.subTest(command=command):
                answer = self.decide(command, self.present, branches=Branches(exempt={"o/r", "origin"}))
                self.assertIn(answer["hookSpecificOutput"]["permissionDecision"], ("ask", "deny"))
                self.assertIn("agent-direct-push", answer["hookSpecificOutput"]["permissionDecisionReason"])
        for command in ('gh api graphql -f query="mutation { $M(input: {}) { id } } # mutation ($M: ID) is not one"',
                        'gh api graphql -f query="mutation { $(echo updateTopics)(input: {}) { clientMutationId } }"',
                        'gh api graphql -f query="mutation { $M(input: {}) { clientMutationId } }"',
                        'gh api graphql -f query="mutation { ${M}(input: {}) { clientMutationId } }"'):
            with self.subTest(command=command):
                self.assertTrue(self.stopped(self.decide(command, self.present)))
        for command in ("gh repo edit o/r --remove-topic agent-direct-push", "gh repo edit o/r --description x",
                        'gh repo view edit --jq "$FILTER"',
                        "gh api graphql -f query='query($o: String!) { repository(owner: $o, name: \"r\") { id } }' -f o=x",
                        "gh api repos/o/r/topics", "gh search repos topic:agent-direct-push",
                        "gh api graphql -f query='query { search(query: \"topic:agent-direct-push\", type: REPOSITORY, first: 5) { repositoryCount } }'"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present))
        exempt = Branches(exempt={"o/topics-site", "o/r"})
        for command in ("gh api -X PUT repos/o/topics-site/contents/a.txt -f message=x", "gh api -X PUT repos/o/r/contents/topics/a.md -f message=x"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present, branches=exempt))

    def test_code_and_ref_writes_through_gh_api_are_denied(self):
        for command in ("gh api repos/o/r/merges -f base=main -f head=feature", "gh api -X PATCH repos/o/r/git/refs/heads/main -f sha=x",
                        "gh api -X PUT repos/o/r/contents/a.txt -f message=x -f content=eA==", "gh api --method DELETE repos/o/r/contents/a.txt",
                        "gh api graphql -f query='mutation { createCommitOnBranch(input: {}) { commit { oid } } }'",
                        "gh api graphql -f query='mutation { mergeBranch(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { createRef(input: {}) { clientMutationId } }'",
                        "gh api graphql -f query='mutation { updateRefs(input: {}) { clientMutationId } }'",
                        "gh api repos/o/r/merges --field=base=main --field=head=feature", "gh api -fbase=main -fhead=x repos/o/r/merges",
                        "gh api -X=PUT repos/o/r/contents/a.txt", "gh api graphql -F query=@merge.graphql",
                        "gh api graphql --input body.json", 'gh api graphql -f query="$QUERY"', 'gh api graphql -f query="$(cat q.graphql)"',
                        "gh api https://api.github.com/graphql -f query='mutation { createCommitOnBranch(input: {}) { commit { oid } } }'",
                        "gh api -iXPUT repos/o/r/contents/a.txt -f message=x", 'gh api -X PUT "$URL"',
                        'gh api -X PUT "$(gh pr view 3 --json url -q .url)/merge"'):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, self.present)))
        for command in ("gh api repos/o/r/contents/a.txt", "gh api repos/o/r/git/refs/heads/main", "gh api -X POST repos/o/r/issues -f title=x",
                        "gh api graphql -f query='query { viewer { login } }'", "gh api -H 'X-Mode: merges' repos/o/r/pulls",
                        "gh api graphql -f query='query($owner: String!) { repositoryOwner(login: $owner) { id } }' -f owner=o",
                        "gh api graphql --paginate -f query='query($endCursor: String) { viewer { repositories(after: $endCursor) { nodes { name } } } }'",
                        "gh api -i repos/o/r/pulls", 'gh api "$URL"',
                        "gh api graphql -f query='mutation($b: String!) { addComment(input: {subjectId: \"x\", body: $b}) { clientMutationId } }' -F b=@body.md"):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, self.present))
        self.assertIsNone(self.decide("gh api -X PUT repos/o/r/contents/a.txt -f message=x", self.present, branches=Branches(exempt={"o/r"})))
        self.assertIsNone(self.decide("gh api -X PUT repos/{owner}/{repo}/contents/a.txt -f message=x", self.present,
                                      branches=Branches(exempt={"origin"})))
        self.assertTrue(self.denied(self.decide("gh api -X PUT repos/{owner}/{repo}/contents/a.txt -f message=x", self.present)))

    def test_a_fork_synchronized_on_github_is_a_write_there(self):
        for command in ("gh repo sync o/r -b main", "gh repo sync --source up/r o/r", "gh api -X POST repos/o/r/merge-upstream -f branch=main",
                        "gh api graphql -f query='mutation { deleteRef(input: {}) { clientMutationId } }'"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.decide(command, self.present)))
        self.assertIsNone(self.decide("gh repo sync -b main --source up/r", self.present), "the local branch")
        self.assertIsNone(self.decide("gh repo sync o/r", self.present, branches=Branches(exempt={"o/r"})))
        self.assertTrue(self.denied(self.decide("gh repo sync them/r", self.present, branches=Branches(exempt={"origin", "o/r"}))))

    @staticmethod
    def denied(answer: dict | None) -> bool:
        return bool(answer) and answer["hookSpecificOutput"]["permissionDecision"] == "deny"

    @staticmethod
    def stopped(answer: dict | None) -> bool:
        """Refused or asked of the person: the agent alone cannot run it."""
        return bool(answer) and answer["hookSpecificOutput"]["permissionDecision"] in ("deny", "ask")

    def setUp(self):
        self.missing = mock.Mock(**{"verdict.return_value": mock.Mock(passed=False, problems=["нет ревью"], warnings=[])})
        self.present = mock.Mock(**{"verdict.return_value": mock.Mock(passed=True, problems=[], warnings=[])})

class RepositoryTopicsTest(HermeticTest):
    """Topics come from GitHub at most once an hour; without an answer, an old answer or none."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 10_000.0
        self.topics = review_gate.RepositoryTopics(Path(self.temp.name) / "topics.json", clock=lambda: self.now)

    def answer(self, stdout="", returncode=0, error=None):
        if error:
            return mock.patch.object(review_gate, "run", side_effect=error)
        return mock.patch.object(review_gate, "run", return_value=mock.Mock(returncode=returncode, stdout=stdout))

    def test_an_answer_without_the_mark_is_reused_for_an_hour_and_the_mark_is_asked_every_time(self):
        with self.answer("dataset\n") as run:
            self.assertEqual(self.topics.of("O/R"), {"dataset"})
            self.assertEqual(self.topics.of("o/r"), {"dataset"})
        self.assertEqual(run.call_count, 1)
        self.now += review_gate.RepositoryTopics.TTL_SECONDS + 1
        with self.answer("agent-direct-push\n") as run:
            self.assertEqual(self.topics.of("o/r"), {"agent-direct-push"})
            self.assertEqual(self.topics.of("o/r"), {"agent-direct-push"})
        self.assertEqual(run.call_count, 2)

    def test_without_github_no_topics_and_a_failure_is_cached_briefly(self):
        with self.answer("agent-direct-push\n"):
            self.topics.of("o/r")
        for failure in (self.answer(returncode=1), self.answer(error=OSError("no gh")),
                        self.answer(error=subprocess.TimeoutExpired(["gh"], 10))):
            with self.subTest(failure=failure), failure as run:
                self.now += review_gate.RepositoryTopics.FAILURE_TTL_SECONDS + 1
                self.assertEqual(self.topics.of("o/r"), set())  # an earlier mark does not stand in for GitHub
                self.assertEqual(self.topics.of("o/r"), set())
                self.assertEqual(run.call_count, 1)

    def test_topics_are_asked_from_github_com_and_answers_of_other_hooks_are_kept(self):
        with self.answer("dataset\n") as run, mock.patch.dict(os.environ, {"GH_HOST": "ghe.example"}):
            self.topics.of("o/a")
        self.assertEqual(run.call_args.args[0][:4], ["gh", "api", "--hostname", "github.com"])
        other = review_gate.RepositoryTopics(self.topics.cache, clock=lambda: self.now)

        def meanwhile(slug):
            with self.answer("docs\n"):
                other.of("o/b")  # another hook saves its answer while this one waits for GitHub
            return None

        with mock.patch.object(self.topics, "_fetch", side_effect=meanwhile):
            self.topics.of("o/c")
        self.assertEqual(sorted(self.topics._load()), ["o/a", "o/b", "o/c"])

    def test_a_cache_entry_that_cannot_answer_is_asked_again(self):
        for entry in ([], "agent-direct-push", {"topics": "dataset", "at": self.now}, {"topics": [1], "at": self.now},
                      {"topics": [], "at": "now"}, {"topics": [], "at": True}, {"topics": []},
                      {"topics": [], "at": self.now + 60}, {"topics": [], "at": 10 ** 400},
                      {"topics": [], "at": self.now - 500, "failed": "true"},
                      {"topics": ["agent-direct-push"], "at": self.now}):
            with self.subTest(entry=entry):
                self.topics.cache.write_text(json.dumps({"o/r": entry}), encoding="utf-8")
                with self.answer("dataset\n") as run:
                    self.assertEqual(self.topics.of("o/r"), {"dataset"})
                self.assertEqual(run.call_count, 1)
        self.topics.cache.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
        with self.answer("dataset\n"):
            self.assertEqual(self.topics.of("o/r"), {"dataset"})


class ProtectedBranchesTest(HermeticTest):
    """The real git queries behind the gate, on throwaway repositories."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.git("init", "-q", "--bare", "-b", "trunk", str(self.root / "remote.git"))
        self.git("init", "-q", "--bare", "-b", "trunk", str(self.root / "empty.git"))
        self.work = self.root / "work"
        self.git("init", "-q", "-b", "trunk", str(self.work))
        self.git("-C", str(self.work), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        self.git("-C", str(self.work), "remote", "add", "origin", str(self.root / "remote.git"))
        self.git("-C", str(self.work), "remote", "add", "fresh", str(self.root / "empty.git"))
        self.git("-C", str(self.work), "push", "-q", "origin", "trunk")
        self.git("-C", str(self.work), "remote", "set-head", "origin", "trunk")

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def git(*arguments):
        subprocess.run(["git", *arguments], check=True, capture_output=True)

    def test_names_current_branch_and_remote_state_come_from_git(self):
        branches = review_gate.ProtectedBranches()
        self.assertEqual(branches.names(self.work, "origin"), {"main", "master", "trunk"})
        self.assertEqual(branches.names(self.work, "fresh"), {"main", "master"})
        self.assertEqual(branches.current(self.work), "trunk")
        self.assertIsNone(branches.current(self.root / "missing"))
        self.assertTrue(branches.remote_has_branches(self.work, "origin"))
        self.assertFalse(branches.remote_has_branches(self.work, "fresh"))
        self.assertTrue(branches.remote_has_branches(self.work, "unknown"))

    def test_a_url_remote_is_never_contacted(self):
        marker = self.root / "ran"
        remote = f"ext::sh -c touch% {marker}"
        allow_ext = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
        with mock.patch.dict(os.environ, allow_ext):
            self.assertTrue(review_gate.ProtectedBranches().remote_has_branches(self.work, remote))
        self.assertFalse(marker.exists())

    def test_a_configured_remote_with_an_ext_url_is_never_contacted(self):
        marker = self.root / "ran"
        self.git("-C", str(self.work), "remote", "add", "x", f"ext::sh -c touch% {marker}")
        self.git("-C", str(self.work), "config", f"url.ext::sh -c touch% {marker}.insteadOf", "evil:")
        self.git("-C", str(self.work), "remote", "add", "y", "evil:repo")
        allow_ext = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
        with mock.patch.dict(os.environ, allow_ext):
            for remote in ("x", "y"):
                with self.subTest(remote=remote):
                    self.assertTrue(review_gate.ProtectedBranches().remote_has_branches(self.work, remote))
                    self.assertEqual(self.decide(f"git push {remote} main")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse(marker.exists())

    def test_a_push_without_a_refspec_goes_where_git_settings_send_it(self):
        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        self.git("-C", str(self.work), "config", "branch.feature.remote", "origin")
        self.git("-C", str(self.work), "config", "branch.feature.merge", "refs/heads/trunk")
        self.assertIsNone(self.decide("git push"))  # push.default=simple: the same name, or git refuses the mismatch
        for key, value in (("push.default", "upstream"), ("push.default", "tracking"), ("push.default", "matching"),
                           ("remote.origin.push", "HEAD:refs/heads/trunk")):
            with self.subTest(key=key, value=value):
                self.git("-C", str(self.work), "config", key, value)
                for command in ("git push", "git push origin"):
                    self.assertEqual(self.decide(command)["hookSpecificOutput"]["permissionDecision"], "deny", command)
                self.git("-C", str(self.work), "config", "--unset", key)
        self.git("-C", str(self.work), "config", "remote.origin.push", "refs/heads/feature:refs/heads/feature")
        self.assertIsNone(self.decide("git push"))
        self.git("-C", str(self.work), "config", "--unset", "remote.origin.push")
        self.git("-C", str(self.work), "config", "--unset", "branch.feature.merge")
        self.git("-C", str(self.work), "config", "push.default", "upstream")
        # No upstream: git refuses the push itself; the gate cannot name its destination either.
        self.assertEqual(self.decide("git push")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_settings_that_send_a_push_elsewhere_are_followed(self):
        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        self.git("-C", str(self.work), "config", "remote.origin.mirror", "true")
        self.assertEqual(self.decide("git push")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.git("-C", str(self.work), "config", "--unset", "remote.origin.mirror")
        # Negative refspecs keep the default branch out of a pattern.
        self.git("-C", str(self.work), "config", "remote.origin.push", "refs/heads/*:refs/heads/*")
        self.git("-C", str(self.work), "config", "--add", "remote.origin.push", "^refs/heads/trunk")
        # A pattern may reach any protected name, so each one is kept out here.
        self.assertEqual(self.decide("git push")["hookSpecificOutput"]["permissionDecision"], "deny")
        for name in ("main", "master"):
            self.git("-C", str(self.work), "config", "--add", "remote.origin.push", f"^refs/heads/{name}")
        self.assertIsNone(self.decide("git push"))
        self.git("-C", str(self.work), "config", "--unset-all", "remote.origin.push")

    def test_the_only_remote_takes_a_push_without_one(self):
        single = self.root / "single"
        self.git("init", "-q", "-b", "trunk", str(single))
        self.git("-C", str(single), "remote", "add", "backup", str(self.root / "remote.git"))
        self.git("-C", str(single), "fetch", "-q", "backup")
        self.git("-C", str(single), "remote", "set-head", "backup", "trunk")
        self.git("-C", str(single), "switch", "-q", "-c", "feature")
        self.git("-C", str(single), "config", "remote.backup.push", "HEAD:refs/heads/trunk")
        self.assertEqual(review_gate.ProtectedBranches().push_remote(single, "feature"), "backup")
        payload = {"tool_name": "Bash", "cwd": str(single), "tool_input": {"command": "git push"}}
        answer = review_gate.decide(payload, review_gate.ProtectedBranches(review_gate.HookConfig({}), Topics()))
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_setting_git_does_not_answer_about_is_not_taken_as_missing(self):
        branches = review_gate.ProtectedBranches()
        with mock.patch.object(review_gate, "run", side_effect=subprocess.TimeoutExpired(["git"], 20)):
            self.assertEqual(branches.configured_targets(self.work, "origin", "feature"), [review_gate.UNKNOWN])
        self.assertEqual(branches.configured_targets(self.work, "origin", "feature"), [None])

    def test_a_remote_list_git_does_not_give_leaves_the_push_unresolved(self):
        class Silent(review_gate.ProtectedBranches):
            def _git(self, directory, arguments):
                return None if arguments == ["remote"] else super()._git(directory, arguments)

        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        self.assertIsNone(Silent().push_remote(self.work, "feature"))
        payload = {"tool_name": "Bash", "cwd": str(self.work), "tool_input": {"command": "git push"}}
        answer = review_gate.decide(payload, Silent(review_gate.HookConfig({}), Topics()))
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_stricter_protocol_policy_of_the_caller_is_kept(self):
        branches = review_gate.ProtectedBranches()
        self.assertEqual(branches.allowed_protocols(), "file:git:ssh:http:https")
        for caller, allowed in (("https", "https"), ("ext:https:ssh", "ssh:https"), ("ext", "")):
            with self.subTest(caller=caller), mock.patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": caller}):
                self.assertEqual(branches.allowed_protocols(), allowed)
        with mock.patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "https"}):
            # A local remote is out of reach for git itself, so it is not read as empty either.
            self.assertTrue(branches.remote_has_branches(self.work, "fresh"))

    def test_ls_remote_never_runs_a_program_whatever_the_url_became(self):
        marker = self.root / "ran"
        self.git("-C", str(self.work), "remote", "add", "x", f"ext::sh -c touch% {marker}")
        allow_ext = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
        with mock.patch.dict(os.environ, allow_ext):
            self.assertTrue(review_gate.ProtectedBranches().url_has_branches(self.work, "x"))
        self.assertFalse(marker.exists())

    def decide(self, command, config=None, topics=None):
        payload = {"tool_name": "Bash", "cwd": str(self.work), "tool_input": {"command": command}}
        return review_gate.decide(payload, review_gate.ProtectedBranches(review_gate.HookConfig(config or {}), topics or Topics()))

    def test_a_refusal_speaks_the_language_the_setup_was_installed_in(self):
        directory = hook_config.config_dir()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "hooks.json").write_text('{"language": "en"}', encoding="utf-8")
        reason = self.decide("git push origin trunk")["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("code reaches the main branch only through a PR", reason)

    def test_the_gate_refuses_a_push_of_the_default_branch_and_allows_a_first_push(self):
        for command in ("git push origin trunk", "git push origin HEAD:main", "git switch -q trunk && git push origin HEAD"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(self.decide("git push fresh HEAD:main"))
        self.assertIsNone(self.decide(f"git remote add new {(self.root / 'empty.git').as_posix()} && git push -u new main"))

    def test_set_url_keeps_the_default_branch_and_an_unreadable_url_is_not_empty(self):
        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        remote = self.root / "remote.git"
        self.assertEqual(self.decide(f"git remote set-url origin {remote.as_posix()} && git push origin trunk")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.decide('git remote set-url origin "$URL" && git push origin main')["hookSpecificOutput"]["permissionDecision"], "deny")
        with mock.patch.object(review_gate, "run", side_effect=subprocess.TimeoutExpired(["git"], 20)):
            self.assertTrue(review_gate.ProtectedBranches().url_has_branches(self.work, str(remote), missing_is_empty=True))

    # Paths go into these command lines in POSIX spelling: an unquoted Windows path loses its backslashes in a shell.
    def test_a_first_push_to_a_remote_created_in_the_same_line_passes(self):
        missing = self.root / "not-yet.git"
        self.assertIsNone(self.decide(f"git remote add new {missing.as_posix()} && git push -u new main"))
        self.assertIsNone(self.decide(f"mkdir p && cd p && git init -q && git remote add origin {missing.as_posix()} && git push -u origin main"))
        self.assertEqual(self.decide(f"git remote add up {(self.root / 'remote.git').as_posix()} && git push up main")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_repository_gh_creates_in_the_line_takes_the_first_push(self):
        fresh = self.root / "fresh-repo"
        self.git("init", "-q", "-b", "main", str(fresh))
        payload = {"tool_name": "Bash", "cwd": str(fresh)}
        class Unreadable(review_gate.ProtectedBranches):
            def url_has_branches(self, *args, **kwargs):
                return True  # no remote answers: only knowing that gh just made the repository lets the push through

        for command in ("gh repo create demo --private --source=. --remote=origin && git push -u origin main",
                        "gh repo create o/demo --private -s . && git push -u origin main"):
            with self.subTest(command=command):
                self.assertIsNone(review_gate.decide({**payload, "tool_input": {"command": command}},
                                                     Unreadable(review_gate.HookConfig({}), Topics())))
        refused = review_gate.decide({**payload, "tool_input": {"command": "gh repo create demo --private && git push -u origin main"}},
                                     review_gate.ProtectedBranches(review_gate.HookConfig({}), Topics()))
        self.assertEqual(refused["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_remote_added_in_the_line_with_an_ext_url_is_refused_without_running_it(self):
        marker = self.root / "ran"
        allow_ext = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
        with mock.patch.dict(os.environ, allow_ext):
            answer = self.decide(f"git remote add x 'ext::sh -c touch% {marker}' && git push x main")
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse(marker.exists())

    def test_a_push_without_a_remote_goes_where_git_config_sends_it(self):
        self.git("-C", str(self.work), "remote", "add", "up", str(self.root / "remote.git"))
        self.git("-C", str(self.work), "fetch", "-q", "up")
        self.git("-C", str(self.work), "remote", "set-head", "up", "trunk")
        self.git("-C", str(self.work), "remote", "set-head", "origin", "-d")
        self.git("-C", str(self.work), "config", "branch.trunk.pushRemote", "up")
        self.assertEqual(self.decide("git push")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_checkout_of_a_file_keeps_the_branch_and_a_new_local_branch_is_followed(self):
        self.git("-C", str(self.work), "switch", "-q", "-c", "feature")
        (self.work / "a.txt").write_text("x")
        (self.work / "sub").mkdir()
        self.assertIsNone(self.decide("git checkout trunk -- a.txt && git push origin HEAD"))
        self.assertIn("PUB-2", self.decide("git checkout a.txt")["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(self.decide("git checkout trunk && git push origin HEAD")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.decide("git checkout trunk && cd sub && git push origin HEAD")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_repository_with_the_direct_push_topic_is_exempt(self):
        self.git("-C", str(self.work), "remote", "add", "legacy", "git@github-legacy:Acme/Legacy.git")
        hosts = mock.patch.object(review_gate.ProtectedBranches, "ssh_hostname",
                                  side_effect=lambda alias, port=None: {"github-legacy": "github.com"}.get(alias.split("@")[-1], alias))
        self.enterContext(hosts)
        topics = Topics({"acme/legacy": {"agent-direct-push", "dataset"}})
        self.assertIsNone(self.decide("git push legacy main", topics=topics))
        self.assertIn("Acme/Legacy", topics.asked)
        refused = self.decide("git push origin trunk", topics=Topics({"acme/legacy": {"agent-direct-push"}}))
        self.assertEqual(refused["hookSpecificOutput"]["permissionDecision"], "deny")
        listed = Topics()
        self.assertIsNone(self.decide("git push legacy main", {"direct_push_repos": ["acme/legacy"]}, listed))
        self.assertEqual(listed.asked, [])  # the local list answers without asking GitHub

    def test_every_push_url_must_be_exempt_and_ssh_urls_resolve_their_alias(self):
        self.enterContext(mock.patch.object(review_gate.ProtectedBranches, "ssh_hostname",
                                            side_effect=lambda alias, port=None: {"github-work": "github.com"}.get(alias.split("@")[-1], alias)))
        topics = Topics({"o/r": {"agent-direct-push"}})
        self.git("-C", str(self.work), "remote", "add", "mirror", "https://github.com/o/r.git")
        self.git("-C", str(self.work), "remote", "set-url", "--push", "mirror", "git@gitlab.example:o/r.git")
        self.assertEqual(self.decide("git push mirror main", topics=topics)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.git("-C", str(self.work), "remote", "add", "work", "ssh://git@github-work/o/r.git")
        self.assertIsNone(self.decide("git push work main", topics=topics))

    def test_gh_api_writes_to_another_host_get_no_topic_exemption(self):
        topics = Topics({"o/r": {"agent-direct-push"}})
        for command, environment in (("gh api --hostname ghe.example -X PUT repos/o/r/contents/a -f message=x", {}),
                                     ("gh api -X PUT repos/o/r/contents/a -f message=x", {"GH_HOST": "ghe.example"})):
            with self.subTest(command=command), mock.patch.dict(os.environ, environment):
                self.assertEqual(self.decide(command, topics=topics)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(topics.asked, [])
        self.assertIsNone(self.decide("gh api -X PUT repos/o/r/contents/a -f message=x", topics=topics))

    def test_gh_api_writes_elsewhere_get_no_exemption_through_origin(self):
        self.git("-C", str(self.work), "remote", "set-url", "origin", "https://github.com/o/r.git")
        topics = Topics({"o/r": {"agent-direct-push"}})
        for command in ("gh api --hostname ghe.example -X PUT 'repos/{owner}/{repo}/contents/a' -f message=x",
                        "GH_HOST=ghe.example gh api -X PUT repos/o/r/contents/a -f message=x",
                        "export GH_HOST=ghe.example; gh api -X PUT repos/o/r/contents/a -f message=x"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command, topics=topics)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(self.decide("gh api -X PUT 'repos/{owner}/{repo}/contents/a' -f message=x", topics=topics))

    def test_github_is_asked_only_for_a_push_to_a_protected_branch_of_a_repository_on_it(self):
        self.enterContext(mock.patch.object(review_gate.ProtectedBranches, "ssh_hostname",
                                            side_effect=lambda alias, port=None: {"github-work": "github.com"}.get(alias.split("@")[-1], alias)))
        for name, url in (("lab", "git@gitlab.example:o/r.git"), ("web", "https://gitlab.com/o/r.git"),
                          ("local", (self.root / "remote.git").as_posix()), ("work", "git@github-work:o/r.git")):
            self.git("-C", str(self.work), "remote", "add", name, url)
        for name, url in (("port", "ssh://git@ssh.github.com:443/o/r.git"), ("like", "git@ssh.github.com.example:o/r.git"),
                          ("query", "https://gitlab.example?@github.com/o/r.git"), ("mark", "https://gitlab.example#@github.com/o/r.git"),
                          ("slash", "https://github.com:p\\w@gitlab.example/o/r.git"), ("back", "https://gitlab.example\\@github.com/o/r.git"),
                          ("two", "https://github.com:p@w@gitlab.example/o/r.git")):
            self.git("-C", str(self.work), "remote", "add", name, url)
        topics = Topics({"o/r": {"agent-direct-push"}})
        for remote in ("lab", "web", "local", "like", "query", "mark", "slash", "back", "two"):
            with self.subTest(remote=remote):
                self.assertEqual(self.decide(f"git push {remote} main", topics=topics)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(self.decide("git push work feature", topics=topics))
        self.assertEqual(topics.asked, [])
        self.assertIsNone(self.decide("git push work main", topics=topics))
        self.assertEqual(topics.asked, ["o/r"])
        self.assertIsNone(self.decide("git push port main", topics=topics), "GitHub over the HTTPS port")
        # The local list answers for any host.
        self.assertIsNone(self.decide("git push lab main", {"direct_push_repos": ["o/r"]}, topics))

    def test_a_forced_push_the_settings_send_to_main_is_refused(self):
        self.git("-C", str(self.work), "remote", "add", "hub", "https://github.com/o/r.git")
        def answer(command: str) -> str:
            return self.decide(command)["hookSpecificOutput"]["permissionDecision"]
        self.assertEqual(answer("git push -f hub feature"), "ask")
        for key, value in (("push.default", "upstream"), ("remote.hub.push", "+refs/heads/feature:refs/heads/main")):
            with self.subTest(key=key):
                self.git("-C", str(self.work), "config", key, value)
                self.assertEqual(answer("git push -f hub feature"), "deny")
                self.assertEqual(answer("git push -f hub feature:feature"), "ask")
                self.git("-C", str(self.work), "config", "--unset", key)

    def test_a_failure_to_tell_an_exemption_is_no_exemption(self):
        class Broken(Topics):
            def of(self, slug):
                raise TypeError("broken")

        self.git("-C", str(self.work), "remote", "add", "hub", "https://github.com/o/r.git")
        self.assertEqual(self.decide("git push hub main", topics=Broken())["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_an_exempt_repository_is_recognized_by_its_remote_url(self):
        self.git("-C", str(self.work), "remote", "add", "legacy", "git@github-legacy:Acme/Legacy.git")
        self.assertIsNone(self.decide("git push legacy main", {"direct_push_repos": ["acme/legacy"]}))
        self.assertEqual(self.decide("git push origin trunk", {"direct_push_repos": ["acme/legacy"]})["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(review_gate.repository_slug("https://github.com/o/r.git"), "o/r")
        self.assertEqual(review_gate.repository_slug("github-x:dsfox-idea/xray-gate-client.git"), "dsfox-idea/xray-gate-client")


    def test_a_command_is_read_to_its_end(self):
        command = "git push origin main # " + "x" * 1_100_000
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Bash", "cwd": str(Path.cwd()), "tool_input": {"command": command}}))), \
                contextlib.redirect_stdout(out):
            review_gate.main()
        self.assertIn('"deny"', out.getvalue())


class LostWorkTest(HermeticTest):
    """Commands that lose uncommitted changes or the only copy of commits (#402), each tried on a real repository: what
    the gate refuses really loses the work, and what it lets through keeps it."""

    real_programs = ("git",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.repo = self.make("repo")

    def git(self, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        identity = ("-c", "user.name=T", "-c", "user.email=t@example.org", "-c", "protocol.file.allow=always")
        return subprocess.run(["git", *identity, *arguments], cwd=cwd or self.repo, capture_output=True, text=True, timeout=30)

    def make(self, name: str) -> Path:
        repo = self.root / name
        self.git("init", "-q", "-b", "main", str(repo), cwd=self.root)
        for file in ("a", "b"):
            (repo / file).write_text("base\n")
        self.git("add", ".", cwd=repo)
        self.git("commit", "-qm", "1", cwd=repo)
        return repo

    def refused(self, command: str, tool: str = "Bash") -> str:
        payload = {"tool_name": tool, "cwd": str(self.repo), "tool_input": {"command": command}}
        answer = review_gate.decide(payload, review_gate.ProtectedBranches(review_gate.HookConfig({}), Topics()))
        return answer["hookSpecificOutput"]["permissionDecisionReason"] if answer else ""

    def commit(self, branch: str, text: str) -> None:
        """A branch off main with a commit of its own; main stays checked out."""
        self.git("switch", "-q", "-c", branch, "main")
        (self.repo / "c").write_text(text)
        self.git("add", "c")
        self.git("commit", "-qm", text)
        self.git("switch", "-q", "main")

    def test_forced_commands_that_overwrite_changes_are_refused(self):
        for command, staged in (("rm -f a", False), ("rm -qrf a", True), ("rm --forc a", False), ("mv -f b a", False),
                                ("checkout-index -f a", False), ("checkout-index -af", False),
                                ("read-tree -u --reset HEAD", False), ("read-tree --reset -u HEAD", True), ("reset --merge", True)):
            with self.subTest(command=command):
                self.git("reset", "-q", "--hard")
                (self.repo / "a").write_text("MINE\n")
                if staged:
                    self.git("add", "a")
                self.assertIn("PUB-2", self.refused(f"git {command}"))
                self.assertEqual(self.git(*command.split()).returncode, 0)
                kept = [path for path in (self.repo / "a", self.repo / "b") if path.exists() and "MINE" in path.read_text()]
                self.assertEqual(kept, [], "refused, and yet it keeps the change")

    def test_the_same_commands_without_the_loss_pass(self):
        for command in ("rm a", "rm --cached a", "rm -nf a", "mv a c", "checkout-index a", "checkout-index --prefix=out/ a",
                        "read-tree --reset HEAD", "read-tree HEAD", "reset", "reset --keep HEAD"):
            with self.subTest(command=command):
                self.git("reset", "-q", "--hard")
                self.git("clean", "-fdq")
                (self.repo / "a").write_text("MINE\n")
                self.assertEqual(self.refused(f"git {command}"), "")
                self.git(*command.split())
                self.assertTrue(any("MINE" in path.read_text() for path in self.repo.iterdir() if path.is_file()), "it was let through and lost the change")

    def test_a_forced_command_that_looks_harmless_loses_them_too(self):
        (self.repo / "a").write_text("MINE\n")
        self.git("add", "a")
        (self.repo / "a").write_text("other\n")
        self.assertNotEqual(self.git("rm", "--cached", "a").returncode, 0, "git itself keeps what is only staged")
        self.assertIn("PUB-2", self.refused("git rm -f --cached a"))
        self.assertIn("PUB-2", self.refused("git checkout-index -f --prefix=./ a"))

    def test_an_aborted_merge_passes_and_keeps_earlier_changes(self):
        self.commit("topic", "one")
        (self.repo / "c").write_text("two")
        self.git("add", "c")
        self.git("commit", "-qm", "two")
        (self.repo / "a").write_text("MINE\n")
        for operation in ("merge", "cherry-pick"):
            self.assertNotEqual(self.git(operation, "topic").returncode, 0)
            self.assertEqual(self.refused(f"git {operation} --abort"), "")
            self.assertEqual(self.git(operation, "--abort").returncode, 0)
            self.assertEqual((self.repo / "a").read_text(), "MINE\n")
        self.assertEqual(self.refused("git rebase --abort"), "")

    def test_a_submodule_with_changes_is_not_forced(self):
        self.git("submodule", "add", "-q", str(self.make("library")), "sub")
        for command in ("submodule update --force", "submodule update --init -f", "submodule deinit -f sub"):
            self.assertIn("PUB-2", self.refused(f"git {command}"), command)
        for command in ("submodule update --init", "submodule status", "submodule add -f x y"):
            self.assertEqual(self.refused(f"git {command}"), "", command)

    def test_a_worktree_is_removed_by_force_only_without_changes(self):
        copy = self.root / "copy"
        self.git("worktree", "add", "-q", "-b", "side", str(copy))
        self.assertEqual(self.refused("git worktree remove --force ../copy"), "")
        self.git("config", "status.showUntrackedFiles", "no")
        (copy / "new").write_text("MINE")
        for command in (f"git worktree remove --force {copy.as_posix()}", "git worktree remove -f ../copy", "git worktree remove copy --force",
                        'git worktree remove --force "$COPY"', "git worktree list | xargs git worktree remove --force"):
            self.assertIn("PUB-2", self.refused(command), command)
        (self.repo / "copy").mkdir()
        self.assertIn("PUB-2", self.refused("git worktree remove --force copy"), "git takes the name for ../copy first")
        self.assertEqual(self.refused("git worktree remove ../copy"), "", "git refuses it by itself")
        self.assertEqual(self.refused("git worktree remove --force ../never-made"), "")

    def test_a_branch_that_holds_the_only_copy_of_commits_stays(self):
        self.commit("topic", "one")
        for command in ("branch -D topic", "branch -d -f topic", "branch --delete --force topic", "branch -f topic main", "branch -M topic",
                        "branch -M main topic", "branch -C main topic", "checkout -B topic", "checkout -Btopic main", "switch -C topic", "switch --force-create=topic",
                        "switch -C topic main", 'branch -D "$OLD"', "switch main -C topic", "checkout main -B topic", "worktree add -B topic ../wt main",
                        "branch -D @{-1}", "branch --list 'top*' | xargs git branch -D", "branch --list | xargs -I{} git branch -D {}",
                        "branch -D top{ic,x}", "worktree add -fB topic ../wt main", "switch -C ''", "branch -f '' main",
                        "--git-dir=.git branch -D topic", "fetch . && git switch -C topic main"):
            with self.subTest(command=command):
                self.assertIn("PUB-2", self.refused(f"git {command}"))
        self.git("switch", "-q", "topic")
        (self.repo / "a").write_text("MINE\n")
        self.git("stash")
        self.git("switch", "-q", "main")
        self.assertIn("topic", self.refused("git branch -D topic"), "a stash made on it keeps nothing once popped")
        for command in ("branch -d topic", "branch -m topic other", "branch -D missing", "branch topic2 topic", "branch -r -D origin/topic",
                        "switch -c other", "checkout -B other", "branch -M main", "branch -v"):
            with self.subTest(command=command):
                self.assertEqual(self.refused(f"git {command}"), "")
        self.assertEqual(self.refused("git switch -C topic topic"), "", "it stays where it is")
        self.git("switch", "-q", "topic")
        for command in ("switch -C topic", "branch -M topic"):
            self.assertEqual(self.refused(f"git {command}"), "", command)
        for command in ("git switch -C topic main", "git checkout -B topic -", "git switch main; git switch -C topic"):
            self.assertIn("PUB-2", self.refused(command), command)
        self.git("switch", "-q", "--detach")
        self.git("commit", "-q", "--allow-empty", "-m", "ahead")
        self.assertEqual(self.refused("git branch -f topic HEAD"), "", "it moves forward")

    def loses(self, start: str, command: str, ahead: bool) -> tuple[bool, bool]:
        """(refused, the commit of `topic` is gone) for a command on a copy of the repository with `start` checked out."""
        base, tip = self.repo, self.git("rev-parse", "topic").stdout.strip()
        with tempfile.TemporaryDirectory(dir=self.root) as folder:
            self.repo = Path(shutil.copytree(base, Path(folder) / "copy"))
            try:
                if ahead:  # a branch with one commit more
                    self.git("switch", "-q", "-c", "ahead", "topic")
                    self.git("commit", "-q", "--allow-empty", "-m", "further")
                self.git("switch", "-q", start)
                refused = "PUB-2" in self.refused(f"git {command}")
                self.git(*command.split())
                return refused, not self.git("for-each-ref", "--contains", tip).stdout
            finally:
                self.repo = base

    def test_less_usual_commands_do_not_move_a_branch_off_its_only_commits(self):
        self.commit("topic", "one")
        here = ("reset --keep main", "reset --kee main", "reset -q --keep HEAD~1", "update-ref HEAD main",
                "update-ref -m why HEAD main", "update-ref -d HEAD", "update-ref -dm why refs/heads/topic")
        anywhere = ("update-ref -d refs/heads/topic", "update-ref refs/heads/topic main", "update-ref -m why refs/heads/topic main",
                    "update-ref --no-deref -d refs/heads/topic")
        elsewhere = ("fetch . +main:topic", "fetch -f . main:topic", "fetch -qf . main:refs/heads/topic", "fetch . +main:heads/topic",
                     "fetch --force . main:topic", "fetch . +main:refs/remotes/x/y +main:topic", "pull . +main:topic", "push . :topic",
                     "push . --delete topic", "push .git :topic", "push -d . topic", "push ./ :refs/heads/topic", "push --delete . heads/topic")
        for start, command in [("topic", command) for command in (*here, *anywhere)] + [("main", command) for command in (*anywhere, *elsewhere)]:
            with self.subTest(start=start, command=command):
                self.assertEqual(self.loses(start, command, ahead=False), (True, True))
                self.assertEqual(self.loses(start, command, ahead=True), (False, False), "another branch keeps the commit")
        for start, command in (*(("topic", command) for command in ("reset --keep", "reset --keep HEAD", "reset --keep @")),
                               *(("main", command) for command in (
                                   "update-ref refs/heads/new topic", "update-ref refs/remotes/x/y main", "update-ref -d refs/remotes/x/y",
                                   "fetch . topic:new", "fetch . main:topic", "fetch . +topic:topic", "fetch . +refs/heads/*:refs/remotes/x/*",
                                   "fetch -f . main", "fetch --dry-run . +main:topic", "push --dry-run . --delete topic", "push -n . :topic",
                                   "push . :missing", "push . topic:new", "push . --delete refs/remotes/x/y", "reset --keep topic"))):
            with self.subTest(start=start, command=command):
                self.assertEqual(self.loses(start, command, ahead=False), (False, False))
        self.git("switch", "-q", "topic")
        for command in ("reset --soft HEAD~1", "reset HEAD~1"):  # the branch moves, the files keep the change
            self.assertEqual(self.refused(f"git {command}"), "")
        self.git("switch", "-q", "--detach")
        for command in ("reset --keep HEAD", "reset --keep main", "update-ref HEAD main"):  # no branch is checked out
            self.assertEqual(self.refused(f"git {command}"), "", command)
        for command in ('update-ref "refs/backup/$(date +%s)" HEAD', "fetch -f --depth 1 https://localhost:1/o/r.git main"):
            self.assertEqual(self.refused(f"git {command}"), "", command)

    def test_a_line_that_takes_both_copies_is_refused(self):
        self.commit("topic", "one")
        for ref, lines in (("refs/tags/kept", ("git update-ref -m cleanup -d refs/tags/kept && git branch -D topic",
                                               "git fetch . +main:refs/tags/kept +main:topic", "git fetch . +main:tags/kept && git branch -D topic",
                                               "git fetch -p -P origin && git branch -D topic",
                                               "git -c fetch.prune=true -c fetch.pruneTags=true fetch && git branch -D topic",
                                               "git fetch -p origin '+refs/tags/*:refs/tags/*' && git branch -D topic",
                                               "git fetch origin '+refs/tags/*:refs/tags/*' && git branch -D topic",
                                               'git update-ref -d "refs/tags/$x" && git branch -D topic',
                                               "git push . --delete refs/tags/{} && git branch -D topic")),
                           ("refs/remotes/x/y", ("git fetch . +main:refs/remotes/x/y +main:topic", "git update-ref refs/remotes/x/y main; git branch -D topic",
                                                 "git fetch . +main:refs/remotes/x/y && git branch -f topic x/y"))):
            self.git("update-ref", ref, "topic")
            for line in lines:
                with self.subTest(line=line):
                    self.assertIn("PUB-2", self.refused(line))
            self.assertEqual(self.refused("git fetch --dry-run -p -P && git branch -D topic"), "")
            for line in ("git fetch --prune origin && git branch -D topic", "git fetch -p origin && git branch -D topic"):
                self.assertEqual("PUB-2" in self.refused(line), ref.startswith("refs/remotes"), f"{line}: a prune leaves the tags")
            self.git("update-ref", "-d", ref)

    def test_a_branch_a_command_does_not_show_is_not_moved(self):
        self.commit("topic", "one")
        for command in ("git update-ref --stdin < moves", 'git update-ref "$REF" main', "git switch topic && git reset --keep main",
                        "git switch topic && git commit -m x && git reset --keep HEAD~1", "git fetch . '+refs/heads/*:refs/heads/*'",
                        "git fetch -f --depth 1 origin main:topic", "git fetch origin +pull/5/head:topic",
                        "git push . :refs/tags/kept && git branch -D topic", "git fetch origin '+refs/*:refs/*'", "git fetch -p origin 'refs/heads/*:refs/heads/*'",
                        "git for-each-ref --format='%(refname)' refs/heads/topic | xargs git update-ref -d",
                        "git for-each-ref refs/heads | xargs -I{} git update-ref -d {}", "echo topic | xargs git push . --delete",
                        "echo topic | xargs -I{} git push . --delete {}", "echo +main:topic | git fetch . --stdin"):
            self.git("tag", "kept", "topic") if "kept" in command else None
            with self.subTest(command=command):
                self.assertIn("PUB-2", self.refused(command))

    def test_a_push_to_this_repository_by_its_path_deletes_a_local_branch(self):
        self.commit("topic", "one")
        self.git("worktree", "add", "-q", "--detach", str(self.root / "copy"))
        (self.repo / "folder").mkdir()
        self.make("other")
        repo = self.repo.as_posix()  # Bash takes a bare backslash for an escape; PowerShell gives git the path as Windows writes it
        for tool, paths in (("Bash", (".git", repo, f"{repo}/", f"file://{repo}", "../repo", "../copy", f"{repo}/.git")),
                            ("PowerShell", (str(self.repo), f"{self.repo}{os.sep}", str(self.repo / ".git"), os.path.join("..", "copy")))):
            for path in paths:
                for command in (f"push {path} :topic", f"push {path} --delete topic"):
                    with self.subTest(tool=tool, command=command):
                        self.assertIn("PUB-2", self.refused(f"git {command}", tool))
        self.assertIn("PUB-2", self.refused("cd folder && git push ../repo :topic"), "git reads the path from the top level")
        for path in ("origin", "../other", "folder", "https://localhost:1/o/r.git", '"$REMOTE"'):
            self.assertEqual(self.refused(f"git push {path} :topic"), "", path)
        self.git("remote", "add", "self", str(self.repo))
        self.git("remote", "add", "away", "https://localhost:1/o/r.git")
        for remote in ("self", '"$PWD"', '"${PWD}"', '"$PWD/.git"'):
            self.assertIn("PUB-2", self.refused(f"git push {remote} :topic"), remote)
        for remote in ("away", '"$PWD/../other"', '"$PWDX"'):
            self.assertEqual(self.refused(f"git push {remote} :topic"), "", remote)
        self.git("update-ref", "refs/remotes/away/topic", "topic")
        for remote in (".", "self", '"$PWD"'):
            self.assertEqual(self.refused(f"git push {remote} :topic"), "", f"{remote}: another remote-tracking branch keeps the commit")
        self.git("update-ref", "-d", "refs/remotes/away/topic")
        for command in ('git -C repo push "$PWD/repo" :topic', "cd repo && git push self :topic"):
            answer = review_gate.decide({"tool_name": "Bash", "cwd": str(self.root), "tool_input": {"command": command}},
                                        review_gate.ProtectedBranches(review_gate.HookConfig({}), Topics()))
            self.assertIn("PUB-2", answer["hookSpecificOutput"]["permissionDecisionReason"] if answer else "", command)
        self.git("push", "self", "topic:topic")
        self.git("fetch", "self")
        self.git("tag", "kept", "topic")
        self.assertEqual(self.refused("git push self :topic"), "", "the tag keeps the commit")
        self.git("tag", "-d", "kept")
        self.assertIn("PUB-2", self.refused("git push self :topic"), "the remote-tracking branch goes with it")
        self.git("push", "self", ":topic")
        self.assertEqual(self.git("for-each-ref", "refs/heads/topic", "refs/remotes/self/topic").stdout, "")

    def test_a_branch_checked_out_by_symbolic_ref_is_the_one_that_moves(self):
        self.commit("topic", "one")
        line = "git symbolic-ref HEAD refs/heads/topic && git reset --keep main"
        for start in (line, line.replace("HEAD refs", "-m why HEAD refs"), line.replace("refs/heads/topic", '"$REF"')):
            self.assertIn("PUB-2", self.refused(start), start)
        for elsewhere in ("-m HEAD refs/remotes/origin/HEAD refs/heads/topic", "-d HEAD refs/heads/topic", "HEAD x refs/heads/topic",
                          "HEAD refs/heads/a..b", "HEAD refs/heads/missing"):  # HEAD stays on main, or it may
            self.assertNotEqual(self.refused(f"git symbolic-ref {elsewhere}; git push origin HEAD"), "", elsewhere)
        for harmless in ("git symbolic-ref HEAD && git reset --keep topic", "git symbolic-ref --short HEAD && git reset --keep topic",
                         "git symbolic-ref refs/remotes/origin/HEAD && git reset --keep topic"):
            self.assertEqual(self.refused(harmless), "", harmless)

    def test_a_fetch_that_prunes_by_the_settings_may_take_the_other_copy(self):
        self.commit("topic", "one")
        self.git("update-ref", "refs/remotes/origin/topic", "topic")
        lines = [f"git {fetch} && git branch -D topic" for fetch in ("fetch", "fetch origin", "pull", "remote update")]
        for setting in ("fetch.prune", "remote.origin.prune"):
            for value, lost in (("false", False), ("true", True)):
                self.git("config", setting, value)
                for line in lines:
                    with self.subTest(setting=setting, value=value, line=line):
                        self.assertEqual("PUB-2" in self.refused(line), lost)
                self.assertEqual(self.refused("git fetch --no-prune && git branch -D topic"), "")
                self.assertEqual(self.refused("git branch -D topic"), "")
            self.git("config", "--unset", setting)
        self.assertIn("PUB-2", self.refused("git -c fetch.prune=true fetch && git branch -D topic"))
        self.git("config", "fetch.prune", "true")
        for line in ("git -c fetch.prune=false fetch && git branch -D topic", "git fetch origin main && git branch -D topic",
                     "git fetch --depth 1 origin main && git branch -D topic"):  # named refspecs prune nothing else
            self.assertEqual(self.refused(line), "", line)
        self.assertIn("PUB-2", self.refused("git fetch --depth 1 origin && git branch -D topic"))
        for value in ("--filter blob:none", "--filt blob:none", "-qj 2"):  # the value of an option is no refspec
            self.assertIn("PUB-2", self.refused(f"git fetch -p {value} origin && git branch -D topic"), value)
        self.git("switch", "-q", "topic")
        self.assertEqual(self.refused("git fetch origin main && git checkout -B topic origin/topic"), "")
        for line in ("git fetch origin && git reset --keep origin/topic", "git fetch -p origin && git checkout -B topic origin/topic"):
            self.assertIn("PUB-2", self.refused(line), f"{line}: the fetch may bring a rewritten branch")
        self.assertIn("PUB-2", self.refused("git fetch origin && git reset --keep main"))
        with mock.patch.object(review_gate, "run", side_effect=lambda args, *rest: subprocess.CompletedProcess(args, 128, "", "broken")
                               if "config" in args else review_common.run(args, *rest)):
            self.assertIn("PUB-2", self.refused("git fetch && git branch -D topic"), "settings git cannot read")

    def test_a_branch_named_in_another_case_is_the_same_one(self):
        self.commit("topic", "one")
        if (self.repo / ".git/refs/heads/TOPIC").exists():  # the disk ignores the case
            self.assertIn("PUB-2", self.refused("git branch -D Topic"))

    def test_commits_the_line_makes_are_not_taken_for_kept(self):
        self.commit("topic", "one")
        self.git("update-ref", "refs/remotes/origin/topic", "topic")
        self.git("switch", "-q", "topic")
        for command in ("git commit -qam wip && git switch -q main && git branch -D topic", "git branch -m topic old && git branch -D old",
                        "git switch -c new; git commit -m x; git switch main; git branch -D new"):
            self.assertIn("PUB-2", self.refused(command), command)
        for command in ("git switch main && git pull && git branch -D topic", "git switch -C topic origin/topic && git commit -m x && git push",
                        "git commit -m x && git branch -M topic && git push -u origin topic", "git fetch && git branch -D topic"):
            self.assertEqual(self.refused(command), "", command)

    def test_a_new_repository_gets_its_first_branch(self):
        command = "git add . && git commit -m first && git branch -M main && git push -u origin topic"
        self.repo = self.root / "new"
        self.repo.mkdir()
        self.assertEqual(self.refused(f"git init && {command}"), "")
        self.git("init", "-q", "-b", "master")
        self.assertEqual(self.refused(command), "")

    def test_a_branch_git_cannot_be_asked_about_stays(self):
        with mock.patch.object(review_gate.ProtectedBranches, "_git", return_value=None):
            self.assertIn("PUB-2", self.refused("git branch -D topic"))

    def test_a_branch_whose_commits_are_kept_elsewhere_goes(self):
        self.commit("topic", "one")
        self.git("branch", "copy", "topic")
        self.assertEqual(self.refused("git branch -D topic"), "")
        for command in ("git branch -D topic copy", "git branch -D topic; git branch -D copy", "git branch -f topic main; git branch -D copy",
                        "git branch -f copy main; git branch -f topic copy"):
            self.assertIn("PUB-2", self.refused(command), "both copies go")
        self.git("branch", "-D", "copy")
        self.git("tag", "kept", "topic")
        self.assertEqual(self.refused("git branch -D topic"), "")
        self.git("tag", "-d", "kept")
        self.git("merge", "-q", "topic")
        self.assertEqual(self.refused("git branch -D topic"), "")

    def test_a_branch_on_the_server_goes_unless_the_line_deletes_it_there_too(self):
        self.commit("topic", "one")
        self.git("update-ref", "refs/remotes/origin/topic", "topic")
        self.assertEqual(self.refused("git branch -D topic"), "")
        for push in ("git push origin --delete topic", "git push -d origin topic", "git push origin :topic", "git push origin :refs/heads/topic"):
            self.assertIn("PUB-2", self.refused(f"{push} && git branch -D topic"), push)
            self.assertIn("PUB-2", self.refused(f"git branch -D topic && {push}"), push)
        for removal in ("git fetch -p", "git fetch --prune origin", "git pull --prune", "git remote prune origin", "git remote remove origin",
                        "git remote update -p", "git branch -rd origin/topic", "git branch -r -D origin/topic"):
            self.assertIn("PUB-2", self.refused(f"{removal} && git branch -D topic"), removal)
        self.git("update-ref", "-d", "refs/remotes/origin/topic")
        self.git("tag", "kept", "topic")
        self.assertIn("PUB-2", self.refused("git branch -D topic; git tag -d kept"))

    def test_a_push_from_an_unknown_branch_is_judged_by_every_remote_it_may_take(self):
        self.commit("topic", "one")
        for remote in ("origin", "own"):
            self.git("remote", "add", remote, f"git@github.com:o/{remote}.git")
        for key, value in (("remote.pushDefault", "own"), ("push.default", "upstream")):
            self.git("config", key, value)
        config = review_gate.HookConfig({"direct_push_repos": ["o/own"]})

        def refused(command: str) -> bool:
            payload = {"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": command}}
            return review_gate.decide(payload, review_gate.ProtectedBranches(config, Topics())) is not None
        lines = ("git switch -c topic; git push", "git switch -; git push", "git checkout - && git push")
        for command in lines:
            self.assertFalse(refused(command), f"every branch goes to the exempt repository: {command}")
        for branch in ("main", "topic"):
            self.git("config", f"branch.{branch}.pushRemote", "origin")
            self.git("config", f"branch.{branch}.merge", "refs/heads/main")
        for command in lines:
            self.assertTrue(refused(command), command)
        self.git("switch", "-q", "topic")
        self.assertTrue(refused("git switch -c main; git push"))


if __name__ == "__main__":
    unittest.main()
