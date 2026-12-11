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
from test_support import HermeticTest  # noqa: E402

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
        self.assertIn("--json", calls["command"])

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
                    {"priority": "P2", "file": "a", "line": 1, "title": "t", "body": "b",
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
            self.assertIsInstance(review_evidence.ReviewerChoice.make(Path("/tmp")), review_common.CodexReviewer)
            repository = mock.Mock(root=Path("/tmp/repo"), adapter=mock.Mock())
            panel = review_evidence.ReviewerChoice.make(Path("/tmp"), repository, "abc")
            self.assertIsInstance(panel, review_common.SpecialistPanel)
            self.assertEqual(panel.diff_base, "abc")
            codex.return_value = False
            claude = review_evidence.ReviewerChoice.make(Path("/tmp"), repository, "abc")
            self.assertIsInstance(claude, review_common.ClaudeReviewer)
            self.assertIn("специалисты работают только в Codex", " ".join(claude.warnings))
            which["claude"] = None
            with self.assertRaises(review_evidence.EvidenceError):
                review_evidence.ReviewerChoice.make(Path("/tmp"))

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


class SpecialistPanelTest(HermeticTest):
    """The specialists of one round: each its own lens and place, their findings joined."""

    def setUp(self):
        self.prompts: dict[str, str] = {}
        self.places: dict[str, tuple] = {}
        self.carried: dict[str, list] = {}
        self.answers: dict[str, dict] = {}
        self.failing: set[str] = set()
        test = self

        def review_and_prove(reviewer, description, patch, cwd, scratch=None, deadline=None, no_runs="", carried=()):
            name = test.lens_of(reviewer.prompt.checklist)
            test.prompts[name], test.places[name], test.carried[name] = reviewer.prompt.checklist, (cwd, scratch), list(carried)
            if name in test.failing:
                raise RuntimeError(f"{name} failed")
            reviewer.skills_read = [f"{skill}/SKILL.md" for skill in test.read.get(name, [])]
            return test.answers.get(name, {"completed": True, "summary": f"{name} ok", "findings": []})

        self.read = {"current": ["code-review-skill"], "infra": ["openhands-code-review"], "security": ["differential-review", "fp-check"]}
        for specialist in review_common.SPECIALISTS:  # installed, as ml-setup installs them
            for name in specialist.skills:
                Path(specialist.skill_file(name)).parent.mkdir(parents=True, exist_ok=True)
                Path(specialist.skill_file(name)).write_text("---\nname: x\n---\n")
        patcher = mock.patch.object(review_common.CodexReviewer, "review_and_prove", review_and_prove)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def lens_of(text: str) -> str:
        return "infra" if "совместимость" in text else "security" if "безопасность" in text else "current"

    def finding(self, title: str, file: str = "a.py", priority: str = "P2") -> dict:
        return {"priority": priority, "file": file, "line": 1, "title": title, "body": "b", "confirmed": True}

    def panel(self, scan=("report of cs", "")):
        sandbox = mock.MagicMock()
        sandbox.return_value.__enter__.side_effect = lambda *_: Path(f"/tmp/worktree-{len(sandbox.mock_calls)}")
        sandbox.return_value.scratch = None
        sandbox.return_value.worktree = Path("/tmp/worktree-root")
        self.sandbox = sandbox
        self.scan = mock.Mock(return_value=scan)
        real = review_common.run
        self.git_asked = []

        def run(args, cwd, timeout=300):  # the round's copy is at commit c0ffee
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                self.git_asked.append(cwd)
                return subprocess.CompletedProcess(args, 0, "c0ffee\n", "")
            return real(args, cwd, timeout)

        stack = [mock.patch.object(review_common, "ReviewSandbox", sandbox),
                 mock.patch.object(review_common.SecurityScan, "run", self.scan),
                 mock.patch.object(review_common, "run", run)]
        for patcher in stack:
            patcher.start()
            self.addCleanup(patcher.stop)
        return review_common.SpecialistPanel(Path("/tmp/repo"), Path("/tmp/repo"), mock.Mock(), "base-sha")

    def test_a_specialist_whose_skills_are_missing_is_not_told_to_apply_them(self):
        # Told to apply a missing skill, a reviewer stops short and the whole round fails.
        Path(review_common.Specialist.skill_file("fp-check")).unlink()
        panel = self.panel()
        panel.review_and_prove("req", "diff", Path("/tmp/outer"), None)
        self.assertNotIn("differential-review", self.prompts["security"])
        self.assertIn("безопасность", self.prompts["security"])
        self.assertIn(review_common.Specialist.skill_file("blast-radius"), self.prompts["infra"])
        self.assertTrue(any(warning.startswith("security: ") and "fp-check" in warning and "не установлены" in warning
                            for warning in panel.warnings), panel.warnings)
        self.assertFalse(any("не установлены" in warning for warning in panel.warnings if not warning.startswith("security")))

    def test_each_specialist_reviews_through_its_own_lens_in_its_own_worktree(self):
        self.answers = {"current": {"completed": True, "summary": "c", "findings": [self.finding("one")]},
                        "infra": {"completed": True, "summary": "i", "findings": [self.finding("two"), self.finding("one")]},
                        "security": {"completed": True, "summary": "s", "findings": [self.finding("three", "b.py")]}}
        panel = self.panel()
        answer = panel.review_and_prove("req", "diff", Path("/tmp/outer"), None, carried=[
            {**self.finding("old"), "_number": 1, "specialist": "security"}, {**self.finding("older"), "_number": 2}])
        self.assertIn("Проверь каждый класс ошибок", self.prompts["current"])
        self.assertIn(review_common.Specialist.skill_file("blast-radius"), self.prompts["infra"])
        self.assertIn(review_common.Specialist.skill_file("fp-check"), self.prompts["security"])
        self.assertIn("report of cs", self.prompts["security"])
        self.assertNotIn("report of cs", self.prompts["infra"] + self.prompts["current"])
        self.scan.assert_called_once()
        self.assertEqual(self.scan.call_args.args[1], "base-sha")
        # codex-security takes only a worktree's root as its diff target; the copy itself opens at the change.
        self.assertEqual(self.scan.call_args.args[0], Path("/tmp/worktree-root"))
        # The first specialist works in the round's own copy, the others each in a worktree of their own.
        self.assertEqual(self.places["current"], (Path("/tmp/outer"), None))
        self.assertEqual(self.sandbox.call_count, 2)
        # Every copy at the commit of the round's own copy, though the branch may move meanwhile.
        self.assertEqual([call.args[3] for call in self.sandbox.call_args_list], ["c0ffee", "c0ffee"])
        self.assertEqual(self.git_asked, [Path("/tmp/outer")])
        self.assertEqual(len({self.places[name][0] for name in ("infra", "security")}), 2)
        self.assertEqual([item["title"] for item in self.carried["security"]], ["old"])
        self.assertEqual([item["title"] for item in self.carried["current"]], ["older"], "an older receipt's blocker is the checklist's")
        self.assertEqual(self.carried["infra"], [])
        self.assertEqual([(item["title"], item["specialist"]) for item in answer["findings"]],
                         [("one", "current"), ("two", "infra"), ("one", "infra"), ("three", "security")])
        self.assertEqual([entry["name"] for entry in panel.specialists], ["current", "infra", "security"])
        self.assertEqual(panel.specialists[2]["skills_read"], ["differential-review/SKILL.md", "fp-check/SKILL.md"])
        self.assertEqual(panel.skills_read, ["code-review-skill/SKILL.md", "openhands-code-review/SKILL.md",
                                             "differential-review/SKILL.md", "fp-check/SKILL.md"])
        self.assertTrue(panel.label.startswith("Codex: current, infra, security ("))

    def test_a_working_copy_used_in_place_gives_each_specialist_a_scratch_folder_and_no_scan(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            panel = self.panel()
            panel.review_and_prove("req", "diff", Path("/tmp/arc"), Path(directory))
            self.assertEqual({self.places[name] for name in ("current", "infra", "security")},
                             {(Path("/tmp/arc"), Path(directory) / name) for name in ("current", "infra", "security")})
        self.sandbox.assert_not_called()
        self.scan.assert_not_called()
        self.assertIn("security: codex-security не запускался: рабочая копия не git", panel.warnings)
        self.assertEqual(self.git_asked, [], "no commit to pin in a working copy used in place")

    def test_a_failed_specialist_fails_the_review_and_a_missing_scan_is_a_warning(self):
        self.failing = {"infra"}
        with self.assertRaises(RuntimeError):
            self.panel().review_and_prove("req", "diff", Path("/tmp/outer"), None)
        self.failing = set()
        panel = self.panel(scan=("", "codex-security не установлен: безопасник работал без его отчета"))
        panel.review_and_prove("req", "diff", Path("/tmp/outer"), None)
        self.assertIn("security: codex-security не установлен: безопасник работал без его отчета", panel.warnings)
        self.assertNotIn("Отчет codex-security", self.prompts["security"])


    def test_a_failure_ends_the_programs_the_other_specialists_still_run(self):
        self.failing = {"infra"}
        with mock.patch.object(review_common.LEFTOVERS, "end_groups") as end, self.assertRaises(RuntimeError):
            self.panel().review_and_prove("req", "diff", Path("/tmp/outer"), None)
        end.assert_called_once()
        with mock.patch.object(review_common.LEFTOVERS, "end_groups") as end:
            self.failing = set()
            self.panel().review_and_prove("req", "diff", Path("/tmp/outer"), None)
        end.assert_not_called()

    def test_a_failure_stops_the_specialists_still_running_at_once(self):
        killed = review_common.threading.Event()
        real = review_common.CodexReviewer.review_and_prove

        def slow_current(reviewer, *args, **kwargs):
            if "Проверь каждый класс ошибок" in reviewer.prompt.checklist:
                killed.wait(10)  # its program runs until the panel kills it
            return real(reviewer, *args, **kwargs)

        self.failing = {"infra"}
        started = time.monotonic()
        with mock.patch.object(review_common.CodexReviewer, "review_and_prove", slow_current), \
                mock.patch.object(review_common.LEFTOVERS, "end_groups", side_effect=lambda deadline: killed.set()), \
                self.assertRaises(RuntimeError):
            self.panel().review_and_prove("req", "diff", Path("/tmp/outer"), None)
        self.assertLess(time.monotonic() - started, 5, "the panel waited for current before stopping it")

    def test_blockers_of_one_name_from_two_specialists_both_stay_when_one_is_reported_again(self):
        earlier = [{**self.finding("same", priority="P1"), "_number": 1, "specialist": "current"},
                   {**self.finding("same", priority="P1"), "line": 40, "_number": 2, "specialist": "infra"}]
        self.panel().review_and_prove("req", "diff", Path("/tmp/outer"), None, carried=earlier)
        findings = [{**self.finding("same", priority="P1"), "line": 70}]
        review_common.carry(findings, self.carried["current"], [])
        self.assertEqual(len(findings), 2, "the earlier blocker of current was taken for the one reported again")

    def test_a_joint_finding_goes_back_to_each_of_its_specialists(self):
        self.panel().review_and_prove("req", "diff", Path("/tmp/outer"), None, carried=[
            {**self.finding("joint", priority="P1"), "_number": 1, "specialist": "current+security"}])
        self.assertEqual({name: [item["title"] for item in items] for name, items in self.carried.items()},
                         {"current": ["joint"], "infra": [], "security": ["joint"]})

    def test_findings_are_not_merged_so_no_blocker_is_lost(self):
        # Two lenses rarely word one defect alike, and a merge that guessed wrong dropped blockers.
        unconfirmed = {**self.finding("same", priority="P1"), "confirmed": False}
        confirmed = {**self.finding("same", priority="P1"), "line": 40}
        self.answers = {"current": {"completed": True, "summary": "c", "findings": [unconfirmed, self.finding("twice"),
                                                                                  {**self.finding("twice"), "line": 9}]},
                        "security": {"completed": True, "summary": "s", "findings": [confirmed]}}
        answer = self.panel().review_and_prove("req", "diff", Path("/tmp/outer"), None)
        self.assertEqual([(item["title"], item["line"], item["specialist"], item["confirmed"]) for item in answer["findings"]],
                         [("same", 1, "current", False), ("twice", 1, "current", True), ("twice", 9, "current", True),
                          ("same", 40, "security", True)])

    def test_without_the_rounds_commit_no_specialist_starts(self):
        panel = self.panel()
        with mock.patch.object(review_common, "run", return_value=subprocess.CompletedProcess([], 128, "", "not a git repository")), \
                self.assertRaisesRegex(RuntimeError, "commit is unknown"):
            panel.review_and_prove("req", "diff", Path("/tmp/outer"), None)
        self.assertEqual(self.prompts, {})
        self.sandbox.assert_not_called()

    def test_a_stopped_round_starts_no_reviewer(self):
        panel = self.panel()
        panel.stopping = review_common.threading.Event()
        panel.stopping.set()
        security = next(item for item in review_common.SPECIALISTS if item.name == "security")
        scan = mock.Mock(**{"result.return_value": ("", "killed")})
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            panel._one(security, "req", "diff", (Path("/tmp/outer"), None), [], None, scan, True)
        self.assertNotIn("security", self.prompts)

    def test_the_round_keeps_at_most_three_minor_findings(self):
        self.answers = {name: {"completed": True, "summary": name,
                               "findings": [self.finding(f"{name} {index}", priority="P3") for index in range(3)]}
                        for name in ("current", "infra", "security")}
        answer = self.panel().review_and_prove("req", "diff", Path("/tmp/outer"), None)
        self.assertEqual(len(answer["findings"]), review_common.MAX_MINOR)

    def test_the_receipt_names_the_skills_given_and_the_missing_ones_for_every_specialist(self):
        for name in ("code-review-skill", "fp-check"):
            Path(review_common.Specialist.skill_file(name)).unlink()
        panel = self.panel()
        panel.review_and_prove("req", "diff", Path("/tmp/outer"), None)
        given = {entry["name"]: entry["skills"] for entry in panel.specialists}
        self.assertEqual(given, {"current": [], "infra": ["openhands-code-review", "blast-radius"], "security": []})
        self.assertTrue(any(warning.startswith("current: ") and "code-review-skill" in warning for warning in panel.warnings))


class SecurityScanTest(HermeticTest):
    def test_only_the_program_named_codex_security_runs(self):
        found = {"cs": "/tools/coursier/cs", "codex-security": "/tools/openai/codex-security"}
        with mock.patch.object(review_common.shutil, "which", side_effect=found.get):
            self.assertEqual(review_common.SecurityScan.program(), "/tools/openai/codex-security")
        with mock.patch.object(review_common.shutil, "which", side_effect={"cs": "/tools/coursier/cs"}.get):
            self.assertIsNone(review_common.SecurityScan.program())

    def test_output_in_another_encoding_is_a_warning(self):
        error = UnicodeDecodeError("ascii", b"\xd0", 0, 1, "ordinal not in range")
        with mock.patch.object(review_common.SecurityScan, "program", return_value="/bin/codex-security"), \
                mock.patch.object(review_common, "run_tree", side_effect=error):
            self.assertEqual(review_common.SecurityScan.run(Path("."), "b"),
                             ("", "codex-security не выполнился (UnicodeDecodeError): безопасник работал без его отчета"))

    def test_the_scan_report_or_why_there_is_none(self):
        with mock.patch.object(review_common.SecurityScan, "program", return_value=None):
            self.assertEqual(review_common.SecurityScan.run(Path("."), "b")[0], "")
        with mock.patch.object(review_common.SecurityScan, "program", return_value="/bin/cs"):
            for result, report, warned in ((mock.Mock(returncode=0, stdout="x" * 30_000, stderr=""), "x" * 20_000, False),
                                           (mock.Mock(returncode=2, stdout="", stderr="not signed in"), "", True)):
                with self.subTest(code=result.returncode), mock.patch.object(review_common, "run_tree", return_value=result) as run:
                    got, warning = review_common.SecurityScan.run(Path("/tmp/w"), "abc")
                    self.assertEqual((got, bool(warning)), (report, warned))
                    self.assertEqual(run.call_args.args[0], ["/bin/cs", "scan", ".", "--diff", "abc", "--json"])
            with mock.patch.object(review_common, "run_tree", side_effect=subprocess.TimeoutExpired(["cs"], 1)):
                self.assertIn("TimeoutExpired", review_common.SecurityScan.run(Path("."), "b")[1])


class CoreRunnerPolicyTest(HermeticTest):
    def test_core_runners_and_refusals(self):
        policy = review_evidence.RunnerPolicy()
        for argv in (["pytest"], ["python3", "-m", "unittest"], ["go", "test", "./..."], ["cargo", "test"], ["npm", "run", "test"]):
            with self.subTest(argv=argv):
                self.assertIsNone(policy.refusal(argv))
        for argv in ([], ["true"], ["echo", "ok"], ["vcsx", "test"]):
            with self.subTest(argv=argv):
                self.assertIsNotNone(policy.refusal(argv))

    def test_checklist_prompt_reads_the_shipped_checklist(self):
        prompt = review_common.ReviewPrompt.from_checklist()
        self.assertIn("1.", prompt.checklist)
        self.assertNotIn("**Why:**", prompt.checklist)


if __name__ == "__main__":
    unittest.main()
