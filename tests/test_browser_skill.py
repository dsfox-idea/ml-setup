"""The `browser` skill: which browser it drives, what it refuses, and what reaches AppleScript."""

from __future__ import annotations

import contextlib
import fnmatch
import io
import json
import plistlib
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPOSITORY / "layers" / "core" / "hooks"),
                str(REPOSITORY / "layers" / "core" / "skills" / "browser")]

import browser  # noqa: E402
from test_support import HermeticTest  # noqa: E402

CHROMIUM = {"CFBundleIdentifier": "org.example.Chromium", "OSAScriptingDefinition": "scripting.sdef"}


class FakeMac:
    """`ps` and `osascript` of a Mac with one Chromium browser: its tabs, and every call it got."""

    def __init__(self):
        self.tabs = {"7": ["https://mail.example/inbox", "Inbox"], "8": ["https://docs.example/a", "Docs"]}
        self.running: list[str] = []
        self.answers: list[str] = []  # what the next runs of page code return, "started" of each run aside
        self.scripts: list[list[str]] = []
        self.failure = ""
        self.name = ""  # window.name of the page in Safari's tab

    def run(self, command, **options):
        assert options.get("timeout"), command
        if command[0] == "ps":
            return self.done("".join(f"{100 + n} {path}\n" for n, path in enumerate(self.running)))
        assert command[0] == "osascript", command
        if command[1] == "-l":
            return self.done("SyntaxError: bad\n" if "((" in command[-1] else "\n")
        script, arguments = command[2], command[3:]
        self.scripts.append([script, *arguments])
        if self.failure:
            return subprocess.CompletedProcess(command, 1, "", self.failure)
        if "make new document" in script:
            self.tabs["5/1"] = [arguments[0], "New page"]
            return self.done("5/1\n")
        if "do JavaScript (item 2 of argv)" in script and arguments[1].startswith("window.name = "):
            self.name = json.loads(arguments[1].removeprefix("window.name = "))
            return self.done("\n")
        if 'do JavaScript "window.name"' in script and self.name != arguments[-1]:
            return subprocess.CompletedProcess(command, 1, "", "1:2: execution error: not our page (9002)")
        if "make new tab" in script:
            self.tabs["9"] = [arguments[0], "New page"]
            return self.done("9\n")
        if "recordMark\n" in script.split("tell application")[1]:
            return self.done("".join(browser.FIELD.join([tab, *page]) + browser.RECORD for tab, page in self.tabs.items()) + "\n")
        if arguments[0] not in self.tabs:
            return subprocess.CompletedProcess(command, 1, "", "1:2: execution error: no such tab (9001)")
        if "execute t javascript" in script or "do JavaScript (item 2 of argv)" in script:
            return self.done("started\n" if "'started'" in arguments[1] else self.answers.pop(0) + "\n")
        if "close t" in script:
            del self.tabs[arguments[0]]
            return self.done("closed\n")
        return self.done(browser.FIELD.join(["false", *self.tabs[arguments[0]]]) + "\n")

    @staticmethod
    def done(output):
        return subprocess.CompletedProcess([], 0, output, "")


