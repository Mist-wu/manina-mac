import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from manina import monitor


class TaskBox(unittest.TestCase):
    def test_typing(self):
        self.assertEqual(monitor.edit("", "打开备忘录"), ("打开备忘录", ""))
        self.assertEqual(monitor.edit("abc", "\x7f\x7fx"), ("ax", ""))
        self.assertEqual(monitor.edit("abc", "\x15"), ("", ""))
        self.assertEqual(monitor.edit(" 打开 ", "设置\n"), ("打开 设置", "submit"))
        self.assertEqual(monitor.edit("abc", "\x1b"), ("abc", "cancel"))
        self.assertEqual(monitor.edit("abc", "\x1b[A"), ("abc", ""))  # an arrow key

    def test_long_text_keeps_its_end(self):
        self.assertEqual(monitor.tail("abc", 3), "abc")
        self.assertEqual(monitor.tail("打开备忘录", 7), "…备忘录")
        self.assertLessEqual(monitor.width(monitor.tail("a打开备忘录", 6)), 6)

    def test_failed_agent_closes_its_log(self):
        def end(code, halted):
            child = subprocess.Popen(
                [sys.executable, "-c", f"import sys; sys.exit({code!r})"],
                stderr=errors,
            )
            child.wait()
            return monitor.reap(child, errors, halted)

        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "agent.log"
            log.write_text("goal x\n")
            with patch.object(monitor, "STATE", Path(folder)):
                with tempfile.TemporaryFile() as errors:
                    self.assertEqual(end(0, False), "")
                    self.assertEqual(log.read_text(), "goal x\n")
                    self.assertEqual(end("no key", False), "no key")
                    self.assertEqual(monitor.agent_state()[1], "stopped")
                    self.assertEqual(end(1, True), "")
                    self.assertTrue(log.read_text().endswith("by the monitor\n"))


if __name__ == "__main__":
    unittest.main()
