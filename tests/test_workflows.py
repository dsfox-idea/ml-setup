"""The saved workflows ml-review and ml-publish: scripts that parse, installed with the setup in every mode, run on request
only (rule NAT-4 publishes without them)."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_installer import REPOSITORY, InstallerBase  # noqa: E402
from test_support import HermeticTest  # noqa: E402

from ml_setup.layers import Layer, LayerStack, Renderer  # noqa: E402
from ml_setup.oslayout import OsLayout  # noqa: E402
from ml_setup.profile import Profile  # noqa: E402

WORKFLOWS = REPOSITORY / "layers" / "core" / "workflows"
NAMES = ("ml-review", "ml-publish")
# A workflow script is the meta literal and a body that runs inside an async function with these globals.
CHECK = """
const fs = require('fs');
const text = fs.readFileSync(process.argv[1], 'utf8');
const match = text.match(/^export const meta = (\\{[\\s\\S]*?\\n\\})\\n/);
if (!match) { console.log(JSON.stringify({error: 'no meta literal at the start'})); process.exit(0); }
const meta = Function('"use strict"; return (' + match[1] + ')')();
const body = text.slice(match[0].length);
const AsyncFunction = (async () => {}).constructor;
new AsyncFunction('agent', 'parallel', 'pipeline', 'phase', 'log', 'workflow', 'args', 'budget', body);
console.log(JSON.stringify({meta}));
"""


@unittest.skipUnless(shutil.which("node"), "node checks the scripts")
class WorkflowScriptTest(HermeticTest):
    real_programs = ("node",)

    def test_each_script_parses_and_names_itself(self):
        for name in NAMES:
            with self.subTest(name=name):
                result = subprocess.run(["node", "-e", CHECK, str(WORKFLOWS / f"{name}.js")], capture_output=True,
                                        text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                meta = json.loads(result.stdout)["meta"]
                self.assertEqual(meta["name"], name)
                self.assertTrue(meta["description"])
                self.assertTrue(all(phase["title"] for phase in meta.get("phases", [])))

    def test_the_review_command_runs_where_the_setup_put_it(self):
        """The paths are written into the script: quotes around them must not end its strings."""
        stack = LayerStack([Layer.load(REPOSITORY / "layers" / "core")], "en")
        renderer = stack.renderer(Profile(agents=["claude"], name="Ann", other_vendor_review=True).template_vars(), {})
        spaced = str(self.test_home / "Ann's folder")
        for system, home, environment, expected in (
                ("win32", Path("C:/Users/O'Brien"), {}, '"C:/Users/O\'Brien/.claude/hooks/codex_review.py"'),
                ("linux", self.test_home, {"CLAUDE_CONFIG_DIR": spaced}, shlex.quote(f"{Path(spaced).as_posix()}/hooks/codex_review.py"))):
            with self.subTest(system=system), mock.patch.dict(os.environ, environment):
                files = stack.files(OsLayout(home, system), renderer)
                text = next(data for path, data in files.items() if path.name == "ml-review.js").decode("utf-8")
                self.assertIn(f"{expected} --base ${{scope.base}}", text)
                script = self.test_home / f"{system}.js"
                script.write_text(text, encoding="utf-8", newline="\n")
                result = subprocess.run(["node", "-e", CHECK, str(script)], capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_phases_in_meta_are_the_phases_the_script_starts(self):
        for name in NAMES:
            text = (WORKFLOWS / f"{name}.js").read_text(encoding="utf-8")
            with self.subTest(name=name):
                declared = re.findall(r"\{ title: '([^']+)'", text.split("\n}\n", 1)[0])
                started = re.findall(r"phase\('([^']+)'\)", text)
                self.assertEqual(declared, started)

    def test_publish_reviews_with_ml_review_and_never_merges(self):
        text = (WORKFLOWS / "ml-publish.js").read_text(encoding="utf-8")
        self.assertIn("workflow('ml-review'", text)
        self.assertIn("Do not merge the PR", text)
        self.assertNotIn("gh pr merge", text)

# Runs a workflow script under node with fake globals: `answer(prompt, options)` plays every agent, `review` plays the
# nested ml-review. Prints the script's result as JSON.
RUN = """
const fs = require('fs');
const [file, answerSource, reviewSource, argsJson] = process.argv.slice(1);
const text = fs.readFileSync(file, 'utf8').replace(/^export const meta = \\{[\\s\\S]*?\\n\\}\\n/, '');
const answer = eval('(' + answerSource + ')');
const review = eval('(' + reviewSource + ')');
const prompts = [];
const agent = async (prompt, options) => { prompts.push(prompt); return answer(prompt, options || {}); };
const parallel = thunks => Promise.all(thunks.map(thunk => thunk().catch(() => null)));
const pipeline = (items, ...stages) => Promise.all(items.map(async (item, index) => {
  let value = item; for (const stage of stages) value = await stage(value, item, index); return value; }));
