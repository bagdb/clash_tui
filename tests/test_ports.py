import curses
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import panel
import tui


class PortTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.settings = self.base / "ports.json"
        self.config = self.base / "config.yaml"
        self.tun = self.base / "config-tun.yaml"

        def mock(patcher):
            self.addCleanup(patcher.stop)
            return patcher.start()

        mock(patch.dict(os.environ, CLASH_DIR=tmp.name))
        for name in panel.PORT_ENV:
            os.environ.pop(name, None)
        mock(patch.multiple(panel, PORTS_FILE=str(self.settings), CONFIG=str(self.config),
                            TUN_CONFIG=str(self.tun), PID_FILE=str(self.base / "clash.pid")))
        self.addCleanup(panel.use_ports, panel.MIXED_PORT, panel.CONTROLLER_PORT)
        panel.use_ports(7890, 9090)
        self.open = mock(patch.object(panel, "port_open", return_value=False))
        self.restart = mock(patch.object(panel, "restart_core"))
        self.start = mock(patch.object(panel, "start_core"))

    def test_invalid(self):
        for bad in (0, -1, 65536, 1.2, True, None, "", "3e2", "9" * 5000):
            with self.assertRaisesRegex(ValueError, "混合代理"):
                panel.set_ports(bad, 9090)
            with self.assertRaisesRegex(ValueError, "控制"):
                panel.set_ports(7890, bad)
        with self.assertRaisesRegex(ValueError, "不能相同"):
            panel.set_ports("080", 80)
        self.assertFalse(self.settings.exists())
        self.open.assert_not_called()

    def test_conflict_and_no_change(self):
        self.config.write_text("original")
        self.open.return_value = True
        for ports, conflict in [((8888, 9090), 8888), ((7890, 9000), 9000)]:
            with self.assertRaisesRegex(ValueError, f"{conflict} 已被占用"):
                panel.set_ports(*ports)
        self.assertTrue(panel.set_ports("7890", "9090")["ok"])
        self.assertEqual(self.config.read_text(), "original")
        self.assertFalse(self.settings.exists())
        self.restart.assert_not_called()

    def test_partial_write_failure(self):
        self.config.write_bytes(b"mixed-port: 7890\n")
        self.tun.write_bytes(b"tun: {}\n")
        replace = os.replace

        def fail_second(src, dst):
            if dst == self.tun:
                raise OSError("无法写入 TUN")
            replace(src, dst)

        with patch("panel.os.replace", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "已回滚.*无法写入"):
                panel.set_ports(8000, 8001)
        self.assertEqual(self.config.read_bytes(), b"mixed-port: 7890\n")
        self.assertEqual(self.tun.read_bytes(), b"tun: {}\n")
        self.assertFalse(self.settings.exists())
        self.restart.assert_not_called()

    def test_persistence(self):
        def imported():
            return subprocess.check_output(
                [sys.executable, "-c", "import panel; print(panel.MIXED_PORT, panel.CONTROLLER_PORT)"],
                text=True).strip()

        self.assertEqual(imported(), "7890 9090")
        self.config.write_text("mixed-port: 123\nexternal-controller: localhost:456\n")
        self.tun.write_text("tun:\n  enable: true\n")
        result = panel.set_ports("1", 65535)
        self.assertIn("下次启动", result["message"])
        self.restart.assert_not_called()
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(imported(), "1 65535")
        self.assertEqual(panel.CONTROLLER, "http://127.0.0.1:65535")
        for path in (self.tun, self.config):
            self.assertIn("mixed-port: 1\n", path.read_text())
            self.assertIn("external-controller: 127.0.0.1:65535\n", path.read_text())
        self.assertIn("  enable: true", self.tun.read_text())
        os.environ["CLASH_CONTROLLER_PORT"] = "9091"
        self.assertEqual(imported(), "1 9091")
        panel.use_ports(*panel.load_ports())
        result = panel.set_ports(7000, 8000)
        self.assertIn("环境变量", result["message"])
        self.assertEqual(panel.CONTROLLER_PORT, 9091)
        self.assertIn("127.0.0.1:9091", self.config.read_text())
        del os.environ["CLASH_CONTROLLER_PORT"]
        self.assertEqual(imported(), "7000 8000")

    @patch("panel.core_status", return_value={"running": True, "mode": "tun"})
    def test_swap_and_recover(self, status):
        self.open.side_effect = lambda port: port in (7890, 9090)
        self.assertIn("已重启", panel.set_ports(9090, 7890)["message"])
        self.restart.assert_called_once_with("tun")
        self.config.write_bytes(b"mixed-port: 9090\r\n")
        self.tun.write_bytes(b"tun: {}\n")
        files = {p: p.read_bytes() for p in self.base.iterdir()}
        self.restart.side_effect = RuntimeError("启动超时")
        with self.assertRaisesRegex(RuntimeError, "已回滚.*启动超时"):
            panel.set_ports(8000, 8001)
        self.start.assert_called_once_with("tun")
        self.assertEqual(files, {p: p.read_bytes() for p in self.base.iterdir()})
        self.assertEqual((panel.MIXED_PORT, panel.CONTROLLER_PORT), (9090, 7890))
        self.assertEqual(panel.CONTROLLER, "http://127.0.0.1:7890")

    @patch("tui.palette", return_value={})
    @patch.object(tui.App, "submit")
    def test_form(self, submit, palette):
        app = tui.App(None, None)
        for _ in range(4):
            app.handle("\t")
        self.assertEqual(app.tab, "设置")
        for key in "8123":
            app.handle(key)
        app.handle(curses.KEY_DOWN)
        for key in "9123\n":
            app.handle(key)
        submit.assert_called_once_with(panel.set_ports, "8123", "9123")
        app.handle("\x1b")
        self.assertEqual(app.ports, ["7890", "9090"])
        self.assertTrue(app.handle("q"))
