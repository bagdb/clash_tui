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

    @patch("panel.os.geteuid", return_value=0)
    @patch("panel.project_owner")
    @patch("panel.stop_core")
    @patch("panel.start_core")
    @patch("panel.subprocess.run")
    def test_root_to_owner(self, run, start, stop, lookup, uid):
        account = lookup.return_value
        account.pw_name, account.pw_uid = "agdb", 1001
        run.return_value.returncode = 0
        run.return_value.stdout = '{"mode":"normal","owner":"agdb"}'
        panel.switch_core("normal", 123, "root", account)
        stop.assert_called_once_with(expected=(123, "root", "tun"))
        self.assertEqual(run.call_args.args[0][:4], ["runuser", "-u", "agdb", "--"])
        run.return_value.returncode = 1
        run.return_value.stderr = "权限不足"
        with self.assertRaisesRegex(RuntimeError, "旧内核已停止.*权限不足"):
            panel.switch_core("normal", 123, "root", account)
        start.assert_not_called()

    @patch("panel.os.geteuid", return_value=0)
    @patch("panel.project_owner")
    @patch("panel.stop_core")
    @patch("panel.start_core", return_value={"mode": "normal"})
    def test_root_directory(self, start, stop, lookup, uid):
        lookup.return_value.pw_uid = 0
        with patch("panel.pid_alive", return_value=True), self.assertRaisesRegex(
                RuntimeError, "旧内核仍在运行.*主人已变化"):
            panel.switch_core("normal", 123, "root", object())
        stop.assert_not_called()
        panel.switch_core("normal", 123, "root", lookup.return_value)
        start.assert_called_once_with("normal")


class ElevatedTunTest(unittest.TestCase):
    @patch("panel.stop_core")
    @patch("panel.start_core", return_value={"ok": True, "mode": "tun", "owner": "root"})
    @patch("panel.subprocess.run")
    def test_root_helper(self, run, start, stop):
        import json
        from types import SimpleNamespace

        events = []
        stop.side_effect = lambda **kw: events.append(("stop", panel.os.geteuid(), kw["expected"]))
        start.side_effect = lambda mode: events.append((mode, panel.os.geteuid())) or start.return_value

        def execute(command, **kwargs):
            self.assertEqual(command[:3], ["sudo", "-n", "/usr/bin/env"])
            self.assertEqual(command[6:10], [panel.sys.executable, "-I",
                             panel.os.path.abspath(panel.__file__), "--start-tun"])
            self.assertFalse(kwargs.get("shell"))
            with patch("panel.os.geteuid", return_value=0):
                result = panel.root_tun(command[10:])
            return SimpleNamespace(returncode=0, stdout=json.dumps(result))

        run.side_effect = execute
        with patch("panel.os.geteuid", return_value=1001):
            self.assertEqual(panel.sudo_tun()["owner"], "root")
            panel.sudo_tun(123, "agdb")
        self.assertEqual(events, [("tun", 0), ("stop", 0, (123, "agdb", "normal")), ("tun", 0)])

    @patch("panel.switch_core")
    @patch("panel.start_core")
    def test_reject_arguments(self, start, switch):
        with patch("panel.os.geteuid", return_value=1001), self.assertRaises(RuntimeError):
            panel.root_tun([])
        with patch("panel.os.geteuid", return_value=0):
            for args in (["1"], ["-2", "agdb"], ["0", "root"], ["123", "a;id"],
                         ["123", "agdb", "normal"]):
                with self.assertRaises(ValueError):
                    panel.root_tun(args)
        switch.assert_not_called()
        start.assert_not_called()

    @patch("panel.os.kill")
    def test_zombie(self, kill):
        from unittest.mock import mock_open
        with patch("builtins.open", mock_open(read_data=b"123 (clash) Z 1")):
            self.assertFalse(panel.pid_alive(123))
