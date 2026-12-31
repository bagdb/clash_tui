import curses
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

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

        mock(patch.dict(os.environ, CLASH_DIR=tmp.name, HOME=tmp.name))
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

    def test_proxy_round_trip(self):
        bash = self.base / ".bashrc"
        apt = self.base / ".config/apt/apt.conf.d/99clash-tui-proxy.conf"
        for original in (b"# original\r\n", b"echo hello", b"# comment\xff\n"):
            bash.write_bytes(original)
            bash.chmod(0o640)
            self.assertFalse(panel.system_proxy_status()["enabled"])
            panel.set_system_proxy(True)
            first = bash.read_bytes()
            panel.set_system_proxy(True)
            self.assertEqual(first, bash.read_bytes())
            self.assertEqual(first.count(panel.PROXY_START), 1)
            self.assertEqual(bash.stat().st_mode & 0o777, 0o640)
            self.assertEqual(panel.system_proxy_status()["port"], 7890)
            for name, value in (("http_proxy", "http://127.0.0.1:7890"),
                                ("https_proxy", "http://127.0.0.1:7890"),
                                ("all_proxy", "socks5h://127.0.0.1:7890"),
                                ("no_proxy", "localhost,127.0.0.1")):
                for key in (name, name.upper()):
                    self.assertIn(f"export {key}={value}\n".encode(), first)
            for scheme in ("http", "https"):
                self.assertIn(f'Acquire::{scheme}::Proxy "http://127.0.0.1:7890";', apt.read_text())
            panel.set_system_proxy(False)
            self.assertEqual(bash.read_bytes(), original)
            self.assertFalse(apt.exists())

    def test_proxy_sync(self):
        panel.set_system_proxy(True)
        bash = self.base / ".bashrc"
        apt = self.base / ".config/apt/apt.conf.d/99clash-tui-proxy.conf"
        with bash.open("a") as file:
            file.write("# after\n")
        panel.set_ports(8123, 9123)
        for path in (bash, apt):
            self.assertIn(":8123", path.read_text())
            self.assertNotIn(":7890", path.read_text())
        self.assertEqual(panel.system_proxy_status()["port"], 8123)
        panel.set_system_proxy(False)
        self.assertEqual(bash.read_text(), "# after\n")

    @patch("panel.core_status", return_value={"running": True})
    def test_proxy_rollback(self, status):
        panel.set_system_proxy(True)
        self.restart.side_effect = RuntimeError("失败")
        with self.assertRaisesRegex(RuntimeError, "已回滚"):
            panel.set_ports(8123, 9123)
        self.assertEqual(panel.system_proxy_status()["port"], 7890)
        self.assertIn(":7890", (self.base / ".config/apt/apt.conf.d/99clash-tui-proxy.conf").read_text())

    @patch("tui.palette", return_value={})
    @patch.object(tui.App, "submit")
    def test_proxy_keys(self, submit, palette):
        app = tui.App(None, None)
        for key in ["\t"] * 4 + [curses.KEY_DOWN] * 2 + ["9", "\n", curses.KEY_RIGHT]:
            app.handle(key)
        self.assertEqual(submit.call_count, 2)
        submit.assert_called_with(panel.set_system_proxy, True)
        panel.set_system_proxy(True)
        app.handle(curses.KEY_LEFT)
        submit.assert_called_with(panel.set_system_proxy, False)

    @patch("curses.has_colors", return_value=False)
    @patch("panel.system_proxy_status")
    def test_proxy_field(self, status, colors):
        screen = Mock()
        app = tui.App(screen, None)
        app.tab, app.start, app.h, app.w = "设置", 3, 17, 80
        app.styles["green", False] = curses.COLOR_GREEN
        app.styles["cyan", False] = curses.COLOR_CYAN
        for enabled, index in [(True, len(tui.PORTS)), (False, 0)]:
            screen.reset_mock()
            app.index = index
            status.return_value = dict(enabled=enabled, root=False, home="/home/agdb", port=8123)
            app.form()
            border = app.styles["cyan" if enabled else "dim", False]
            screen.addstr.assert_any_call(10, 4, " 系统代理 ", border | tui.BOLD)
            screen.addstr.assert_any_call(11, 2, "│", border)
            badge = curses.COLOR_GREEN | tui.BOLD if enabled else tui.DIM
            screen.addstr.assert_any_call(11, 4, " 开 " if enabled else " 关 ", badge | tui.REV)
            screen.addstr.assert_any_call(11, 8, " · 8123 · ", 0)
            screen.addstr.assert_any_call(11, 18, " t " if enabled else " Enter ", curses.COLOR_CYAN | tui.BOLD | tui.REV)
            if enabled:
                screen.addstr.assert_any_call(11, 21, " 打开代理终端", 0)
            else:
                screen.addstr.assert_any_call(11, 25, " 开启后新标签页自动走代理", 0)

    @patch("curses.has_colors", return_value=False)
    @patch("panel.system_proxy_status", return_value=dict(enabled=True, root=True, port=7890))
    def test_proxy_layout(self, status, colors):
        screen = Mock()
        app = tui.App(screen, None)
        app.tab, app.index, app.w = "设置", len(tui.PORTS), 42
        for h in range(8, 18):
            with self.subTest(height=h):
                screen.reset_mock()
                app.h, app.start = h, 3 if h >= 14 else 2
                app.form()
                rows = [(y, x, line) for (y, x, line, _), _ in screen.addstr.call_args_list]
                self.assertTrue(all(y < h-2 for y, _, _ in rows))
                if h == 8:
                    self.assertIn((2, 0, "请放大窗口"), rows)
                    continue
                top = app.start + (7 if h >= 16 else 1)
                self.assertIn((top, 4, " 系统代理 "), rows)
                self.assertIn((top+2, 2, "╰" + "─"*35 + "╯"), rows)
                self.assertLess(top+2, h-3)
                for y, x, line in rows:
                    if line.startswith("端口范围"):
                        self.assertTrue(top+2 < y < h-3)

    def terminal_app(self, tmux=""):
        def mock(target, **kwargs):
            patcher = patch(target, **kwargs)
            self.addCleanup(patcher.stop)
            return patcher.start()

        os.environ["TMUX"] = tmux
        mock("tui.palette")
        mock("panel.core_status", return_value={"running": False})
        mock("builtins.print")
        self.save = mock("curses.def_prog_mode")
        self.end = mock("curses.endwin")
        self.restore = mock("curses.reset_prog_mode")
        self.run_command = mock("tui.subprocess.run")
        app = tui.App(Mock(), Mock())
        app.tab, app.index = "设置", len(tui.PORTS)
        return app

    def test_terminal_toggle(self):
        app = self.terminal_app()
        panel.use_ports(8123, 9090)
        with tui.ThreadPoolExecutor(max_workers=1) as pool:
            app.pool = pool
            for count, enabled in enumerate((True, False)):
                app.handle("\n")
                self.assertEqual(app.job.result(timeout=2)["enabled"], enabled)
                app.poll()
                self.assertIn("已开启" if enabled else "已关闭", app.notice_text)
                self.assertIn("clash-tui 退出自动生效", app.notice_text)
                self.assertIn("./tui.sh 新标签页或 unset 后 source ~/.bashrc", app.notice_text)
                self.assertEqual(self.run_command.call_count, count)
                app.handle("t")
                self.assertEqual(self.run_command.call_count, count + 1)
        args, kwargs = self.run_command.call_args
        self.assertEqual(args[0], ["bash", "-i"])
        self.assertEqual(kwargs["cwd"], str(self.base))
        for name, value in (("http_proxy", "http://127.0.0.1:8123"),
                            ("https_proxy", "http://127.0.0.1:8123"),
                            ("all_proxy", "socks5h://127.0.0.1:8123"),
                            ("no_proxy", "localhost,127.0.0.1")):
            for key in (name, name.upper()):
                self.assertEqual(kwargs["env"][key], value)
        for call in (self.save, self.end, self.restore, app.screen.refresh):
            self.assertEqual(call.call_count, 2)
        self.assertFalse(panel.system_proxy_status()["enabled"])

    def test_enable_opens_tmux_only(self):
        app = self.terminal_app("session")
        with tui.ThreadPoolExecutor(max_workers=1) as pool:
            app.pool = pool
            for code in (0, 1):
                self.run_command.reset_mock()
                self.run_command.return_value.returncode = code
                for enabled in (True, False):
                    app.handle("\n")
                    self.assertEqual(app.job.result(timeout=2)["enabled"], enabled)
                    app.poll()
                    self.run_command.assert_called_once()
                    command = self.run_command.call_args[0][0]
                    self.assertEqual(command[:2], ["tmux", "new-window"])
                    self.assertIn("http_proxy=http://127.0.0.1:7890", command)
                    self.save.assert_not_called()

    def test_terminal_tmux(self):
        app = self.terminal_app("session")
        panel.set_system_proxy(True)
        self.run_command.return_value.returncode = 0
        app.handle("t")
        self.run_command.assert_called_once()
        command = self.run_command.call_args[0][0]
        self.assertEqual(command[:4], ["tmux", "new-window", "-c", str(self.base)])
        for key, value in panel.proxy_environment(7890).items():
            self.assertIn(f"{key}={value}", command)
        self.save.assert_not_called()

    def test_terminal_fallback_and_failure(self):
        app = self.terminal_app("session")
        panel.set_system_proxy(True)
        self.run_command.side_effect = [Mock(returncode=1), FileNotFoundError("bash")]
        app.handle("t")
        self.assertEqual(self.run_command.call_args[0][0], ["bash", "-i"])
        self.restore.assert_called_once()
        self.assertIn("bash", app.failure)

    def test_proxy_incomplete_block(self):
        bash = self.base / ".bashrc"
        original = panel.PROXY_START + b"\necho keep\n"
        bash.write_bytes(original)
        for enabled in (True, False):
            with self.assertRaisesRegex(ValueError, "标记不完整"):
                panel.set_system_proxy(enabled)
            self.assertEqual(bash.read_bytes(), original)

    def test_proxy_api(self):
        handler = panel.Handler.__new__(panel.Handler)
        handler.path = "/api/system-proxy"
        handler._authorized = lambda: True
        handler._json = lambda code, body: (code, body)
        for enabled in (True, False):
            handler._body = lambda: {"enabled": enabled}
            code, result = handler.do_POST()
            self.assertEqual(code, 200)
            self.assertTrue(result["ok"])
            code, status = handler.do_GET()
            self.assertEqual(code, 200)
            self.assertEqual(status["home"], str(self.base))
            self.assertEqual(status["root"], os.geteuid() == 0)
            self.assertEqual(status["enabled"], enabled)
