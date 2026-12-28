"""Version control adapters of the review gates: what counts as publishing, and how a workplace adapter plugs in.

Run: python3 -m unittest discover -s layers/core/hooks -p 'test_*.py'
"""

from __future__ import annotations

import json
import time
import os
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_support import HermeticTest, allow_other_vendor  # noqa: E402

import hook_config  # noqa: E402
import review_common  # noqa: E402
import review_evidence  # noqa: E402
from review_common import GitAdapter, Publication, ShellCommand, VcsAdapter, VcsRegistry  # noqa: E402


class SampleAdapter(VcsAdapter):
    names = ("vcsx",)
    root_command = ["vcsx", "root"]

    def match(self, words, directory):
        if Path(words[0]).name == "vcsx" and words[1:3] == ["pr", "publish"]:
            return Publication("vcsx", "publish", directory, words[3] if len(words) > 3 else None, None, None)
        return None

    def accepts_test_runner(self, argv):
        return Path(argv[0]).name == "vcsx" and argv[1:2] == ["test"]


def workplace_module():
    module = types.ModuleType("vcs_workplace")
    module.adapters = lambda: [SampleAdapter()]
    return module


class GitPublicationTest(HermeticTest):
    def parse(self, command):
        return Publication.parse(command, Path("/tmp/repo"))

    def test_a_publication_inside_a_substitution_or_a_wrapper_is_seen(self):
        for command in ("url=$(gh pr create --fill)", "echo `gh pr ready 5`", "env GH_PROMPT_DISABLED=1 gh pr ready 5",
                        "git push && url=$(gh pr create --fill) && echo $url"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.parse(command))

    def test_gh_publishing_commands(self):
        created = self.parse("gh pr create --base main --body-file body.md")
        self.assertEqual((created.vcs, created.action, created.base), ("gh", "create", "main"))
        self.assertEqual(created.message_file, Path("/tmp/repo/body.md"))
        ready = self.parse("cd /tmp/other && gh pr ready 12")
        self.assertEqual((ready.action, ready.pr, ready.repo), ("publish", "12", Path("/tmp/other")))

    def test_the_repository_option_is_read_wherever_gh_takes_it(self):
        for command in ("gh -R o/r pr ready 12", "gh pr -R o/r ready 12", "gh pr ready -R o/r 12", "gh pr ready 12 --repo o/r",
                        "gh pr ready --repo=o/r 12", "gh pr ready -Ro/r 12", "gh pr ready -R=o/r 12"):
            with self.subTest(command=command):
                ready = self.parse(command)
                self.assertEqual((ready.action, ready.pr, ready.slug), ("publish", "12", "o/r"))
        created = self.parse("gh --repo o/r pr create -B main")
        self.assertEqual((created.action, created.base, created.slug), ("create", "main", "o/r"))
        self.assertIsNone(self.parse("gh pr ready 12").slug)
        # The shell hands gh a repository from the line: the hook cannot see which.
        for command in ("GH_REPO=o/r gh pr ready 12", "export GH_HOST=h; gh pr create", "export GH_\\REPO=o/r; gh pr ready 12",
                        "export 'GH_'\"REPO\"=o/r; gh pr ready 12", 'export "$x"GH_REPO=o/r; gh pr ready 12'):
            with self.subTest(command=command):
                self.assertEqual(self.parse(command).slug, Publication.UNKNOWN_REPO)

    def test_timeout_options_do_not_hide_the_program(self):
        for command in ("timeout 60 gh pr ready 12", "timeout -k 5 60 gh pr ready 12",
                        "timeout --preserve-status -s KILL 1m gh pr ready 12", "timeout -vk 5 60 gh pr ready 12",
                        "timeout --kill 5 --sig=KILL 60 gh pr ready 12", "timeout -k5 60 gh pr ready 12",
                        "timeout -k5s 60 gh pr ready 12", "timeout -sbus -vk 1.5s 60 gh pr ready 12"):
            with self.subTest(command=command):
                self.assertEqual(self.parse(command).pr, "12")

    def test_drafts_and_other_commands_are_not_publications(self):
        for command in ("gh pr create --draft", "gh pr view 3", "git push", "echo 'gh pr ready'", "vcsx pr publish 7",
                        "gh pr create --draft=true --fill", "gh pr create -fd", "gh pr new -d", "gh pr create -tTitle -d",
                        "gh pr create --help", "gh pr create -h", "gh pr create --dry-run -H topic", "gh pr ready --help",
                        "gh pr ready 5 --undo", "gh -R o/r pr create --draft"):
            with self.subTest(command=command):
                self.assertIsNone(self.parse(command))

    def test_an_option_value_is_never_taken_for_a_switch(self):
        # gh reads these as a PR titled "--draft", a value of -t, and switches it does not have: all publish.
        for command in ("gh pr create --title --draft", "gh pr create -t -d", "gh pr create --body -d", "gh pr new --fill",
                        "gh pr create --draft=false", "gh pr create --bogus --draft", "gh pr create -dx"):
            with self.subTest(command=command):
                self.assertEqual(self.parse(command).action, "create")
        self.assertEqual(self.parse("gh pr ready --undo=false 5").pr, "5")