class BrowserSkillTest(HermeticTest):
    def setUp(self):
        self.mac = FakeMac()
        self.applications = self.test_home / "Applications"
        for patch in (mock.patch.object(browser.subprocess, "run", self.mac.run),
                      mock.patch.object(browser.sys, "platform", "darwin"),
                      mock.patch.object(browser.time, "sleep"),
                      mock.patch.object(browser.Application, "folders", lambda: (self.applications,))):
            patch.start()
            self.addCleanup(patch.stop)
        self.install("Chromium", CHROMIUM, runs=True)
        self.configure("org.example.chromium")
        self.known("a.example")

    def known(self, *hosts: str) -> None:
        (browser.config_dir() / "browser-hosts").write_text("".join(f"{host}\n" for host in hosts), encoding="utf-8")

    def install(self, name: str, info: dict, runs: bool = False) -> Path:
        path = self.applications / f"{name}.app"
        (path / "Contents").mkdir(parents=True)
        (path / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
        if runs:
            self.mac.running.append(f"{path}/Contents/MacOS/{name}")
        return path

    def configure(self, bundle: str | None, **more) -> None:
        path = browser.config_dir() / "hooks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**({"browser": bundle} if bundle else {}), **more}), encoding="utf-8")

    def call(self, *arguments: str, code: str = "") -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), mock.patch.object(sys, "stdin", io.StringIO(code)):
            status = browser.main(list(arguments))
        return status, out.getvalue().strip()

    # Which browser

    def test_the_configured_browser_comes_before_the_default_one(self):
        self.install("Other", {**CHROMIUM, "CFBundleIdentifier": "org.example.other"}, runs=True)
        self.set_default("org.example.other")
        self.assertEqual(browser.Application.find().path.stem, "Chromium")
        self.configure(None)
        self.assertEqual(browser.Application.find().path.stem, "Other")

    def set_default(self, bundle: str) -> None:
        path = self.test_home / browser.Application.HANDLERS
        path.parent.mkdir(parents=True)
        path.write_bytes(plistlib.dumps({"LSHandlers": [{"LSHandlerURLScheme": "http", "LSHandlerRoleAll": "x"},
                                                        {"LSHandlerURLScheme": "https", "LSHandlerRoleAll": bundle}]}))

    def test_without_a_choice_on_record_the_default_browser_is_safari(self):
        self.configure(None)
        self.install("Safari", {"CFBundleIdentifier": "com.apple.Safari", "OSAScriptingDefinition": "Safari.sdef"})
        self.assertIs(browser.Application.find().dialect, browser.Safari)

    def test_of_two_copies_with_one_id_the_running_one_is_driven(self):
        self.mac.running.clear()
        self.assertEqual(browser.Application.find().path.stem, "Chromium")
        self.install("ChromiumDev", CHROMIUM, runs=True)
        self.assertEqual(browser.Application.find().path.stem, "ChromiumDev")

    def test_a_missing_or_unsupported_browser_is_named(self):
        self.configure("org.example.missing")
        self.assertEqual(self.call("open", "https://a.example"),
                         (1, f"browser: the browser org.example.missing is not installed in {self.applications}"))
        self.install("Fire", {"CFBundleIdentifier": "org.example.fire"})
        self.configure("org.example.fire")
        status, said = self.call("open", "https://a.example")
        self.assertEqual(status, 1)
        self.assertIn("Fire cannot be driven through AppleScript", said)

    def test_a_browser_that_is_not_running_is_started_only_by_open(self):
        self.mac.running.clear()
        for command in (("tabs", "docs.example"), ("text", "8"), ("js", "8"), ("close", "8")):
            status, said = self.call(*command, code="return 1")
            self.assertEqual(status, 1)
            self.assertIn("not running", said)
        self.assertEqual(self.mac.scripts, [])

    def test_two_running_copies_of_one_application_are_not_guessed_between(self):
        self.mac.running *= 2
        status, said = self.call("open", "https://a.example")
        self.assertEqual((status, self.mac.scripts), (1, []))
        self.assertIn("runs 2 times", said)

    def test_a_record_another_session_removes_is_no_crash(self):
        old = browser.OwnTabs(1)
        old.add("1", "mark")
        real = Path.stat

        def stat(path, **options):
            if path.name == "1-1":
                raise FileNotFoundError(path)
            return real(path, **options)
        with mock.patch.object(browser.Path, "stat", stat):
            browser.OwnTabs(1).add("2", "mark")
        self.assertEqual(old.mark("2"), "mark")

    def test_only_macos(self):
        with mock.patch.object(browser.sys, "platform", "linux"):
            status, said = self.call("open", "https://a.example")
        self.assertEqual((status, self.mac.scripts), (1, []))
        self.assertIn("only macOS", said)

    # Tabs

    def test_a_tab_is_opened_read_and_closed(self):
        self.assertEqual(self.call("open", "https://a.example/x"), (0, "tab 9\nhttps://a.example/x\nNew page"))
        page = {"url": "https://a.example/x", "title": "New page", "length": 11, "text": "Hello", "loading": False}
        menu = {**page, "length": 4, "text": "Menu", "loading": True}
        self.mac.answers = ["waiting", *(json.dumps({"value": look}) for look in (menu, menu, page, page))]
        self.assertEqual(self.call("text", "9", "--limit", "5"),
                         (0, "https://a.example/x\nNew page\n\nHello\n[5 of 11 characters; --limit shows more]"))
        self.mac.answers = [json.dumps({"value": menu})] * 2
        with mock.patch.object(browser, "SETTLE_SECONDS", -1):
            self.assertTrue(self.call("text", "9")[1].endswith("Menu\n[the page was still loading; read it again for the rest]"))
        self.mac.answers = []
        self.assertEqual(self.call("close", "9"), (0, "closed tab 9"))
        self.assertEqual(set(self.mac.tabs), {"7", "8"})

    def test_the_tab_the_person_looks_at_stays_in_front(self):
        self.call("open", "https://a.example")
        script = self.mac.scripts[0][0]
        self.assertLess(script.index("set shown to active tab index"), script.index("make new tab"))
        self.assertLess(script.index("make new tab"), script.index("set active tab index of target to shown"))

    def test_a_tab_the_person_closed_first_is_no_error(self):
        self.call("open", "https://a.example")
        del self.mac.tabs["9"]
        self.assertEqual(self.call("close", "9"), (0, "tab 9 was already closed"))
        self.assertEqual(self.call("close", "9")[0], 1)

    def test_the_persons_tab_is_never_closed(self):
        status, said = self.call("close", "7")
        self.assertEqual((status, self.mac.scripts), (1, []))
        self.assertIn("it is the person's", said)

    def test_a_tab_of_an_earlier_run_of_the_browser_is_not_ours(self):
        self.call("open", "https://a.example")
        self.mac.running.insert(0, "/sbin/other")  # the browser now has another process id
        self.assertEqual(self.call("close", "9")[0], 1)
        self.assertIn("9", self.mac.tabs)

    def test_tabs_are_listed_only_for_a_part_of_the_address(self):
        for part in ("", "a", "htt"):
            self.assertEqual(self.call("tabs", part)[0], 1, part)
        self.assertEqual(self.mac.scripts, [])
        self.assertEqual(self.call("tabs", "https"), (0, "no open tab has this in its address"))
        for part in ("DOCS.example", "https://docs.example/a"):
            self.assertEqual(self.call("tabs", part), (0, "tab 8  https://docs.example/a  Docs"))

    def test_a_part_that_many_addresses_have_lists_none(self):
        self.mac.tabs = {str(n): [f"https://private{n}.example/", "Private"] for n in range(11)}
        status, said = self.call("tabs", ".example")
        self.assertEqual(status, 1)
        self.assertIn("11 tabs", said)
        self.assertNotIn("private1", said)

    def safari(self) -> None:
        real = self.install("Cryptex", {"CFBundleIdentifier": "com.apple.Safari", "OSAScriptingDefinition": "Safari.sdef"})
        hidden = self.test_home / "Cryptex.app"
        real.rename(hidden)
        (self.applications / "Safari.app").symlink_to(hidden)
        self.mac.running.append(f"{hidden.resolve()}/Contents/MacOS/Safari")
        self.configure("com.apple.Safari")

    @unittest.skipIf(sys.platform == "win32", "links")
    def test_safari_behind_a_link_closes_its_own_page_and_never_the_one_that_took_its_place(self):
        self.safari()
        self.assertEqual(self.call("open", "https://a.example")[0], 0)
        ours, self.mac.name = self.mac.name, ""
        status, said = self.call("close", "5/1")
        self.assertEqual(status, 1)
        self.assertIn("leave the tab to the person", said)
        self.assertIn("5/1", self.mac.tabs)
        for command in ("text", "js"):
            self.assertIn("another page is in its place", self.call(command, "5/1", code="return 1")[1])
        self.mac.name = ours
        self.assertEqual(self.call("close", "5/1"), (0, "closed tab 5/1"))

    def test_a_chromium_tab_is_addressed_by_its_id(self):
        self.assertIn("tab id (contents of candidate) of w", browser.Chromium.FIND)
        self.assertNotIn("tab i of w", browser.Chromium.FIND)

    def test_broken_text_and_a_broken_address_are_no_crash(self):
        self.assertIn("in two ways", self.call("open", "http://[")[1])
        self.mac.answers = ['{"value": "\\ud83d"}']
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stdin", io.StringIO("return 1")):
            self.assertEqual(browser.main(["js", "8"]), 0)

    def test_the_skill_puts_addresses_in_single_quotes(self):
        # "$(...)" of a link taken from a page would run in the shell.
        text = (Path(browser.__file__).with_name("SKILL.md")).read_text(encoding="utf-8")
        self.assertNotRegex(text, r'B (?:open|tabs) "')

    def test_only_web_addresses_are_opened(self):
        for address in ("file:///etc/hosts", "javascript:alert(1)", "example.com", "chrome://settings"):
            self.assertEqual(self.call("open", address), (1, "browser: only http:// and https:// addresses are opened"))
        self.assertEqual(self.mac.scripts, [])

    # Known sites

    def test_a_new_site_is_opened_only_after_the_person_agreed_to_it(self):
        status, said = self.call("open", "https://New.example:8443/x?q=1")
        self.assertEqual((status, self.mac.scripts), (1, []))
        self.assertIn(f"`python3 {shlex.quote(browser.__file__)} allow new.example`", said, "the command the rules of both agents ask about")
        self.assertEqual(self.call("allow", "New.example"), (0, "`open` opens new.example from now on"))
        self.assertEqual(self.call("allow", "new.example")[0], 0)
        self.assertEqual((browser.config_dir() / "browser-hosts").read_text(encoding="utf-8"), "a.example\nnew.example\n")
        self.assertEqual(self.call("open", "https://New.example:8443/x?q=1")[0], 0)
        for other in ("https://sub.new.example", "https://new.example.org", "https://xnew.example"):
            self.assertIn("is a new site", self.call("open", other)[1], other)

    def test_a_list_the_person_edited_by_hand_stays_readable(self):
        (browser.config_dir() / "browser-hosts").write_text("A.example\n\n# evil.example no\n.team.example", encoding="utf-8")
        self.call("allow", "b.example")
        for host in ("a.example", "b.example", "x.team.example"):
            self.assertEqual(self.call("open", f"https://{host}")[0], 0, host)
        self.assertIn("is a new site", self.call("open", "https://evil.example")[1])

    def test_a_layer_names_sites_and_whole_domains(self):
        self.configure("org.example.chromium", browser_hosts=[".Corp.example", "one.example"])
        for host in ("corp.example", "wiki.corp.example", "a.b.corp.example", "one.example"):
            self.assertEqual(self.call("open", f"https://{host}/")[0], 0, host)
        for host in ("evilcorp.example", "corp.example.org", "two.one.example"):
            self.assertIn("is a new site", self.call("open", f"https://{host}/")[1], host)

    def test_an_address_that_can_be_read_in_two_ways_is_refused(self):
        for address in ("https://evil.example\\@a.example/", "https://a.example@evil.example/", "https://a.example:x@evil.example/",
                        "https://a.example\\.evil.example/", "https://a.example /", "https://evil.example\t@a.example", "https:///evil.example",
                        "https://a.example/\nx", "https://a.example/\x00", "https://a.example%2eevil.example/", "https://a.example。evil.example/",
                        "https://", "https://a.example:/x", "https://a.example/x y", "https://a.example/x\\y"):
            status, said = self.call("open", address)
            self.assertEqual((status, self.mac.scripts), (1, []), address)
            self.assertIn("in two ways", said, address)
        for address in ("https://a.example", "HTTPS://A.EXAMPLE/я?to=https://b.example/@x#y", "http://a.example:80?x"):
            self.assertEqual(self.call("open", address)[0], 0, address)

    def test_only_one_exact_site_is_allowed_at_a_time(self):
        for host in ("", ".example", "*.example", "https://b.example", "b.example/x", "b.example c.example", "b.example\nc.example", "b.example\n"):
            self.assertIn("name one site", self.call("allow", host)[1], host)
        self.known()
        self.assertIn("is a new site", self.call("open", "https://a.example")[1])

    # JavaScript

    def test_code_returns_its_value_or_its_error(self):
        for answer, expected in (({"value": {"a": "я"}}, (0, '{\n "a": "я"\n}')), ({"value": None}, (0, "null")),
                                 ({"error": "TypeError: x"}, (1, "browser: the code failed on the page: TypeError: x"))):
            self.mac.answers = [json.dumps(answer)]
            self.assertEqual(self.call("js", "8", code="return 1"), expected)
        self.mac.answers = ["{}"]
        self.assertEqual(self.call("js", "8", code="return () => 1"), (0, "null"))
        self.mac.answers = ["gone"]
        self.assertIn("another address", self.call("js", "8", code="return 1")[1])

    def test_code_that_does_not_parse_or_reads_cookies_never_reaches_the_page(self):
        self.assertEqual(self.call("js", "8", code="return ((1"),
                         (1, "browser: the code does not parse: SyntaxError: bad"))
        for code in ("return document.cookie", "return document . cookie", "return await cookieStore.getAll()",
                     "return document?.cookie", "return document['cookie']", "const {cookie} = document; return cookie"):
            self.assertIn("cookies are not read", self.call("js", "8", code=code)[1])
        self.assertEqual(self.mac.scripts, [])

    def test_values_are_arguments_and_never_part_of_the_script(self):
        hostile = 'https://a.example/"&(do_shell_script("id"))&"'
        self.call("open", hostile)
        self.mac.answers = ['{"value": 1}']
        self.call("js", "8", code='return "end tell"')
        for script, *arguments in self.mac.scripts:
            self.assertNotIn("do_shell_script", script)
            self.assertNotIn('return "end tell"', script)
        self.assertEqual(self.mac.scripts[0][1], hostile)
        self.assertEqual(self.call("text", '8" & x')[0], 1)

    def test_a_refusal_of_macos_or_the_browser_says_what_the_person_turns_on(self):
        for failure, expected in (("0:1: execution error: Not authorized (-1743)", "Privacy & Security > Automation"),
                                  ("0:1: execution error: Executing JavaScript through AppleScript is turned off. (12)",
                                   "Allow JavaScript from Apple Events"),
                                  ("0:1: execution error: AppleEvent timed out. (-1712)", "did not answer"),
                                  ("0:1: execution error: error of type -10827. (-10827)", "outside it")):
            self.mac.failure = failure
            status, said = self.call("js", "8", code="return 1")
            self.assertEqual(status, 1)
            self.assertIn(expected, said)


