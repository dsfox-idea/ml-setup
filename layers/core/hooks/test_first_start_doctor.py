"""first_start_doctor: once, in the first interactive session, never in claude -p."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import first_start_doctor  # noqa: E402


class FirstStartDoctorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.mark = self.folder / first_start_doctor.MARK

    def decide(self, source="startup", entrypoint="cli"):
        return first_start_doctor.decide({"source": source}, {"CLAUDE_CODE_ENTRYPOINT": entrypoint}, self.folder)

    def test_the_first_interactive_start_runs_doctor_once(self):
        self.mark.write_text("")
        answer = self.decide()
        self.assertIn("/doctor", answer["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(self.mark.exists())
        self.assertIsNone(self.decide())

    def test_claude_p_resumes_and_no_mark_leave_it_alone(self):
        self.mark.write_text("")
        self.assertIsNone(self.decide(entrypoint="sdk-cli"))
        self.assertIsNone(self.decide(source="resume"))
        self.assertIsNone(self.decide(source="compact"))
        self.assertTrue(self.mark.exists())
        self.mark.unlink()
        self.assertIsNone(self.decide())


if __name__ == "__main__":
    unittest.main()