class ShellCommandOrderTest(HermeticTest):
    def names(self, line: str) -> list[str]:
        return [words[0] for words, _directory in ShellCommand(line).launched(Path("."), {"info", "first", "last", "git"})]

    def test_each_run_is_found_once_in_the_order_the_shell_runs_it(self):
        self.assertEqual(self.names("info $(first) && last"), ["first", "info", "last"])
        self.assertEqual(self.names('info $(info "$(first)") && last'), ["first", "info", "info", "last"])
        self.assertEqual(self.names('info "$(first)" && last'), ["first", "info", "last"])
        self.assertEqual(self.names("info `first` && last"), ["first", "info", "last"])
        self.assertEqual(self.names('x="$(printf ")"; first)" && last'), ["first", "last"])
        self.assertEqual(self.names('x="$(echo "# not a comment"; first)"'), ["first"])
        self.assertEqual(self.names("X=$(\nfirst\n) info"), ["first", "info"])
        self.assertEqual(self.names("echo $(" * 4 + "first" + ")" * 4), ["first"])
        self.assertEqual(self.names("info __substitution_0__"), ["info"])
        # Bash expands the command's words before the assignments in front of it.
        self.assertEqual(self.names("X=$(first) info $(last)"), ["last", "first", "info"])
        # eval gets the output of the substitution, which ran once already.
        self.assertEqual(self.names("eval info $(first)"), ["first", "info"])

    def test_each_substitution_read_by_eval_stays_its_own_unknown(self):
        runs = ShellCommand("eval git remote add $(a) u1 '&&' git push $(b) main").launched(Path("."), {"git"})
        remotes = [words[3] for words, _directory in runs if words[1] == "remote"] + [words[2] for words, _directory in runs if words[1] == "push"]
        self.assertEqual(len(set(remotes)), 2)
        self.assertTrue(all(remote.startswith("$") for remote in remotes))
        line = "sh -c 'eval info $(first)' && sh -c 'eval info $(second)'"
        names = [words[1] for words, _directory in ShellCommand(line).launched(Path("."), {"info"})]
        self.assertEqual(len(set(names)), 2)
        self.assertTrue(all(name.startswith("$") for name in names))

    def test_plain_assignments_cost_no_extra_parse(self):
        with mock.patch.object(ShellCommand, "_tokens", autospec=True, side_effect=ShellCommand._tokens) as tokens:
            ShellCommand(";".join(["X=1"] * 100)).launched(Path("."), {"info"})
        self.assertLess(tokens.call_count, 5)


class ShellDirectoryTest(HermeticTest):
    def test_a_plain_cd_moves_the_next_command(self):
        for line in ("cd /srv/x && git push", "cd -- /srv/x; git push", "cd /srv && cd x && git push"):
            with self.subTest(line=line):
                self.assertEqual(self.directories(line), [Path("/srv/x")])
        # In a line with a compound command even a plain cd may not run where it stands.
        self.assertIn("$", str(self.directories("{ cd /srv/y; }; cd /srv/x && git push")[0]))
        for line in ("cd /srv && cd -- -x && git push", "cd /srv && cd -- - && git push", "cd -; git push"):
            with self.subTest(line=line):
                self.assertIn("$", str(self.directories(line)[0]))

    def test_any_other_cd_leaves_the_directory_unresolved(self):
        for line in ("{ cd /srv/x; git push; }", "builtin cd /srv/x && git push", "command cd /srv/x && git push",
                     "time cd /srv/x; git push", "time -p cd /srv/x; git push", "X=1 cd /srv/x && git push",
                     "HOME=/srv cd; git push", "env cd /srv/x; git push", "cd -P /srv/x; git push", "cd; git push",
                     "if false; then cd /srv/x; fi; git push", "if c; then\n  echo a\n  cd /srv/x\nfi\ngit push",
                     "while c; do cd /srv/x; done; git push", "for f in a b; do cd /srv/x; done; git push",
                     "case $x in a) cd /srv/x;; esac; git push", "f() { cd /srv/x; }; git push",
                     "cd /srv/$(printf x); git push", "time ! cd /srv/x; git push"):
            with self.subTest(line=line):
                self.assertIn("$", str(self.directories(line)[0]))

    def test_cd_as_an_argument_moves_nothing(self):
        self.assertEqual(self.directories("echo cd /srv/x; git push"), [Path("/tmp")])
        self.assertEqual(ShellCommand.program(["builtin", "git", "push"]), ["builtin", "git", "push"])
        self.assertEqual(ShellCommand.program(["builtin", "command", "git", "push"]), ["git", "push"])

    @staticmethod
    def directories(line: str) -> list[Path]:
        return [directory for _words, directory in ShellCommand(line).launched(Path("/tmp"), {"git"})]


