import curses
import queue
import threading
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import tui


class NavigationTest(unittest.TestCase):
    def test_default_group(self):
        groups = [
            {"name": "GLOBAL", "type": "Selector", "nodes": [{}]},
            {"name": "节点选择测速", "type": "URLTest", "nodes": []},
            {"name": "自动", "type": "URLTest", "nodes": [{}]},
        ]
        self.assertEqual(tui.default_group([]), "")
        self.assertEqual(tui.default_group(groups[:1]), "")
        self.assertEqual(tui.default_group(groups), "自动")
        groups.append({"name": "漏网之鱼", "type": "Select", "nodes": []})
        self.assertEqual(tui.default_group(groups), "漏网之鱼")
        groups.append({"name": "🚀节点选择", "type": "Selector", "nodes": [{}]})
        self.assertEqual(tui.default_group(groups), "🚀节点选择")

    def test_cycle(self):
        self.assertEqual(tui.cycle(tui.TABS, "日志", 1), "状态")
        self.assertEqual(tui.cycle(tui.TABS, "状态", -1), "日志")
        self.assertEqual(tui.cycle(tuple(tui.MODES), "rule", -1), "direct")

    def test_key_map(self):
        for key, action in [(curses.KEY_BTAB, "backtab"), ("\t", "tab"),
                            (curses.KEY_UP, "up"), ("k", "up"), ("j", "down"),
                            ("\r", "enter"), ("\x7f", "erase"), ("\x1b", "esc")]:
            self.assertEqual(tui.KEYS[key], action)

    def test_filter(self):
        nodes = [{"name": "HK 中转", "country": "香港"},
                 {"name": "hk 直连", "country": "日本"}]
        self.assertEqual(tui.filter_nodes(nodes, "hk", "香港"), nodes[:1])
        self.assertEqual(tui.filter_nodes(nodes, "直连"), nodes[1:])
        self.assertEqual(tui.filter_nodes(nodes, "US"), [])

    def test_scroll_and_resize(self):
        self.assertEqual(tui.viewport(5, 0, 10, 3), (5, 3))
        self.assertEqual(tui.viewport(2, 4, 10, 3), (2, 2))
        self.assertEqual(tui.viewport(20, 9, 10, 8), (9, 2))
        self.assertEqual(tui.viewport(-1, 5, 0, 0), (0, 0))

    def test_clip(self):
        self.assertEqual(tui.clip("A中日", 4), "A中")
        self.assertEqual(tui.clip("a\nb", 3), "a b")

    @patch("panel.controller_api")
    @patch("panel.core_status", return_value={"running": False})
    def test_stopped(self, status, api):
        self.assertEqual(tui.snapshot(), ({"running": False}, []))
        api.assert_not_called()

    @patch("panel.select_node")
    @patch("panel.test_delays")
    def test_fastest_across_batches(self, delays, select):
        delays.side_effect = lambda names: {"results": [
            {"name": n, "delay": int(n) or None} for n in names]}
        events = queue.Queue()
        tui.measure("组", list("098765431"), True, events, threading.Event())
        select.assert_called_once_with("组", "1")
        self.assertEqual(events.get_nowait()[1], "测速 8/9")
        self.assertEqual(events.get_nowait()[1], "测速 9/9")

    @patch("panel.controller_api")
    def test_group_path(self, api):
        tui.panel.select_node("a/b", "节点")
        api.assert_called_once_with("PUT", "/proxies/a%2Fb", {"name": "节点"})

    @patch("panel.restart_core")
    @patch("panel.pid_mode", return_value="tun")
    @patch("panel.pid_alive", return_value=True)
    @patch("panel.apply_subscription", return_value={"message": "更新"})
    @patch("panel.fetch_subscription", return_value="内容")
    def test_saved_subscription_restarts_tun(self, fetch, apply, alive, mode, restart):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "subscription.url"
            path.write_text("https://example.org/sub\n", encoding="utf-8")
            with patch("panel.SUB_FILE", str(path)):
                tui.panel.update_subscription("")
        fetch.assert_called_once_with("https://example.org/sub")
        apply.assert_called_once_with("内容")
        restart.assert_called_once_with("tun")

    @patch("panel.apply_subscription")
    def test_offline_import(self, apply):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "订阅.yaml"
            path.write_text("proxies: []", encoding="utf-8-sig")
            tui.import_file(str(path))
        apply.assert_called_once_with("proxies: []")


class DisplayTest(unittest.TestCase):
    def test_delay_levels(self):
        self.assertEqual([tui.delay_level(v) for v in (None, 0, 149, 150, 400, 401)],
                         ["dim", "red", "green", "yellow", "yellow", "red"])
        self.assertEqual(tui.delay_level(None, tested=True), "red")

    def test_scrollbar(self):
        self.assertEqual(tui.scrollbar(0, 3, 6), (0, 6))
        self.assertEqual(tui.scrollbar(5, 20, 10), (2, 5))
        self.assertEqual(tui.scrollbar(990, 1000, 10), (9, 1))
        self.assertEqual(tui.scrollbar(0, 0, 0), (0, 0))

    def test_edit_and_tail(self):
        value = tui.edit_text("路径", "j")
        self.assertEqual(tui.edit_text(value, curses.KEY_BACKSPACE), "路径")
        self.assertEqual(tui.edit_text("", "\x7f"), "")
        self.assertEqual(tui.input_tail(value, 3), "径j")
        self.assertEqual(tui.input_tail(value, 2), "j")
        self.assertEqual(tui.input_tail("https://example", 4), "mple")

    def test_message_levels(self):
        self.assertEqual(tui.message_level("已启动"), "green")
        self.assertEqual(tui.message_level("失败：连接断开"), "red")
        self.assertEqual(tui.message_level("测速完成，无可用结果"), "red")
        self.assertEqual(tui.message_level("测速 1/4"), "cyan")

    @patch("tui.palette", return_value={})
    @patch("panel.core_status", return_value={})
    @patch.object(tui.App, "submit")
    def test_form(self, submit, status, palette):
        app = tui.App(None, None)
        app.tab = "订阅"
        for key in "https://q?j":
            app.handle(key)
        self.assertEqual(app.fields[0], "https://q?j")
        app.status = {"subscription_saved": False}
        app.start, app.h, app.w = 3, 24, 80
        with patch.object(app, "box"), patch.object(app, "put") as put:
            app.form()
            put.assert_any_call(5, 4, "https://q?j", end=75)
        app.handle("\x1b")
        self.assertEqual(app.fields[0], "")
        app.handle("\n")
        app.handle("\n")
        submit.assert_called_once_with(tui.panel.update_subscription, "")
        app.handle(curses.KEY_DOWN)
        for key in "/tmp/file\n":
            app.handle(key)
        submit.assert_called_with(tui.import_file, "/tmp/file")
