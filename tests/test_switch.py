import signal
import unittest
from unittest.mock import patch

import panel


class SwitchTest(unittest.TestCase):
    @patch("panel.effective_pid", return_value=123)
    @patch("panel.Path.read_bytes", return_value=panel.CORE_BIN.encode() + b"\0")
    @patch("panel.pid_owner", return_value="agdb")
    @patch("panel.pid_mode", return_value="normal")
    @patch("panel.os.waitpid", side_effect=ChildProcessError)
    @patch("panel.pid_alive", return_value=False)
    @patch("panel.read_pid", return_value=123)
    @patch("panel.core_status", return_value={})
    def test_stop_before_start(self, *mocks):
        events = []
        with patch("panel.os.kill", side_effect=lambda *args: events.append(args)), \
                patch("panel.remove_pid", side_effect=lambda: events.append("unlink")), \
                patch("panel.start_core", side_effect=lambda mode: events.append(mode) or {"mode": mode}):
            panel.switch_core("tun", 123, "agdb")
        self.assertEqual(events, [(123, signal.SIGTERM), "unlink", "tun"])

    @patch("panel.effective_pid", return_value=456)
    @patch("panel.pid_alive", return_value=True)
    @patch("panel.signal_core")
    @patch("panel.start_core")
    def test_changed_pid(self, start, send, *_):
        with self.assertRaisesRegex(RuntimeError, "旧内核仍在运行.*进程已变化"):
            panel.switch_core("tun", 123, "agdb")
        send.assert_not_called()
        start.assert_not_called()

    @patch("panel.stop_core")
    @patch("panel.start_core", side_effect=RuntimeError("配置错误"))
    def test_start_failure(self, start, stop):
        with self.assertRaisesRegex(RuntimeError, "旧内核已停止.*配置错误"):
            panel.switch_core("tun", 123, "agdb")

    @patch("panel.stop_core", side_effect=panel.SudoPasswordRequired())
    @patch("panel.pid_alive", return_value=True)
    def test_sudo_retry(self, *_):
        with self.assertRaises(panel.SudoPasswordRequired):
            panel.switch_core("normal", 123, "root")