const AsyncFunction = (async () => {}).constructor;
const run = new AsyncFunction('agent', 'parallel', 'pipeline', 'phase', 'log', 'workflow', 'args', 'budget', text);
run(agent, parallel, pipeline, () => {}, () => {}, async () => review, JSON.parse(argsJson), {})
  .then(result => console.log(JSON.stringify({result, prompts})));
"""
SCOPE = "{base: 'abc', files: ['a.py'], summary: 'edit'}"


@unittest.skipUnless(shutil.which("node"), "node runs the scripts")
class WorkflowBehaviourTest(HermeticTest):
    real_programs = ("node",)

    def run_script(self, name: str, answer: str, review: str = "null", args: dict | None = None) -> dict:
        result = subprocess.run(["node", "-e", RUN, str(WORKFLOWS / f"{name}.js"), answer, review, json.dumps(args or {})],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_the_other_vendor_reviews_only_where_the_person_allowed_it(self):
        with tempfile.TemporaryDirectory() as folder:
            for value, expected in (("yes", 1), ("", 0)):
                text = Renderer({"other_vendor_review": value}, {}).render((WORKFLOWS / "ml-review.js").read_text(encoding="utf-8"), "ml-review")
                Path(folder, "ml-review.js").write_text(text, encoding="utf-8", newline="\n")
                with self.subTest(value=value), mock.patch.object(sys.modules[__name__], "WORKFLOWS", Path(folder)):
                    ran = self.run_script("ml-review", f"(p, o) => o.phase === 'Scope' ? {SCOPE} : {{findings: []}}")
                    asked = [prompt for prompt in ran["prompts"] if "codex" in prompt]
                    self.assertEqual(len(asked), expected)
                    self.assertFalse([prompt for prompt in asked if "codex exec" in prompt], "it would obey the reviewed code (#712)")
                    self.assertEqual([prompt.count("python3 ~/.claude/hooks/codex_review.py --base abc -o ") for prompt in asked], [1] * expected)
                    self.assertTrue(ran["result"]["complete"])

    def test_a_reviewer_that_does_not_answer_leaves_the_review_incomplete(self):
        answer = f"(p, o) => o.phase === 'Scope' ? {SCOPE} : o.label === 'review:security' ? null : {{findings: []}}"
        self.assertFalse(self.run_script("ml-review", answer)["result"]["complete"])
        complete = f"(p, o) => o.phase === 'Scope' ? {SCOPE} : {{findings: []}}"
        self.assertTrue(self.run_script("ml-review", complete)["result"]["complete"])

    def test_a_codex_that_made_no_whole_review_leaves_it_incomplete_and_keeps_its_findings(self):
        answer = (f"(p, o) => o.phase === 'Scope' ? {SCOPE} : o.label === 'review:codex' ? {{failed: 'out of time', findings: "
                  "[{priority: 'P1', file: 'a.py', line: 1, title: 'lost data', body: 'x'}]} : o.phase === 'Review' ? {findings: []} : "
                  "{refuted: false, reason: 'read'}")
        result = self.run_script("ml-review", answer)["result"]
        self.assertFalse(result["complete"])
        self.assertEqual([finding["title"] for finding in result["findings"]], ["lost data"])
        self.assertIn("out of time", result["note"])

    def test_a_codex_that_cannot_review_now_is_done_without_and_named(self):
        answer = (f"(p, o) => o.phase === 'Scope' ? {SCOPE} : o.label === 'review:codex' ? {{absent: 'out of its limit', findings: []}} : "
                  "{findings: []}")
        result = self.run_script("ml-review", answer)["result"]
        self.assertEqual((result["complete"], result["note"]), (True, "no whole review by Codex: out of its limit"))

    def test_findings_on_neighbouring_lines_are_checked_apart(self):
        answer = (f"(p, o) => o.phase === 'Scope' ? {SCOPE} : o.phase === 'Review' ? (o.label === 'review:correctness' ? "
                  "{findings: [{priority: 'P1', file: 'a.py', line: 10, title: 'false alarm', body: 'x'}, "
                  "{priority: 'P1', file: 'a.py', line: 11, title: 'lost data', body: 'y'}]} : {findings: []}) : "
                  "{refuted: p.includes('false alarm'), reason: 'checked'}")
        titles = [finding["title"] for finding in self.run_script("ml-review", answer)["result"]["findings"]]
        self.assertEqual(titles, ["lost data"])

    def review_twice(self, groups: str, other_file: str = "a.py", refuted: str = "[]") -> dict:
        """ml-review where two reviewers report a loss in a.py and one of them another defect on the next line."""
        answer = (f"(p, o) => o.phase === 'Scope' ? {SCOPE} : o.phase === 'Merge' ? {groups} : o.phase !== 'Review' ? "
                  f"{{refuted: p.includes('Report 2') ? {refuted} : false, reason: 'read'}} : o.label === 'review:correctness' ? "
                  "{findings: [{priority: 'P2', file: 'a.py', line: 10, title: 'loss', body: 'first text', proof: 'ran it'}, "
                  "{priority: 'P2', file: 'a.py', line: 11, title: 'leak', body: 'other defect'}]} : "
                  f"o.label === 'review:codex' ? {{findings: [{{priority: 'P1', file: '{other_file}', line: 12, "
                  "title: 'data lost', body: 'second text'}]} : {findings: []}")
        ran = self.run_script("ml-review", answer)
        return {**ran["result"], "skeptics": [prompt for prompt in ran["prompts"] if prompt.startswith("Skeptic")]}

    def test_the_same_defect_from_two_reviewers_is_checked_and_reported_once(self):
        for other_file in ("a.py", "./a.py", "/home/x/repo/a.py"):
            with self.subTest(other_file=other_file):
                result = self.review_twice("{groups: [[0, 2]]}", other_file)
                self.assertEqual([(finding["priority"], finding["title"]) for finding in result["findings"]],
                                 [("P1", "data lost"), ("P2", "leak")])
                self.assertEqual(len(result["skeptics"]), 6)
                self.assertTrue(result["complete"])
                for text in ("first text", "second text"):
                    self.assertIn(text, result["findings"][0]["body"])
                self.assertEqual(result["findings"][0]["proof"], "ran it")
                self.assertNotIn("reviewer", result["findings"][0])
                self.assertEqual(result["findings"][0]["also"], [{"line": 10, "title": "loss"}])
                self.assertNotIn("also", result["findings"][1])

    def test_a_refuted_report_of_a_joined_finding_leaves_it(self):
        result = self.review_twice("{groups: [[0, 2]]}", refuted="[2]")
        self.assertEqual([(finding["priority"], finding["title"], finding["body"]) for finding in result["findings"]],
                         [("P2", "loss", "first text"), ("P2", "leak", "other defect")])
        self.assertEqual([(finding["title"], finding["reasons"]) for finding in result["dropped"]], [("data lost", ["read"] * 3)])
        self.assertEqual((result["refuted"], result["complete"]), (1, True))
        result = self.review_twice("{groups: [[0, 2]]}", refuted="[1, 2]")
        self.assertEqual([finding["title"] for finding in result["findings"]], ["leak"])

    def test_findings_stay_apart_when_the_groups_are_missing_or_wrong(self):
        for groups in ("null", "Promise.reject(new Error('limit'))", "{groups: []}", "{groups: [[0, 1]]}", "{groups: [[0, 9]]}",
                       "{groups: [[2]]}", "{groups: [[0, 0]]}"):
            with self.subTest(groups=groups):
                result = self.review_twice(groups)
                self.assertEqual(len(result["findings"]), 3)
                self.assertTrue(result["complete"])
        self.assertEqual(len(self.review_twice("{groups: [[0, 2], [1, 2]]}")["findings"]), 2, "a finding is joined once")
        self.assertEqual(len(self.review_twice("{groups: [[0, 2]]}", other_file="b.py")["findings"]), 3)
        for other_file in ("src/a.py", "./src/a.py"):
            result = self.review_twice("{groups: [[0, 2]]}", other_file)
            self.assertEqual(result["findings"][0]["file"], "src/a.py", "another file than a.py")
            self.assertEqual(len(result["findings"]), 3)

    def test_a_skeptic_refutes_only_with_evidence_and_keeps_what_it_cannot_settle(self):
        """Refuting when unsure dropped real defects: recall 38% against 54% on the 2026-12-22 review_eval."""
        text = (WORKFLOWS / "ml-review.js").read_text(encoding="utf-8")
        self.assertIn("refuted=true only with evidence against it", text)
        self.assertIn("cannot settle it either way, ' +\n  'answer refuted=false", text)
        self.assertNotIn("Default to refuted=true", text)

    def test_refuted_findings_come_back_as_dropped_with_the_skeptics_reasons(self):
        answer = (f"(p, o) => o.phase === 'Scope' ? {SCOPE} : o.phase === 'Review' ? (o.label === 'review:correctness' ? "
                  "{findings: [{priority: 'P1', file: 'a.py', line: 10, title: 'false alarm', body: 'x'}, "
                  "{priority: 'P1', file: 'a.py', line: 11, title: 'lost data', body: 'y'}]} : {findings: []}) : "
                  "{refuted: p.includes('false alarm'), reason: 'read a.py'}")
        result = self.run_script("ml-review", answer)["result"]
        self.assertEqual([finding["title"] for finding in result["dropped"]], ["false alarm"])
        self.assertEqual(result["dropped"][0]["reasons"], ["read a.py"] * 3)
        self.assertNotIn("reasons", result["findings"][0])
        self.assertEqual(result["refuted"], 1)

    def test_a_skeptic_that_does_not_answer_leaves_the_review_incomplete(self):
        answer = (f"(p, o) => o.phase === 'Scope' ? {SCOPE} : o.phase === 'Review' ? (o.label === 'review:correctness' ? "
                  "{findings: [{priority: 'P1', file: 'a.py', line: 1, title: 'loss', body: 'x'}]} : {findings: []}) : "
                  "(p.includes('Skeptic 3') ? null : {refuted: true, reason: 'no'})")
        self.assertFalse(self.run_script("ml-review", answer)["result"]["complete"])

    PUBLISH_ARGS = {"tests": ["make test"], "title": "T", "description": "/tmp/d.md"}
    HEAD = "{branch: 'feature', commit: 'c0ffee', clean: true}"

    def publish_answer(self, caught: str = "caught: true, test: 'test_new'") -> str:
        return (f"(p, o) => o.phase === 'Scope' ? {self.HEAD} : o.phase === 'Tests' ? "
                f"{{passed: true, applies: true, output: 'ok', {caught}}} : {{url: 'https://x/pull/1', host: 'github.com'}}")

    def test_publish_stops_when_the_review_did_not_finish(self):
        result = self.run_script("ml-publish", self.publish_answer(), "{complete: false, findings: []}", self.PUBLISH_ARGS)
        self.assertFalse(result["result"]["published"])
        self.assertIn("did not finish", result["result"]["stop"])

    def test_publish_pushes_the_reviewed_commit_and_updates_an_open_pr(self):
        review = "{complete: true, findings: [{priority: 'P2', file: 'a.py', line: 3, title: 'nicety', body: 'z'}]}"
        result = self.run_script("ml-publish", self.publish_answer(), review, self.PUBLISH_ARGS)
        self.assertTrue(result["result"]["published"])
        push = result["prompts"][-1]
        self.assertIn("git push origin c0ffee:refs/heads/feature", push)
        # -u with a commit sets no upstream, and `git branch --set-upstream-to` wants a ref a single-branch clone lacks.
        self.assertIn("git config branch.feature.merge refs/heads/feature", push)
        self.assertIn("gh pr list --head feature --base main --state open", push, "a PR into another branch stays")
        self.assertIn("headRepositoryOwner", push, "the person's fork is theirs; another fork's branch of that name is not")
        self.assertIn("HEAD is still c0ffee", push)
        self.assertIn("gh pr edit", push)
        self.assertIn("- P2 a.py:3 nicety", push)

    def test_publish_on_another_hosting_leaves_the_request_to_the_person(self):
        review = "{complete: true, findings: []}"
        answer = self.publish_answer().replace("{url: 'https://x/pull/1', host: 'github.com'}", "{url: '', host: 'gitlab.example', manual: true, body: '/tmp/body.md'}")
        ran = self.run_script("ml-publish", answer, review, self.PUBLISH_ARGS)
        self.assertTrue(ran["result"]["published"], "the branch is out, whether or not the server sent a link")
        self.assertIn("/tmp/body.md", ran["result"]["next"])
        self.assertIn("use no gh", ran["prompts"][-1])
        for answer in ("{url: '', host: 'github.com'}", "{url: '', host: 'github.com', manual: true}",
                       "{url: '', host: 'ssh.github.com', manual: true}", "{url: '', host: ' ', manual: true}",
                       "{url: 'https://x', host: 'gitlab.example', manual: true, error: 'the push failed'}"):
            failed = self.publish_answer().replace("{url: 'https://x/pull/1', host: 'github.com'}", answer)
            self.assertFalse(self.run_script("ml-publish", failed, review, self.PUBLISH_ARGS)["result"]["published"])

    def test_publish_lists_every_report_of_a_joined_finding(self):
        review = ("{complete: true, findings: [{priority: 'P2', file: 'a.py', line: 10, title: 'lost write', body: 'x', "
                  "also: [{line: 80, title: 'leaked handle'}]}]}")
        prompts = self.run_script("ml-publish", self.publish_answer(), review, self.PUBLISH_ARGS)["prompts"]
        self.assertIn("- P2 a.py:10 lost write; also line 80: leaked handle\n", "\n".join(prompts))

    def test_publish_refuses_a_dirty_copy_or_the_main_branch(self):
        for head, reason in (("{branch: 'feature', commit: 'c', clean: false}", "has changes"),
                             ("{branch: 'main', commit: 'c', clean: true}", "HEAD is on main"),
                             ("{branch: '', commit: 'c', clean: true}", "on no branch"),
                             ("{branch: 'HEAD', commit: 'c', clean: true}", "on no branch")):
            with self.subTest(head=head):
                answer = self.publish_answer().replace(self.HEAD, head)
                ran = self.run_script("ml-publish", answer, "{complete: true, findings: []}", self.PUBLISH_ARGS)
                self.assertFalse(ran["result"]["published"])
                self.assertIn(reason, ran["result"]["stop"])
                self.assertEqual(len(ran["prompts"]), 1, "nothing runs after the scope")

    def test_publish_wants_the_name_of_the_branchs_test_that_fails_on_the_base(self):
        """A test that was red on the main branch already proves nothing about the change."""
        for caught in ("caught: false, test: ''", "caught: true, test: ''"):
            with self.subTest(caught=caught):
                ran = self.run_script("ml-publish", self.publish_answer(caught), "{complete: true, findings: []}", self.PUBLISH_ARGS)
                self.assertIn("no test fails on the main branch", ran["result"].get("stop", ""))
        self.assertIn("a test this branch changes or adds", "\n".join(ran["prompts"]))

    def test_a_branch_without_a_common_base_is_not_reviewed_and_not_published(self):
        """An empty diff there is no proof that nothing changed."""
        for scope in ("{base: '', files: [], summary: 'shallow clone'}", "{base: ' ', files: ['a.py'], summary: 'shallow clone'}"):
            with self.subTest(scope=scope):
                review = self.run_script("ml-review", f"(p, o) => o.phase === 'Scope' ? {scope} : {{findings: []}}")["result"]
                self.assertFalse(review["complete"])
                self.assertIn("shallow clone", review["note"])
                ran = self.run_script("ml-publish", self.publish_answer(), json.dumps(review), self.PUBLISH_ARGS)["result"]
                self.assertFalse(ran["published"])
                self.assertIn("no common base", ran["stop"])

    def test_a_review_that_ends_early_returns_every_field_it_promises(self):
        for scope in ("null", "{base: '', files: [], summary: ''}", "{base: 'abc', files: [], summary: ''}"):
            with self.subTest(scope=scope):
                review = self.run_script("ml-review", f"() => ({scope})")["result"]
                self.assertEqual((review["findings"], review["refuted"], review["dropped"]), ([], 0, []))


class WorkflowInstallTest(InstallerBase):
    def setUp(self):
        super().setUp()
        self.classic = self.profile(["claude"], workplace=False)
        self.native = dataclasses.replace(self.classic, mode="native")

    def allowed(self) -> list[str]:
        return self.settings().get("permissions", {}).get("allow", [])

    def test_the_workflows_are_installed_in_both_modes_and_allowed_in_none(self):
        """Tools to run on request: native publishes without them (the publish-pr bench of 2026-12-22: the same PRs
        at a quarter of the cost)."""
        self.install(self.classic)
        for name in NAMES:
            self.assertEqual(self.read(f".claude/workflows/{name}.js"),
                             Renderer({"other_vendor_review": "yes"}, {}).render((WORKFLOWS / f"{name}.js").read_text(encoding="utf-8"), name))
        self.assertFalse([rule for rule in self.allowed() if rule.startswith("Workflow(")])
        self.install(self.native)
        for name in NAMES:
            self.assertTrue((self.home / f".claude/workflows/{name}.js").is_file())
        self.assertFalse([rule for rule in self.allowed() if rule.startswith("Workflow(")])
        self.install(self.classic)
        self.assertFalse([rule for rule in self.allowed() if rule.startswith("Workflow(")])

    def test_nat_4_publishes_without_the_workflows_in_both_languages(self):
        for name in ("mode-native.md", "mode-native.en.md"):
            rule = next(line for line in (REPOSITORY / "layers" / "core" / "rules" / name).read_text(encoding="utf-8")
                        .splitlines() if line.startswith("NAT-4."))
            with self.subTest(file=name):
                self.assertNotIn("ml-publish", rule)
                self.assertNotIn("ml-review", rule)
                self.assertIn("codex_review.py", rule)


if __name__ == "__main__":
    unittest.main()