class BrowserSkillInstallTest(HermeticTest):
    def test_both_agents_get_the_skill(self):
        files = json.loads((REPOSITORY / "layers" / "core" / "layer.json").read_text(encoding="utf-8"))["files"]
        self.assertEqual({entry["to"] for entry in files if entry["from"] == "skills/browser"},
                         {"claude:skills/browser", "codex:skills/browser"})

    def test_the_rules_every_session_reads_name_the_skill(self):
        for name in ("core.md", "core.en.md", "codex.md", "codex.en.md"):
            text = (REPOSITORY / "layers" / "core" / "rules" / name).read_text(encoding="utf-8")
            rule = next(line for line in text.splitlines() if line.startswith("3. "))
            self.assertIn("`browser`", rule, name)

    def test_page_code_is_not_among_the_commands_allowed_without_a_question(self):
        text = (REPOSITORY / "layers" / "core" / "skills" / "browser" / "SKILL.md").read_text(encoding="utf-8")
        allowed = next(line for line in text.splitlines() if line.startswith("allowed-tools:"))
        self.assertEqual([word for word in ("open", "allow", "text", "js", "tabs", "close") if f"browser.py {word} " in allowed],
                         ["open", "text", "tabs", "close"])

    def test_the_person_is_asked_about_a_new_site_in_every_mode(self):
        core = json.loads((REPOSITORY / "layers" / "core" / "layer.json").read_text(encoding="utf-8"))
        ask = core["settings"]["claude"]["permissions"]["ask"]
        path = "~/.claude/skills/browser/browser.py"
        for command, asked in ((f"python3 {path} allow a.example", True), (f"python3 {path}  allow a.example", True), (f"python3 {path} -- allow a.example", True),
                               (f"python3 '{path}' 'allow' a.example", True), (f"python3 {path} open https://a.example", False)):
            for tool in ("Bash", "PowerShell"):
                self.assertEqual(any(fnmatch.fnmatchcase(f"{tool}({command})", rule) for rule in ask), asked, command)

    @unittest.skipUnless(sys.platform == "darwin" and Path("/Applications/Safari.app").exists(), "needs Safari's dictionary")
    def test_safaris_scripts_compile(self):
        path = Path("/Applications/Safari.app")
        safari = browser.Browser(browser.Application(path, browser.Application.info(path), None))
        dialect = browser.Safari
        for body in (dialect.OPEN, dialect.LIST, *(dialect.FIND % part for part in (dialect.STATE, dialect.RUN, dialect.CLOSE))):
            done = subprocess.run([shutil.which("osacompile", path="/usr/bin"), "-o", str(self.test_home / "x.scpt"), "-e",
                                   safari._script(body)], capture_output=True, text=True, timeout=30)
            self.assertEqual((done.returncode, done.stderr), (0, ""), body)


if __name__ == "__main__":
    unittest.main()