class WorkplaceAdapterTest(HermeticTest):
    def setUp(self):
        patcher = mock.patch.dict(sys.modules, {"vcs_workplace": workplace_module()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_registry_adds_workplace_adapters_after_git(self):
        adapters = VcsRegistry.adapters()
        self.assertIsInstance(adapters[0], GitAdapter)
        self.assertIsInstance(VcsRegistry.for_name("vcsx"), SampleAdapter)
        self.assertIsInstance(VcsRegistry.for_name("gh"), GitAdapter)
        with self.assertRaises(ValueError):
            VcsRegistry.for_name("svn")

    def test_workplace_publication_is_found_and_its_runner_accepted(self):
        publication = Publication.parse("vcsx pr publish 7", Path("/tmp"))
        self.assertEqual((publication.vcs, publication.pr), ("vcsx", "7"))
        policy = review_evidence.RunnerPolicy()
        self.assertIsNone(policy.refusal(["vcsx", "test", "unit"]))
        self.assertIsNotNone(policy.refusal(["vcsx", "build"]))


class ReviewerTest(HermeticTest):
    def setUp(self):
        allow_other_vendor()

    def test_codex_review_model_comes_from_the_codex_config(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text('model = "main-model"\nreview_model = "review-model"\n', encoding="utf-8")
            self.assertEqual(review_common.CodexReviewer.configured_review_model(config), "review-model")
            config.write_text('model = "main-model"\n', encoding="utf-8")
            self.assertIsNone(review_common.CodexReviewer.configured_review_model(config))
            config.write_text('review_model = [broken', encoding="utf-8")
            self.assertIsNone(review_common.CodexReviewer.configured_review_model(config))
            self.assertIsNone(review_common.CodexReviewer.configured_review_model(Path(directory) / "absent.toml"))
            with mock.patch.dict(os.environ, {"CODEX_HOME": directory}):
                config.write_text('review_model = "review-model"\n', encoding="utf-8")
                reviewer = review_common.CodexReviewer(Path(directory))
                self.assertEqual(reviewer.model, "review-model")
                self.assertIn("review-model", reviewer.label)

    def test_label_names_the_config_model_when_there_is_no_review_model(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"CODEX_HOME": directory}):
            (Path(directory) / "config.toml").write_text('model = "main-model"\n', encoding="utf-8")
            reviewer = review_common.CodexReviewer(Path(directory))
            self.assertIsNone(reviewer.model)
            self.assertIn("main-model", reviewer.label)
            (Path(directory) / "config.toml").write_text("", encoding="utf-8")
            self.assertIn("Codex default model", review_common.CodexReviewer(Path(directory)).label)

    def test_selected_codex_profile_overrides_top_level_models(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text('model = "top"\nprofile = "work"\n[profiles.work]\nreview_model = "work-review"\nmodel = "work-main"\n'
                              '[profiles.other]\nreview_model = "other-review"\n', encoding="utf-8")
            self.assertEqual(review_common.CodexReviewer.configured_models(config), {"review_model": "work-review", "model": "work-main"})
            config.write_text('model = "top"\nprofile = "missing"\n', encoding="utf-8")
            self.assertEqual(review_common.CodexReviewer.configured_models(config), {"model": "top"})

    def test_config_is_read_without_tomllib(self):
        import builtins
        import tempfile

        real_import = builtins.__import__

        def no_tomllib(name, *args, **kwargs):
            if name == "tomllib":
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text('model = "top#1"  # main\nprofile = "work"\n[features]\nmodel = "not-a-model"\n'
                              "[profiles.'work']\nreview_model = 'work-review'\n", encoding="utf-8")
            with mock.patch.object(builtins, "__import__", no_tomllib):
                self.assertEqual(review_common.CodexReviewer.configured_models(config), {"model": "top#1", "review_model": "work-review"})
            config.write_bytes("model = \"\u043c\"\n".encode("cp1251"))
            self.assertEqual(review_common.CodexReviewer.configured_models(config), {})

    def test_git_bash_drive_paths_on_windows(self):
        with mock.patch.object(review_common.os, "name", "nt"):
            self.assertEqual(review_common.windows_drive_path("/c/Work/junk"), "c:/Work/junk")
            self.assertEqual(review_common.windows_drive_path("/d"), "d:/")
            self.assertEqual(review_common.windows_drive_path("/tmp/x"), "/tmp/x")
        with mock.patch.object(review_common.os, "name", "posix"):
            self.assertEqual(review_common.windows_drive_path("/c/Work"), "/c/Work")

    def test_codex_runs_by_full_path_with_the_review_child_environment(self):
        import tempfile

        calls = {}

        def fake_run(command, input_text, timeout, env=None, cwd=None):
            calls["command"], calls["env"] = command, env
            answer = Path(command[command.index("-o") + 1])
            answer.write_text('{"completed": true, "summary": "s", "findings": []}', encoding="utf-8")
            read = {"type": "item.completed", "item": {"type": "command_execution",
                                                       "command": "/bin/zsh -lc 'cat ~/.codex/skills/code-review-skill/SKILL.md'"}}
            return mock.Mock(returncode=0, stderr="", stdout=json.dumps(read) + "\n")

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"CODEX_HOME": directory}), \
                mock.patch.object(review_common.shutil, "which", lambda name: r"C:\npm\codex.cmd"), \
                mock.patch.object(review_common, "HookConfig", lambda: mock.Mock(review_child_env=lambda: {"RECORDER_OFF": "1"})), \
                mock.patch.object(review_common, "run_tree", fake_run):
            review_common.CodexReviewer(Path(directory)).review("requirements", "diff")
        self.assertEqual(calls["command"][0], r"C:\npm\codex.cmd")
        self.assertEqual((calls["env"]["RECORDER_OFF"], calls["env"]["REVIEW_CHILD"]), ("1", "1"))
        self.assertIn('model_reasoning_effort="high"', calls["command"])
        self.assertEqual(calls["command"].count('windows.sandbox="unelevated"'), 1 if os.name == "nt" else 0)

    # What codex 0.179 and claude 2.1.353 print against a server that refuses every request.
    CODEX_LIMITS = (
        "You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at 5:33 PM.",
        "Quota exceeded. Check your plan and billing details.",
        "Your workspace is out of credits. Add credits to continue.",
        "You hit your spend cap set in your workspace. Increase your spend cap to continue.",
        "Your API key has reached its spend limit.",
        "You've reached your spend limit. Contact your administrator for more access.",
        "You're out of credits. Your workspace is out of credits. Add credits to continue using Codex.",
    )
    CODEX_FAILURES = (
        "exceeded retry limit, last status: 429 Too Many Requests. Try again later. If this keeps happening, check your provider's rate limits.",
        "Selected model is at capacity. Please try a different model.",
        "stream disconnected before completion: response.failed",
        "You have reached your rate limit. Try again in 10 seconds.",
        "You've hit your API rate limit. The limit resets in 10 seconds.",
    )
    CLAUDE_LIMITS = (
        "You've hit your 5-hour limit \u00b7 resets 5:33pm (Europe/Budapest)",
        "You've hit your weekly limit \u00b7 resets 5:33pm (Europe/Budapest)",
        "You've hit your Opus limit \u00b7 resets 5:33pm (Europe/Budapest)",
        "You've hit your org's monthly spend limit \u00b7 visit https://claude.ai/admin-settings/usage to raise it",
        "You've hit your team's shared budget \u00b7 ask your admin to raise it at https://claude.ai/admin-settings/usage",
        "Credit balance is too low",
        "You're out of usage credits \u00b7 resets 5:33pm",
        "Your organization is out of usage credits.",
        "You're out of extra usage \u00b7 resets 5:33pm",
        "API Error: Usage credits ran out before the response was finished.",
    )
    CLAUDE_FAILURES = (
        "API Error: Server is temporarily limiting requests (not your usage limit) \u00b7 Too many requests",
        "API Error: Request rejected (429) \u00b7 Too many requests",
        "API Error: Repeated 529 Overloaded errors",
    )

    def codex_fails(self, message: str, stdout_before: str = "") -> Exception:
        events = [{"type": "thread.started"}, {"type": "error", "message": message}, {"type": "turn.failed", "error": {"message": message}}]
        result = mock.Mock(returncode=1, stderr="WARNING: This thread is configured to ask a human for approval.",
                           stdout=stdout_before + "\n".join(json.dumps(event) for event in events))
        with mock.patch.object(review_common, "run_tree", return_value=result), self.assertRaises(RuntimeError) as caught:
            review_common.CodexReviewer(Path(".")).review("requirements", "diff")
        return caught.exception

    def claude_fails(self, message: str, code: int = 1, **answer) -> Exception:
        result = mock.Mock(returncode=code, stderr="", stdout=json.dumps({"type": "result", "subtype": "success", "is_error": True,
                                                                         "result": message, **answer}))
        with mock.patch.object(review_common, "run_tree", return_value=result), self.assertRaises(RuntimeError) as caught:
            review_common.ClaudeReviewer(Path(".")).review("requirements", "diff")
        return caught.exception

    def test_a_used_up_limit_is_told_from_other_failures_of_a_reviewer(self):
        for fails, limits, failures in ((self.codex_fails, self.CODEX_LIMITS, self.CODEX_FAILURES),
                                        (self.claude_fails, self.CLAUDE_LIMITS, self.CLAUDE_FAILURES)):
            for message in limits + failures:
                with self.subTest(message=message):
                    error = fails(message)
                    self.assertIn(message, str(error), "the person sees what the program said")
                    self.assertEqual(isinstance(error, review_common.LimitReached), message in limits)
        self.assertIsInstance(self.claude_fails(self.CLAUDE_LIMITS[0], code=0), review_common.LimitReached)

    def test_the_words_of_a_review_are_not_a_limit(self):
        said = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": self.CODEX_LIMITS[0]}}) + "\n"
        self.assertNotIsInstance(self.codex_fails(self.CODEX_FAILURES[0], said), review_common.LimitReached)
        broken = self.claude_fails(self.CLAUDE_LIMITS[0], code=0, is_error=False)  # an answer, not an error
        self.assertNotIsInstance(broken, review_common.LimitReached)
        for stdout in ("not json", "[1]", '{"type": "turn.failed", "error": null}', '{"type": "error", "message": 5}', ""):
            with self.subTest(stdout=stdout), self.assertRaisesRegex(RuntimeError, "codex exit 1: plain reason"), \
                    mock.patch.object(review_common, "run_tree", return_value=mock.Mock(returncode=1, stderr="plain reason", stdout=stdout)):
                review_common.CodexReviewer(Path(".")).review("requirements", "diff")

    def test_on_windows_codex_reviews_in_its_own_sandbox(self):
        with mock.patch.object(review_common.os, "name", "nt"):
            options = review_common.CodexReviewer.sandbox_options()
            self.assertIsNone(review_common.SandboxSupport.codex(), "proofs run on Windows too")
        self.assertEqual(options, ["-c", 'windows.sandbox="unelevated"'])
        with mock.patch.object(review_common.os, "name", "posix"):
            self.assertEqual(review_common.CodexReviewer.sandbox_options(), [], "elsewhere Codex sandboxes by itself")

    def test_the_skill_files_codex_opened_are_named(self):
        def event(command: str, kind: str = "item.completed", item_type: str = "command_execution") -> str:
            return json.dumps({"type": kind, "item": {"type": item_type, "command": command}})

        home = Path.home().as_posix()  # a POSIX shell line: backslashes there are escapes
        with mock.patch.dict(os.environ, {"CODEX_HOME": "/srv/codex-home"}):
            reads = review_common.SkillReads.parse("\n".join([
                event("/bin/zsh -lc 'cat ~/.codex/skills/code-review-skill/SKILL.md'"),
                event(f"/bin/zsh -lc \"sed -n '1,80p' {home}/.codex/skills/fp-check/references/triage.md\""),
                event("rg -n severity $HOME/.codex/skills/differential-review/patterns.md"),
                event("cat /srv/codex-home/skills/blast-radius/SKILL.md && cat $CODEX_HOME/skills/blast-radius/agents/openai.yaml"),
                event("cat '~/.codex/skills/code-review-skill/reference/Python guide.md'"),
                event("powershell -Command Get-Content ~\\.codex\\skills\\openhands-code-review\\SKILL.md"),
                event("cat ~/.codex/skills/code-review-skill/SKILL.md"),  # read again: listed once
                event("test -e ~/.codex/skills/unused/SKILL.md && ls ~/.codex/skills/listed"),
                event("cat /tmp/project/.codex/skills/project-review/SKILL.md ~/notes/skills/x/y.md"),
                event("cat ~/.codex/skills/not-finished/SKILL.md", kind="item.started"),
                event("cat ~/.codex/skills/a-message/SKILL.md", item_type="agent_message"),
                "not json", "[1, 2]", "",
            ]))
        self.assertEqual(reads, ["code-review-skill/SKILL.md", "fp-check/references/triage.md",
                                 "differential-review/patterns.md", "blast-radius/SKILL.md",
                                 "blast-radius/agents/openai.yaml", "code-review-skill/reference/Python guide.md",
                                 "openhands-code-review/SKILL.md"])

    def test_on_windows_paths_match_in_any_case_and_keep_their_spelling(self):
        command = json.dumps({"type": "item.completed", "item": {"type": "command_execution",
                                                                 "command": "cat $HOME/.codex/skills/Code-Review/SKILL.md"}})
        twice = command.replace("SKILL.md", "SKILL.md ~/.codex/skills/code-review/skill.md")
        with mock.patch.object(review_common.SkillReads, "CASELESS", True):
            self.assertEqual(review_common.SkillReads.parse(command.replace("$HOME/.codex", "$home/.CODEX")), ["Code-Review/SKILL.md"])
            self.assertEqual(review_common.SkillReads.parse(twice), ["Code-Review/SKILL.md"])
        with mock.patch.object(review_common.SkillReads, "CASELESS", False):
            self.assertEqual(review_common.SkillReads.parse(command.replace("$HOME/.codex", "$home/.CODEX")), [])

    def test_files_the_proof_rerun_opens_are_not_the_reviewers(self):
        reviewer = review_common.CodexReviewer(Path("."))
        opened = json.dumps({"type": "item.completed", "item": {"type": "command_execution",
                                                                "command": "cat ~/.codex/skills/fp-check/SKILL.md"}})

        def fake_run(command, input_text, timeout, env=None, cwd=None):
            Path(command[command.index("-o") + 1]).write_text('{"results": []}', encoding="utf-8")
            return mock.Mock(returncode=0, stderr="", stdout=opened)

        with mock.patch.object(review_common, "run_tree", fake_run):
            reviewer._exec_schema("prompt", {"type": "object"}, "workspace-write", Path("."))
        self.assertEqual(reviewer.skills_read, [])

    def test_a_claude_review_and_its_proof_rerun_share_the_deadline(self):
        timeouts = []

        def ask(claude, prompt, schema):
            timeouts.append(claude.timeout)
            if len(timeouts) == 1:
                return {"completed": True, "summary": "s", "findings": [
                    {"priority": "P1", "file": "a", "line": 1, "title": "t", "body": "b",
                     "proof": {"command": "pwd", "observed": "x", "expected": "y"}}], "fixed": []}, 0.1
            return {"results": []}, None

        with mock.patch.object(review_common.SandboxSupport, "claude", return_value=""), \
                mock.patch.object(review_common.HeadlessClaude, "ask", ask):
            review_common.ClaudeReviewer(Path(".")).review_and_prove("d", "p", Path("."), deadline=time.monotonic() + 600)
            self.assertLessEqual(timeouts[0], 600 - review_common.CodexReviewer.PROOF_TIME)
            self.assertLessEqual(timeouts[1], 600)
            with self.assertRaises(RuntimeError):
                review_common.ClaudeReviewer(Path(".")).review_and_prove("d", "p", Path("."), deadline=time.monotonic() + 30)

    def test_a_review_that_stopped_short_fails(self):
        import tempfile

        # The shapes of a reply that waited for a plan approval instead of reviewing: without findings, and by the schema.
        stopped = ('{"summary": "waiting for the plan approval"}',
                   '{"completed": false, "summary": "waiting for the plan approval", "findings": [], "fixed": []}',
                   '{"summary": "waiting for the plan approval", "findings": [], "fixed": []}',
                   '{"completed": null, "summary": "waiting for the plan approval", "findings": [], "fixed": []}')
        reply = {}

        def fake_run(command, input_text, timeout, env=None, cwd=None):
            Path(command[command.index("-o") + 1]).write_text(reply["text"], encoding="utf-8")
            return mock.Mock(returncode=0, stderr="")

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"CODEX_HOME": directory}), \
                mock.patch.object(review_common, "HookConfig", lambda: mock.Mock(review_child_env=lambda: {})), \
                mock.patch.object(review_common, "run_tree", fake_run):
            reviewer = review_common.CodexReviewer(Path(directory))
            for reply["text"] in stopped:
                with self.assertRaisesRegex(RuntimeError, "without findings|did not complete"):
                    reviewer.review("requirements", "diff")
                with self.assertRaisesRegex(RuntimeError, "without findings|did not complete"):
                    reviewer.review_and_prove("requirements", "diff", Path(directory), no_runs="no sandbox")
                with mock.patch.object(review_common.SandboxSupport, "codex", return_value=None), \
                        self.assertRaisesRegex(RuntimeError, "without findings|did not complete"):
                    reviewer.review_and_prove("requirements", "diff", Path(directory), Path(directory))
            reply["text"] = '{"completed": true, "summary": "clean", "findings": [], "fixed": []}'
            self.assertEqual(reviewer.review("requirements", "diff")["findings"], [])
        claude = mock.Mock(ask=lambda prompt, schema: (json.loads(stopped[1]), None))
        with mock.patch.object(review_common, "HeadlessClaude", lambda *args, **kwargs: claude), \
                mock.patch.object(review_common, "HookConfig", lambda: mock.Mock(review_model=lambda: None, review_effort=lambda: None)), \
                self.assertRaisesRegex(RuntimeError, "did not complete"):
            review_common.ClaudeReviewer(Path(".")).review("requirements", "diff")

    def test_run_tree_stops_a_child_that_outlives_its_timeout(self):
        import subprocess
        import time

        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            review_common.run_tree([sys.executable, "-c", "import time; time.sleep(30)"], "", 1)
        self.assertLess(time.monotonic() - started, 15)
        # A child that starts a long-lived grandchild sharing its output pipes, the shape of npm wrappers.
        wrapper = ("import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                   "time.sleep(30)")
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            review_common.run_tree([sys.executable, "-c", wrapper], "", 1)
        self.assertLess(time.monotonic() - started, 15)
        done = review_common.run_tree([sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"], "ok", 30)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "OK"))

    @unittest.skipIf(os.name == "nt", "process groups and SIGTERM are POSIX")
    def test_run_tree_stops_the_reviewer_on_ctrl_c_and_sigterm(self):
        import signal
        import threading
        import time

        script = "import time; time.sleep(30)"
        for interrupt, expected in (("ctrl-c", KeyboardInterrupt), ("sigterm", SystemExit)):
            with self.subTest(interrupt=interrupt):
                killed = []
                real_killpg = os.killpg
                signum = signal.SIGINT if interrupt == "ctrl-c" else signal.SIGTERM
                timer = threading.Timer(0.5, os.kill, (os.getpid(), signum))
                started = time.monotonic()
                with mock.patch.object(review_common.os, "killpg", lambda pid, sig: (killed.append(pid), real_killpg(pid, sig))):
                    timer.start()
                    with self.assertRaises(expected):
                        review_common.run_tree([sys.executable, "-c", script], "", 60)
                self.assertEqual(len(killed), 1)
                self.assertLess(time.monotonic() - started, 15)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    @unittest.skipIf(os.name == "nt", "SIGHUP is POSIX")
    def test_ignored_sighup_stays_ignored_during_a_review(self):
        import signal
        import threading

        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGHUP)).start()
            done = review_common.run_tree([sys.executable, "-c", "import time; time.sleep(1); print('done')"], "", 30)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "done"))
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGHUP, previous)

    @unittest.skipIf(os.name == "nt", "signal handlers are set on POSIX only")
    def test_a_program_that_cannot_start_restores_the_handlers(self):
        import signal

        during_start = []

        def cannot_start(*_args, **_kwargs):
            during_start.append((signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)))
            raise FileNotFoundError("reviewer-program")

        previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            with mock.patch.object(review_common.subprocess, "Popen", cannot_start):
                with self.assertRaises(FileNotFoundError):
                    review_common.run_tree(["reviewer-program"], "", 5)
            self.assertIsNot(during_start[0][0], signal.SIG_DFL)
            self.assertIs(during_start[0][1], signal.SIG_IGN)
            self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGINT, previous_sigint)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    @unittest.skipIf(os.name == "nt", "signal handlers are set on POSIX only")
    def test_a_signal_during_a_failed_start_is_not_lost(self):
        import signal

        def signal_then_fail(*_args, **_kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            raise FileNotFoundError("reviewer-program")

        with mock.patch.object(review_common.subprocess, "Popen", signal_then_fail):
            with self.assertRaises(SystemExit) as raised:
                review_common.run_tree(["reviewer-program"], "", 5)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)

    @unittest.skipIf(os.name == "nt", "process groups and SIGTERM are POSIX")
    def test_a_signal_while_the_reviewer_starts_still_kills_it(self):
        import signal
        import subprocess

        real_popen = subprocess.Popen
        # Python leaves SIGINT ignored when it started ignored (a background job); the test needs the usual handler.
        previous_sigint = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous_sigint)
        for signum, expected in ((signal.SIGTERM, SystemExit), (signal.SIGINT, KeyboardInterrupt)):
            with self.subTest(signal=signum.name):
                children = []

                def popen_then_signal(*args, **kwargs):
                    children.append(real_popen(*args, **kwargs))
                    os.kill(os.getpid(), signum)
                    return children[0]

                with mock.patch.object(review_common.subprocess, "Popen", popen_then_signal):
                    with self.assertRaises(expected):
                        review_common.run_tree([sys.executable, "-c", "import time; time.sleep(30)"], "", 60)
                self.assertEqual(children[0].returncode, -signal.SIGKILL)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    @unittest.skipIf(os.name == "nt", "sessions are POSIX")
    def test_cleanup_does_not_wait_for_a_process_that_left_the_group(self):
        import signal
        import subprocess
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "escapee.pid"
            escapee = ("import pathlib, subprocess, sys, time; "
                       "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True); "
                       "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); time.sleep(30)")
            started = time.monotonic()
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    review_common.run_tree([sys.executable, "-c", escapee, str(pid_file)], "", 1)
                self.assertLess(time.monotonic() - started, 12)
            finally:
                if pid_file.is_file():
                    try:
                        os.kill(int(pid_file.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    @unittest.skipIf(os.name == "nt", "process groups and SIGTERM are POSIX")
    def test_a_repeated_sigterm_does_not_cut_the_cleanup_short(self):
        import signal
        import threading

        killed = []
        real_killpg = os.killpg

        def killpg_after_a_second_sigterm(pid, sig):
            os.kill(os.getpid(), signal.SIGTERM)
            real_killpg(pid, sig)
            killed.append(pid)

        threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
        with mock.patch.object(review_common.os, "killpg", killpg_after_a_second_sigterm):
            with self.assertRaises(SystemExit):
                review_common.run_tree([sys.executable, "-c", "import time; time.sleep(30)"], "", 60)
        self.assertEqual(len(killed), 1)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def test_claude_runs_by_full_path_with_a_one_line_schema(self):
        calls = {}

        def fake_run(command, input_text, timeout, env=None, cwd=None):
            calls["command"] = command
            return mock.Mock(returncode=0, stdout='{"structured_output": {"completed": true, "summary": "s", "findings": []}}', stderr="")

        with mock.patch.object(review_common.shutil, "which", lambda name: r"C:\npm\claude.cmd"), \
                mock.patch.object(review_common, "run_tree", fake_run):
            review_common.ClaudeReviewer(Path("/tmp"), review_common.ReviewPrompt.inline()).review("requirements", "diff")
        command = calls["command"]
        self.assertEqual(command[0], r"C:\npm\claude.cmd")
        self.assertNotIn("\n", command[command.index("--json-schema") + 1])

    def test_claude_reviewer_model_comes_from_the_hook_config(self):
        real_config = review_common.HookConfig
        configured = real_config({"review_model": "claude-fable-5-2", "review_effort": "max"})
        with mock.patch.object(review_common, "HookConfig", lambda: configured):
            reviewer = review_common.ClaudeReviewer(Path("/tmp"))
            self.assertEqual((reviewer.model, reviewer.effort), ("claude-fable-5-2", "max"))
            self.assertEqual(review_common.ClaudeReviewer(Path("/tmp"), model="other").model, "other")
        configured = real_config({"review_model": " claude-fable-5-2 ", "review_effort": " high "})
        self.assertEqual((configured.review_model(), configured.review_effort()), ("claude-fable-5-2", "high"))
        for data in ({}, {"review_model": "", "review_effort": 5}, {"review_model": "  ", "review_effort": "hihg"}):
            with self.subTest(data=data), mock.patch.object(review_common, "HookConfig", lambda: real_config(data)):
                reviewer = review_common.ClaudeReviewer(Path("/tmp"))
                self.assertEqual((reviewer.model, reviewer.effort), (review_common.ClaudeReviewer.MODEL, review_common.ClaudeReviewer.EFFORT))

    def test_codex_reviews_when_it_is_signed_in_and_claude_only_without_it(self):
        which = {"claude": "/usr/bin/claude"}
        with mock.patch.object(review_evidence.shutil, "which", lambda name: which.get(name)), \
                mock.patch.object(review_common.CodexReviewer, "available", return_value=True) as codex:
            reviewer = review_evidence.ReviewerChoice.make(Path("/tmp"))
            self.assertIsInstance(reviewer, review_common.CodexReviewer)
            self.assertEqual(reviewer.prompt.checklist, review_common.ReviewPrompt.from_checklist().checklist)
            codex.return_value = False
            claude = review_evidence.ReviewerChoice.make(Path("/tmp"))
            self.assertIsInstance(claude, review_common.ClaudeReviewer)
            which["claude"] = None
            with self.assertRaises(review_evidence.EvidenceError):
                review_evidence.ReviewerChoice.make(Path("/tmp"))

    def test_the_reviewer_comes_from_the_other_harness_than_the_author(self):
        which = {"claude": "/usr/bin/claude"}
        cases = (({"CODEX_THREAD_ID": "t"}, True, review_common.ClaudeReviewer),
                 ({"CLAUDECODE": "1"}, True, review_common.CodexReviewer),
                 ({"CODEX_THREAD_ID": "t", "CLAUDECODE": "1"}, True, review_common.CodexReviewer),
                 ({}, True, review_common.CodexReviewer),
                 ({"CODEX_THREAD_ID": "t"}, False, review_common.CodexReviewer))
        with mock.patch.object(review_evidence.shutil, "which", lambda name: which.get(name)), \
                mock.patch.object(review_common.CodexReviewer, "available", return_value=True), \
                mock.patch.object(review_common.SandboxSupport, "claude", return_value=None) as sandbox:
            for env, has_claude, expected in cases:
                with self.subTest(env=env, has_claude=has_claude), mock.patch.dict(os.environ, env):
                    which["claude"] = "/usr/bin/claude" if has_claude else None
                    reviewer = review_evidence.ReviewerChoice.make(Path("/tmp"))
                    self.assertIsInstance(reviewer, expected)
                    self.assertEqual(reviewer.prompt.checklist, review_common.ReviewPrompt.from_checklist().checklist)
            # Without its sandbox Claude still reviews Codex's code; its unproven P0-P1 block (PublishTest).
            sandbox.return_value, which["claude"] = "no sandbox", "/usr/bin/claude"
            with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "t"}):
                self.assertIsInstance(review_evidence.ReviewerChoice.make(Path("/tmp")), review_common.ClaudeReviewer)

    def test_code_the_other_vendor_may_not_see_is_reviewed_by_its_own_or_by_nobody(self):
        """`expected` per place: Claude Code, Codex, a person's terminal; None is a refusal with the reason."""
        claude, codex = review_common.ClaudeReviewer, review_common.CodexReviewer
        both, places = ["claude", "codex"], ({"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}, {})
        cases = ((True, True, both, (claude, codex, claude)), (True, False, both, (claude, None, claude)),
                 (False, True, both, (None, codex, codex)), (False, False, both, (None, None, None)),
                 (True, True, ["codex"], (claude, codex, codex)), (False, True, ["claude"], (None, codex, None)))
        with mock.patch.object(review_evidence, "other_vendor_review", return_value=False), \
                mock.patch.object(review_common.CodexReviewer, "available") as signed_in, \
                mock.patch.object(review_evidence.shutil, "which") as which:
            for has_claude, has_codex, agents, expected in cases:
                signed_in.return_value, which.return_value = has_codex, "/usr/bin/claude" if has_claude else None
                for env, kind in zip(places, expected):
                    with self.subTest(claude=has_claude, codex=has_codex, agents=agents, env=env), mock.patch.dict(os.environ, env), \
                            mock.patch.object(review_evidence, "setup_agents", return_value=agents):
                        if kind is None:
                            with self.assertRaisesRegex(review_evidence.EvidenceError, "не разрешено"):
                                review_evidence.ReviewerChoice.make(Path("/tmp"))
                        else:
                            self.assertIsInstance(review_evidence.ReviewerChoice.make(Path("/tmp")), kind)

    def test_a_used_up_limit_hands_nothing_to_a_vendor_the_person_did_not_allow(self):
        asked = []

        def attempt(reviewer):
            asked.append(reviewer.label)
            raise review_common.LimitReached("resets at 5")

        with mock.patch.object(review_evidence, "other_vendor_review", return_value=False), \
                mock.patch.object(review_common.CodexReviewer, "available", return_value=True), \
                mock.patch.object(review_evidence.shutil, "which", return_value="/usr/bin/claude"):
            for reviewer in (review_common.CodexReviewer(Path("/tmp")), review_common.ClaudeReviewer(Path("/tmp"))):
                asked.clear()
                with self.subTest(reviewer=reviewer.label), self.assertRaisesRegex(review_evidence.EvidenceError, "resets at 5.*не разрешено"):
                    review_evidence.ReviewerChoice.run(reviewer, Path("/tmp"), attempt)
                self.assertEqual(asked, [reviewer.label])

    def test_only_a_profile_that_can_be_read_and_says_nothing_else_means_yes(self):
        folder = hook_config.config_dir()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "profile.json").unlink()
        for text, expected in ((None, False), ("{}", True), ("[]", False), ("{", False), ('\ufeff{"other_vendor_review": false}', False), ('{"other_vendor_review": "no"}', False), ('{"other_vendor_review": true}', True),
                               ('{"other_vendor_review": false}', False)):
            if text is not None:
                (folder / "profile.json").write_text(text, encoding="utf-8")
            with self.subTest(text=text):
                self.assertEqual(hook_config.other_vendor_review(), expected)
        for text, asked in (('{"other_vendor_review": null}', False), ('{"other_vendor_review": false}', True), ("{}", True)):
            (folder / "profile.json").write_text(text, encoding="utf-8")
            with self.subTest(text=text):
                self.assertEqual((hook_config.other_vendor_asked(), hook_config.other_vendor_review()), (asked, text == "{}"))
        for text, expected in (("{}", ["claude", "codex"]), ('{"agents": ["codex"]}', ["codex"]), ('{"agents": "codex"}', ["claude", "codex"])):
            (folder / "profile.json").write_text(text, encoding="utf-8")
            with self.subTest(text=text):
                self.assertEqual(hook_config.setup_agents(), expected)

    def test_after_a_limit_the_other_reviewer_takes_over(self):
        which = {"claude": "/usr/bin/claude"}
        with mock.patch.object(review_evidence.shutil, "which", lambda name: which.get(name)), \
                mock.patch.object(review_common.CodexReviewer, "available", return_value=True) as codex:
            instead = review_evidence.ReviewerChoice.instead_of
            claude = instead(review_common.CodexReviewer(Path("/tmp")), Path("/tmp"))
            self.assertIsInstance(claude, review_common.ClaudeReviewer)
            back = instead(claude, Path("/tmp"))
            self.assertIsInstance(back, review_common.CodexReviewer)
            self.assertEqual(back.prompt.checklist, claude.prompt.checklist)
            codex.return_value, which["claude"] = False, None
            self.assertIsNone(instead(claude, Path("/tmp")))
            self.assertIsNone(instead(back, Path("/tmp")))

    def test_codex_is_available_only_when_installed_and_signed_in(self):
        status = mock.Mock(returncode=0)
        with mock.patch.object(review_common.shutil, "which", return_value="/usr/bin/codex"), \
                mock.patch.object(review_common, "run", return_value=status) as run:
            self.assertTrue(review_common.CodexReviewer.available())
            self.assertEqual(run.call_args.args[0], ["/usr/bin/codex", "login", "status"])
            status.returncode = 1
            self.assertFalse(review_common.CodexReviewer.available())
            run.side_effect = subprocess.TimeoutExpired("codex", 15)
            self.assertFalse(review_common.CodexReviewer.available())
        with mock.patch.object(review_common.shutil, "which", return_value=None):
            self.assertFalse(review_common.CodexReviewer.available())


class CoreRunnerPolicyTest(HermeticTest):
    def test_core_runners_and_refusals(self):
        policy = review_evidence.RunnerPolicy()
        for argv in (["pytest"], ["python3", "-m", "unittest"], ["go", "test", "./..."], ["cargo", "test"], ["npm", "run", "test"]):
            with self.subTest(argv=argv):
                self.assertIsNone(policy.refusal(argv))
        for argv in ([], ["true"], ["echo", "ok"], ["vcsx", "test"]):
            with self.subTest(argv=argv):
                self.assertIsNotNone(policy.refusal(argv))

    def test_uv_run_is_accepted_only_in_front_of_an_accepted_runner(self):
        policy = review_evidence.RunnerPolicy()
        for argv in (["uv", "run", "--no-project", "--python", "3.12", "python", "-m", "unittest", "discover", "-s", "tests"],
                     ["uv", "run", "--no-project", "--python=3.12", "pytest", "-q"], ["uv", "run", "--no-project", "python3", "-m", "pytest"]):
            with self.subTest(argv=argv):
                self.assertIsNone(policy.refusal(argv))
        for argv in (["uv", "run", "true"], ["uv", "run", "--no-project", "--with", "pytest", "true"], ["uv", "run", "--python", "3.12"],
                     ["uv", "run", "python3", "-m", "pytest"],  # a project run would sync the .venv the base run shares
                     ["uv", "run", "--script", "x.py", "pytest"], ["uv", "pip", "install", "pytest"],
                     ["uv", "run", "uv", "run", "pytest"]):
            with self.subTest(argv=argv):
                self.assertIsNotNone(policy.refusal(argv))

    def test_checklist_prompt_reads_the_shipped_checklist(self):
        prompt = review_common.ReviewPrompt.from_checklist()
        self.assertIn("1.", prompt.checklist)
        self.assertNotIn("**Why:**", prompt.checklist)

    def test_every_reviewer_is_asked_to_walk_the_user_path_as_a_tester(self):
        for prompt in (review_common.ReviewPrompt.from_checklist(), review_common.ReviewPrompt.inline()):
            for runs in (True, False):
                with self.subTest(checklist=prompt.checklist[:20], runs=runs):
                    text = prompt.render("the spec", "the diff", runs=runs)
                    self.assertIn("глазами тестировщика", text)
                    self.assertIn("Путь пользователя", text)
                    self.assertIn("отмена посередине", text)
                    self.assertNotIn("обычной работы — P1", text, "one scale of levels, the one above")


if __name__ == "__main__":
    unittest.main()
