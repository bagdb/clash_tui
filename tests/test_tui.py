import curses
import queue
import threading
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import tui


class SudoTest(unittest.TestCase):
    @patch("tui.palette")
    @patch("panel.core_status", return_value={})
    @patch("tui.curses")
    @patch("tui.subprocess.run")
    def test_poll_authentication(self, run, terminal, status, palette):
        for code in (0, 1):
            with self.subTest(code=code):
                calls = []
                screen = Mock()
                terminal.def_prog_mode.side_effect = lambda: calls.append("save")
                terminal.endwin.side_effect = lambda: calls.append("exit")
                terminal.reset_prog_mode.side_effect = lambda: calls.append("reset")
                screen.refresh.side_effect = lambda: calls.append("refresh")

                def validate(command):
                    self.assertEqual(command, ["sudo", "-v"])
                    self.assertIs(threading.current_thread(), threading.main_thread())
                    calls.append("validate")
                    return Mock(returncode=code)

                run.side_effect = validate
                with tui.ThreadPoolExecutor(max_workers=1) as pool, patch(
                    "panel.stop_core", side_effect=[tui.panel.SudoPasswordRequired(), {"message": "已停止"}]
                ) as stop:
                    app = tui.App(screen, pool)
                    app.submit(stop)
                    app.job.exception(timeout=2)
                    app.poll()
                    self.assertEqual(calls, ["save", "exit", "validate", "reset", "refresh"])
                    if code:
                        self.assertIn("验证失败", app.failure)
                        stop.assert_called_once()
                    else:
                        app.job.result(timeout=2)
                        app.poll()
                        self.assertEqual(stop.call_count, 2)
                        self.assertEqual(app.message, "已停止")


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
        best = tui.measure(list("098765431"), events, threading.Event())
        tui.select_fastest("组", best)
        select.assert_called_once_with("组", "1")
        self.assertEqual(events.get_nowait()[1], "测速中 8/9")
        self.assertEqual(events.get_nowait()[1], "测速中 9/9")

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
            with patch("panel.SUB_FILE", str(path.parent / "subscription.url")):
                tui.import_file(str(path))
                self.assertEqual(tui.panel.load_subscriptions()["subscriptions"][0]["name"], path.name)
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
            put.assert_any_call(5, 4, "https://q?j", end=75, selected=True)
        app.handle("\x1b")
        self.assertEqual(app.fields[0], "")
        app.handle("\n")
        app.handle("\n")
        submit.assert_called_once_with(tui.panel.update_subscription, "")
        app.handle(curses.KEY_DOWN)
        for key in "/tmp/file\n":
            app.handle(key)
        submit.assert_called_with(tui.import_file, "/tmp/file")


class PopupTest(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock
        with patch("tui.palette", return_value={}), patch("panel.core_status", return_value={}):
            self.app = tui.App(None, Mock())
        self.app.height = 12

    def test_group_menu(self):
        app = self.app
        app.groups = [{"name": name, "now": "东京", "nodes": [
            {"name": city, "country": "日本"} for city in ("大阪", "东京")]}
            for name in ("默认", "视频", "🚀 节点选择")]
        app.group = "默认"
        app.query = "隐藏节点"
        app.refilter()
        app.index = tui.ACTIONS.index("运行模式")
        app.handle("j")
        self.assertEqual(app.items()[app.index], "策略组")
        for key, expected in [(curses.KEY_LEFT, "🚀 节点选择"), (curses.KEY_RIGHT, "默认"),
                              (curses.KEY_RIGHT, "视频")]:
            app.handle(key)
            self.assertEqual((app.group, app.active["name"]), (expected, expected))
            self.assertEqual(app.items()[app.index], "策略组")
        app.handle("\n")
        self.assertEqual((app.tab, app.group, app.rows[app.index]["name"]), ("节点", "视频", "东京"))
        app.handle("]")
        self.assertEqual(app.group, "🚀 节点选择")
        self.assertEqual([g["now"] for g in app.groups], ["东京"] * 3)
        app.pool.submit.assert_not_called()

    def test_single_group_and_mode(self):
        app = self.app
        app.group = "唯一"
        app.groups = [{"name": app.group, "nodes": [{"country": "日本", "name": "东京"}]}]
        app.region = "日本"
        app.refilter()
        app.index = tui.ACTIONS.index("策略组")
        for key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            app.handle(key)
            self.assertEqual((app.group, app.region), ("唯一", "日本"))
        app.pool.submit.assert_not_called()
        app.handle("k")
        app.status["run_mode"] = "rule"
        app.handle(curses.KEY_RIGHT)
        app.pool.submit.assert_called_once_with(tui.panel.set_mode, "global")

    def test_centered_overlays(self):
        app = self.app
        app.notify("错误" * 80)
        with patch.object(app, "box") as box, patch.object(app, "put"):
            for app.h, app.w, app.start in [(45, 160, 3), (24, 80, 3), (10, 40, 2)]:
                for show in (app.popup, app.help_panel, lambda: app.toast("已切换" * 50)):
                    show()
                    y, x, h, w = box.call_args.args[:4]
                    self.assertLessEqual(abs(2*x+w-min(116, app.w-1)), 1)
                    self.assertLessEqual(abs(2*y+h-(app.start+app.h-2)), 1)
                    self.assertLessEqual(h, app.frame_height)
                    self.assertLessEqual(w, app.content_width)

    @patch("panel.system_proxy_status", return_value={"enabled": True, "root": True, "port": 7890})
    @patch("tui.curses")
    def test_selected_segments(self, terminal, proxy):
        terminal.COLORS, terminal.COLOR_PAIRS = 256, 64
        terminal.color_pair.side_effect = lambda i: i << 8
        app = self.app
        app.styles = tui.palette()
        terminal.init_pair.assert_any_call(1, 231, 25)
        selected = tui.BOLD | (1 << 8)
        app.screen = Mock()
        app.screen.getmaxyx.return_value = (45, 160)
        app.status = {"running": False}
        app.group = "🚀 节点选择"
        app.groups = [{"name": app.group, "now": "东京", "nodes": [
            {"country": "日本", "name": "东京", "delay": 80},
            {"country": "美国", "name": "西雅图", "delay": 500}]}]
        app.refilter()
        app.logs = ["ERROR 日志"]
        app.fields[0] = "https://example.org"
        for app.tab, app.index, parts in [
                ("状态", 0, ["启动普通代理", "使用本地"]),
                ("状态", tui.ACTIONS.index("策略组"), ["策略组 ‹ 🚀 节点选择 ›", "← → 切组，Enter 选节点"]),
                ("节点", 0, ["●", "日本", "80 ms", "━━━", "东京"]),
                ("测试", 0, [tui.SITES[0][0], "未测"]),
                ("订阅", 0, [app.fields[0]]), ("设置", 2, ["开", "7890", "打开代理终端"]),
                ("日志", 0, ["ERROR 日志"])]:
            app.screen.reset_mock()
            app.draw()
            writes = [call.args for call in app.screen.addstr.call_args_list]
            row = next(y for y, x, text, attr in writes if text == "▶")
            segments = [(text, attr) for y, x, text, attr in writes
                        if y == row and text.strip() and text != "│"]
            for part in ["▶", *parts]:
                self.assertTrue(any(part in text for text, attr in segments), part)
            self.assertEqual({attr for text, attr in segments}, {selected})
            if app.tab == "节点":
                self.assertIn(("500 ms", app.styles["red", False] | tui.BOLD),
                              [(text, attr) for y, x, text, attr in writes])

    def test_wrap_cells(self):
        self.assertEqual(tui.wrap_cells("a中文b\n\n1234", 3),
                         ["a中", "文b", "", "123", "4"])
        self.assertEqual(tui.wrap_cells("中文", 0), [])

    def test_switch_tun(self):
        app = self.app
        app.status = dict(running=True, pid=123, owner="agdb", mode="normal", is_root=True)
        app.index = 1
        for key in ("q", "Y", "\n", curses.KEY_DOWN):
            app.handle("\n")
            self.assertEqual(app.dialog, "确认")
            self.assertFalse(app.handle(key))
            self.assertEqual(app.dialog, "")
            app.pool.submit.assert_not_called()
        app.handle("\n")
        app.h, app.w = 24, 80
        with patch.object(app, "box"), patch.object(app, "put") as put:
            app.popup()
            self.assertIn("停止 agdb 的普通代理，并以 root 启动 TUN", put.call_args_list[0].args[2])
        app.status["pid"] = 456
        app.handle("y")
        app.pool.submit.assert_called_once_with(tui.panel.switch_core, "tun", 123, "agdb")
        app.job.result.side_effect = RuntimeError("旧内核已停止，新内核启动失败：配置错误")
        app.poll()
        self.assertIn("旧内核已停止", app.failure)
        with patch.object(app, "box") as box, patch.object(app, "put"):
            app.popup()
            self.assertEqual(box.call_args.kwargs["color"], "red")

    @patch("panel.project_owner")
    def test_root_switch_normal(self, lookup):
        app = self.app
        lookup.return_value.pw_name = "agdb"
        app.status = dict(running=True, pid=123, owner="root", mode="tun", is_root=True)
        app.index = 0
        for key in ("Y", "q", "\n", curses.KEY_DOWN):
            app.handle("\n")
            app.handle(key)
            self.assertIsNone(app.pending_switch)
            app.pool.submit.assert_not_called()
        app.handle("\n")
        app.h, app.w = 24, 80
        with patch.object(app, "box"), patch.object(app, "put") as put:
            app.popup()
            self.assertIn("停止 root 的 TUN，并以项目目录主人 agdb", put.call_args_list[0].args[2])
        app.handle("y")
        app.pool.submit.assert_called_once_with(tui.panel.switch_core, "normal", 123, "root",
                                                lookup.return_value)
        app.job.result.side_effect = RuntimeError("旧内核已停止，新内核启动失败：权限不足")
        app.poll()
        self.assertIn("旧内核已停止", app.failure)
        with patch.object(app, "box") as box, patch.object(app, "put"):
            app.popup()
            self.assertEqual(box.call_args.kwargs["color"], "red")

    def test_switch_normal(self):
        app = self.app
        app.status = dict(running=True, pid=123, owner="root", mode="tun", is_root=False)
        app.handle("\n")
        app.pool.submit.assert_not_called()
        app.handle("y")
        app.pool.submit.assert_called_once_with(tui.panel.switch_core, "normal", 123, "root")
        self.assertEqual(app.retry, (tui.panel.switch_core, ("normal", 123, "root")))

    def test_same_mode(self):
        app = self.app
        for i, mode in enumerate(("normal", "tun")):
            app.index = i
            app.status = dict(running=True, pid=123, owner="agdb", mode=mode, is_root=True)
            app.handle("\n")
            self.assertEqual(app.dialog, "")
            app.pool.submit.assert_called_with(tui.panel.start_core, mode)
            app.job = None

    def test_cleanup(self):
        app = self.app
        app.index = tui.ACTIONS.index("清理运行文件")
        for key in ("q", "\t", curses.KEY_UP, "Y"):
            app.handle("\n")
            self.assertEqual(app.dialog, "确认")
            self.assertFalse(app.handle(key))
            self.assertEqual(app.dialog, "")
            self.assertEqual((app.tab, app.index), ("状态", tui.ACTIONS.index("清理运行文件")))
            app.pool.submit.assert_not_called()
        app.handle("\n")
        app.handle("y")
        app.pool.submit.assert_called_once_with(tui.panel.clean_runtime)
        self.assertEqual(app.dialog, "")

    def test_failed_submission(self):
        app = self.app
        app.tab, app.index = "订阅", 1
        app.fields[1] = "/tmp/file"
        app.handle("\n")
        app.job.result.side_effect = ValueError("文件无效")
        app.poll()
        self.assertIn("文件无效", app.failure)
        app.handle("\t")
        self.assertFalse(app.failure)
        self.assertEqual((app.tab, app.index, app.fields[1]), ("订阅", 1, "/tmp/file"))

    def test_failure_during_search(self):
        app = self.app
        app.tab, app.dialog, app.value = "节点", "搜索", "香港"
        for key in ("q", curses.KEY_DOWN, "\n", "x"):
            app.notify("测速完成，无可用结果")
            self.assertTrue(app.failure)
            self.assertFalse(app.handle(key))
            self.assertFalse(app.failure)
            self.assertEqual((app.dialog, app.value), ("搜索", "香港"))
        for msg in ("处理中…", "已启动"):
            app.notify(msg)
            self.assertEqual(app.message, msg)
            self.assertFalse(app.failure)

    def test_small_failure_popup(self):
        app = self.app
        app.h, app.w = 8, 21
        app.notify("错误" * 20)
        body = []
        with patch.object(app, "box") as box, patch.object(app, "put") as put:
            for page in range(3):
                with patch("tui.time.monotonic", return_value=app.popup_start + page*5 + 1):
                    app.popup()
                self.assertEqual(box.call_args.kwargs["color"], "red")
                for call in put.call_args_list:
                    y, x, text = call.args[:3]
                    self.assertLess(y, app.h)
                    self.assertLess(x + tui.cells(text), app.w)
                    if y in (1, 2):
                        body.append(text)
                put.reset_mock()
        self.assertEqual("".join(body), app.failure)


class MeasurementTest(unittest.TestCase):
    def setUp(self):
        pool = tui.ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown)
        with patch("tui.palette", return_value={}), patch("panel.core_status", return_value={}):
            app = self.app = tui.App(None, pool)
        self.addCleanup(app.measure_pool.shutdown)
        app.tab, app.group = "节点", "甲"
        nodes = [{"country": "中国", "name": str(i)} for i in range(9)]
        app.groups = [{"name": group, "nodes": nodes} for group in "甲乙"]
        app.refilter()
        self.started = threading.Event()
        self.release = threading.Event()

        def delays(names):
            if names == ["8"]:
                self.started.set()
                if not self.release.wait(5):
                    raise TimeoutError()
            return {"results": [{"name": n, "delay": 10-int(n)} for n in names]}

        mock = patch("panel.test_delays", side_effect=delays)
        self.delays = mock.start()
        self.addCleanup(mock.stop)
        self.addCleanup(self.release.set)

    def start(self, key="t"):
        self.app.handle(key)
        self.assertTrue(self.started.wait(2))
        self.app.poll()
        return self.app.measurement

    @patch("panel.select_node")
    def test_switch_during_measurement(self, select):
        app = self.app
        measurement = self.start()
        for key in ("]", "/", "0", "\n", curses.KEY_RIGHT, "\n"):
            app.handle(key)
        app.job.result(timeout=2)
        app.poll()
        select.assert_called_once_with("乙", "0")
        self.assertIn("测速继续中", app.notice_text)
        self.assertEqual(app.groups[1]["now"], "0")
        self.assertFalse(measurement.done())
        self.assertEqual(app.delays["甲", "0"], 10)
        self.assertNotIn(("乙", "0"), app.delays)
        self.release.set()
        measurement.result(timeout=2)
        with patch("tui.snapshot", return_value=({}, [])):
            app.poll()
            app.refresh.result(timeout=2)
        self.assertEqual(app.delays["甲", "8"], 2)
        select.assert_called_once()

    @patch("panel.select_node", side_effect=ValueError("切换被拒绝"))
    def test_switch_failure(self, select):
        app = self.app
        measurement = self.start()
        app.handle("\n")
        app.job.exception(timeout=2)
        app.poll()
        self.assertIn("切换被拒绝", app.failure)
        self.assertFalse(measurement.done())

    @patch.object(tui.App, "proxy_terminal")
    def test_system_proxy_during_measurement(self, terminal):
        app = self.app
        measurement = self.start()
        progress = app.measure_status
        app.tab, app.index = "设置", len(tui.PORTS)
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)), \
                patch.dict("os.environ", TMUX=""):
            for key, enabled in (("\n", True), (curses.KEY_LEFT, False), (curses.KEY_RIGHT, True)):
                app.handle(key)
                job = app.job
                app.handle("\n")
                app.handle("t")
                self.assertIs(app.job, job)
                terminal.assert_not_called()
                self.assertEqual(job.result(timeout=2)["enabled"], enabled)
                app.poll()
                self.assertIsNone(app.job)
                self.assertIn("已开启" if enabled else "已关闭", app.notice_text)
                self.assertEqual(app.measure_status, progress)
                self.assertIs(app.measurement, measurement)
                self.assertFalse(measurement.done())
            app.handle("t")
            terminal.assert_called_once_with()
        self.release.set()
        measurement.result(timeout=2)
        with patch("tui.snapshot", return_value=({}, [])):
            app.poll()
            app.refresh.result(timeout=2)
        self.assertIsNone(app.measurement)
        self.assertIn("测速完成", app.measure_status)
        self.assertIn("已开启", app.notice_text)

    @patch("tui.snapshot", return_value=({"running": False}, []))
    @patch("panel.select_node")
    def test_inline_fastest(self, select, snapshot):
        self.check_inline("f")

    @patch("tui.snapshot", return_value=({"running": False}, []))
    def test_inline_measure(self, snapshot):
        self.check_inline("t")

    def check_inline(self, key):
        app = self.app
        app.screen = Mock()
        app.screen.getmaxyx.return_value = 24, 80
        app.styles = tui.palette(False)
        app.status = {"running": False}
        for node in app.rows:
            node["delay"] = None
        app.toast, app.popup = Mock(), Mock()
        measurement = self.start(key)
        self.assertEqual(app.measure_status, "测速中 8/9")
        app.draw()
        self.release.set()
        measurement.result(timeout=2)
        app.poll()
        if key == "f":
            app.draw()
            app.job.result(timeout=2)
            app.poll()
        app.draw()
        self.assertIn("测速完成", app.measure_status)
        self.assertIn("最快", app.measure_status)
        self.assertEqual((app.failure, app.dialog, app.notice_until), ("", "", 0))
        app.toast.assert_not_called()
        app.popup.assert_not_called()

    def test_repeat_and_busy(self):
        app = self.app
        measurement = self.start()
        for key in "ttf":
            app.handle(key)
            self.assertIs(app.measurement, measurement)
            self.assertFalse(app.auto_select)
        for app.tab in ("状态", "订阅", "设置"):
            app.fields[0] = "url"
            app.handle("\n")
            self.assertIsNone(app.job)
            self.assertIn("稍后重试", app.notice_text)

    @patch("panel.select_node")
    def test_fastest_after_manual(self, select):
        app = self.app
        measurement = self.start("f")
        manual = threading.Event()
        self.addCleanup(manual.set)
        select.side_effect = lambda group, name: manual.wait(5)
        app.handle("\n")
        self.release.set()
        measurement.result(timeout=2)
        app.poll()
        self.assertIs(app.measurement, measurement)
        manual.set()
        app.job.result(timeout=2)
        app.poll()
        self.assertIn("f 会为 甲", app.notice_text)
        app.job.result(timeout=2)
        self.assertEqual([c.args for c in select.call_args_list], [("甲", "0"), ("甲", "8")])


class ModeMatrixTest(unittest.TestCase):
    @patch("panel.project_owner")
    @patch("panel.core_status", return_value={})
    @patch("tui.palette")
    def test_matrix(self, palette, status, owner):
        for root in (False, True):
            for current in (None, "normal", "tun"):
                for index, mode in enumerate(("normal", "tun")):
                    with self.subTest(root=root, current=current, mode=mode):
                        app = tui.App(Mock(), Mock())
                        user = "root" if current == "tun" else "agdb"
                        app.status = dict(running=bool(current), mode=current, is_root=root,
                                          pid=123 if current else None, owner=user if current else None)
                        app.index = index
                        app.handle("\n")
                        submit = app.pool.submit
                        if current and current != mode:
                            self.assertEqual(app.dialog, "确认")
                            submit.assert_not_called()
                            app.handle("y")
                            if not root and mode == "tun":
                                submit.assert_called_once_with(tui.panel.sudo_tun, 123, user)
                            else:
                                extra = [owner.return_value] if root and mode == "normal" else []
                                submit.assert_called_once_with(tui.panel.switch_core, mode, 123, user, *extra)
                        elif not current and not root and mode == "tun":
                            submit.assert_called_once_with(tui.panel.sudo_tun)
                            self.assertEqual(app.retry, (tui.panel.sudo_tun, ()))
                        else:
                            self.assertFalse(app.dialog)
                            submit.assert_called_once_with(tui.panel.start_core, mode)

    @patch("tui.palette")
    @patch("panel.core_status", return_value={})
    @patch("tui.curses")
    @patch("panel.pid_alive", return_value=True)
    @patch("panel.stop_core")
    @patch("panel.start_core")
    @patch("panel.subprocess.run")
    def test_auth(self, run, start, stop, alive, terminal, status, palette):
        for code in (1, KeyboardInterrupt(), 0):
            run.reset_mock()
            run.side_effect = [Mock(returncode=1, stderr="sudo: a password is required"),
                               code if isinstance(code, KeyboardInterrupt) else Mock(returncode=code),
                               Mock(returncode=0, stdout='{"ok":true,"message":"已启动"}')]
            with tui.ThreadPoolExecutor(max_workers=1) as pool:
                app = tui.App(Mock(), pool)
                app.status = dict(running=True, mode="normal", pid=123, owner="agdb", is_root=False)
                app.index = 1
                app.handle("\n")
                app.handle("y")
                app.job.exception(timeout=2)
                app.poll()
                self.assertEqual(run.call_args_list[1].args[0], ["sudo", "-v"])
                if code:
                    self.assertIn("旧内核尚未停止", app.failure)
                    self.assertEqual(run.call_count, 2)
                else:
                    app.job.result(timeout=2)
                    app.poll()
                    self.assertEqual(run.call_args_list[0], run.call_args_list[2])
                    self.assertFalse(app.failure)
                stop.assert_not_called()
                start.assert_not_called()

    @patch("tui.curses")
    def test_badges(self, terminal):
        terminal.COLORS, terminal.COLOR_PAIRS = 8, 64
        terminal.color_pair.side_effect = lambda i: i
        styles = tui.palette()
        for mode, fg, bg in (("normal", terminal.COLOR_BLACK, terminal.COLOR_YELLOW),
                             ("tun", terminal.COLOR_WHITE, terminal.COLOR_MAGENTA)):
            terminal.init_pair.assert_any_call(styles[mode + "_badge", False], fg, bg)

    @patch("tui.curses")
    def test_badges_with_limited_color_pairs(self, terminal):
        terminal.COLORS, terminal.COLOR_PAIRS = 8, 8
        terminal.color_pair.side_effect = lambda i: i << 8
        styles = tui.palette()
        self.assertEqual(styles["normal_badge", False], styles["yellow", False] | tui.REV)
        self.assertEqual(styles["tun_badge", False], styles["normal", True])

    @patch("panel.core_status", return_value={})
    @patch("tui.palette")
    def test_header_badges(self, palette, status):
        app = tui.App(Mock(), Mock())
        app.start = 2
        for mode, owner, label in (("normal", "agdb", "普通"), ("tun", "root", "TUN")):
            app.status = dict(running=True, pid=123, mode=mode, owner=owner)
            with patch.object(app, "put", return_value=1) as put:
                app.header("rule")
                self.assertEqual(put.call_args_list[1].args[2:],
                                 (" 运行中 ", "green", tui.BOLD | tui.REV))
                self.assertEqual(put.call_args_list[2].args[2:],
                                 (f" {label}（{owner}） ", mode + "_badge", tui.BOLD))


class RenderTest(unittest.TestCase):
    def test_log_tail(self):
        for glyph in ("中", "😀", "界\u0301"):
            self.assertEqual(tui.log_tail("a"+glyph+"b", 2), " b")
            self.assertEqual(tui.log_tail("a"+glyph+"b", 3), "b")
            self.assertEqual(tui.clip("a"+glyph+"b", 2), "a")

    @patch.dict("os.environ", NO_COLOR="1")
    @patch("panel.core_status", return_value={"running": False, "run_mode": "rule"})
    def test_log_scroll(self, status):
        screen = Mock()
        screen.getmaxyx.return_value = 10, 40
        app = tui.App(screen, None)
        self.addCleanup(app.measure_pool.shutdown)
        app.tab = "日志"
        app.logs = ["短", "a"*7 + "😀" + "中"*20 + "END"]
        app.index = 1
        app.draw()
        for key, expected in ((curses.KEY_RIGHT, 8), ("l", 16), ("h", 8),
                              (curses.KEY_LEFT, 0), ("h", 0)):
            app.handle(key)
            self.assertEqual(app.log_offset, expected)
        for _ in range(5):
            app.handle("l")
        self.assertEqual(app.log_offset, 52-34)
        screen.reset_mock()
        app.draw()
        writes = [call.args for call in screen.addstr.call_args_list]
        self.assertIn((4, 3, " "+"中"*15+"END", app.styles["normal", True]), writes)
        self.assertIn("横滚 18", "".join(v[2] for v in writes))
        footer = "".join(v[2] for v in writes if v[0] == 9)
        self.assertIn("←→/hl 横滚", footer)
        self.assertIn("q 退出", footer)
        app.logs = ["x"*37]
        self.assertEqual(app.log_offset, 3)
        with patch("panel.tail_log", return_value="短"):
            app.handle("r")
        self.assertEqual(app.log_offset, 0)
        app.tab, app.index = "状态", 4
        with patch.object(app, "submit") as submit:
            for key, step in ((curses.KEY_LEFT, -1), (curses.KEY_RIGHT, 1)):
                app.handle(key)
                submit.assert_called_with(tui.panel.set_mode, tui.cycle(tuple(tui.MODES), "rule", step))

    @patch("tui.curses")
    def test_selection(self, terminal):
        terminal.COLORS, terminal.COLOR_PAIRS = 8, 64
        terminal.color_pair.side_effect = lambda i: i << 8
        styles = tui.palette()
        for key in ("normal", "dim", "cyan", "green", "yellow", "red"):
            attr = styles[key, True]
            self.assertTrue(attr & tui.BOLD)
            self.assertFalse(attr & (tui.DIM | tui.REV))
            terminal.init_pair.assert_any_call((attr ^ tui.BOLD) >> 8,
                                               terminal.COLOR_WHITE, terminal.COLOR_BLUE)

    @patch.dict("os.environ", NO_COLOR="1")
    @patch("panel.core_status", return_value={"running": False})
    @patch("panel.system_proxy_status", return_value={"enabled": False, "root": True, "port": 7890})
    def test_frames(self, proxy, status):
        screen = Mock()
        app = tui.App(screen, None)
        self.addCleanup(app.measure_pool.shutdown)
        app.refilter()
        app.rows = [dict(name="节点"*80, country="中国", delay=10)] * 90
        app.logs = ["日志"*80] * 90
        for h, w in ((45, 160), (24, 80), (10, 40)):
            screen.getmaxyx.return_value = h, w
            start = 3 if h >= 14 else 2
            width = min(116, w-1)
            for app.tab in tui.TABS:
                with self.subTest(tab=app.tab, size=(h, w)), patch.object(app, "box", wraps=app.box) as box:
                    screen.reset_mock()
                    app.index = len(app.items())-1
                    app.draw()
                    self.assertEqual(box.call_args_list[0].args[:4], (start, 0, h-start-2, width))
                    writes = [call.args for call in screen.addstr.call_args_list]
                    for y, x, part, _ in writes:
                        self.assertTrue(0 <= y < h and 0 <= x and x+tui.cells(part) < w)
                    if app.tab in ("节点", "日志"):
                        self.assertEqual(app.top, 90-app.height)
                        self.assertIn((h-4, width-2, "█"), [v[:3] for v in writes])

    def test_site_display(self):
        for result, prefix, tone in (
            (tui.site_result(200, 100), "✓ 可达", "green"),
            (tui.site_result(200, 300), "✓ 可达", "yellow"),
            (tui.site_result(200, 800), "✓ 可达", "red"),
            (tui.site_result(302, 20), "! 非200", "yellow"),
            (tui.site_result(404, 20), "✗ 异常", "red"),
            (tui.site_result(421, 20), "✗ 异常", "red"),
            (tui.site_result(503, 20), "✗ 异常", "red"),
            (tui.site_result(403, 23), "! 受限", "yellow"),
            (tui.site_result(reason="超时"), "✗ 失败", "red"),
        ):
            self.assertEqual(tui.site_display(*result), result)
            if prefix != "✓ 可达":
                self.assertNotIn("可达", result[0])
            label, color = tui.site_display(*result, compact=True)
            self.assertTrue(label.startswith(prefix))
            self.assertEqual(color, tone)
            self.assertLessEqual(tui.cells(label), 20)

    def test_log_level(self):
        for line, color in (('time="12:05" level=warning msg="timeout"', "yellow"),
                            ("[INFO] error count: 0", "green"), ("WARN 重试", "yellow"),
                            ("level=error", "red"), ("连接中", "normal")):
            self.assertEqual(tui.log_level(line), color)

    def test_combining_width(self):
        self.assertEqual(tui.cells("中e\u0301文"), 5)
        self.assertEqual(tui.clip("中e\u0301文", 3), "中e\u0301")

    @patch.dict("os.environ", NO_COLOR="1")
    @patch("panel.core_status", return_value=dict(running=False))
    @patch("panel.system_proxy_status", return_value=dict(enabled=False))
    def test_wide_layout(self, proxy, status):
        screen = Mock()
        app = tui.App(screen, None)
        self.addCleanup(app.measure_pool.shutdown)
        app.refilter()
        for width in (160, 240):
            screen.reset_mock()
            screen.getmaxyx.return_value = 45, width
            app.draw()
            writes = [call.args for call in screen.addstr.call_args_list]
            tabs = [(x, text, attr) for y, x, text, attr in writes if y == app.start-1]
            self.assertEqual([text.strip() for _, text, _ in tabs], list(tui.TABS))
            self.assertEqual(tabs[0][0], 1)
            for i, (x, text, attr) in enumerate(tabs):
                self.assertTrue(text.startswith(" ") and text.endswith(" "))
                self.assertTrue(attr & tui.BOLD)
                self.assertEqual(bool(attr & tui.REV), i == 0)
                if i:
                    left, label, _ = tabs[i-1]
                    self.assertEqual(x-left-tui.cells(label), 2)

            top = next(y for y, _, text, _ in writes if text.strip() == "内核操作")
            actions = [(y, x) for y, x, text, _ in writes if x == 5 and text.startswith(tui.ACTIONS)]
            self.assertEqual(actions, [(top+8+i, 5) for i in range(len(tui.ACTIONS))])
            self.assertIn((42, 116), [(y, tui.cells(text)) for y, x, text, _ in writes
                                         if x == 0 and text.startswith("╰")])
            self.assertTrue(all(x+tui.cells(text) <= 116 for _, x, text, _ in writes))
            self.assertIn((top+8, 26), [(y, x) for y, x, text, _ in writes
                                        if text.startswith("│ 使用本地")])

    @patch.dict("os.environ", NO_COLOR="1")
    @patch("tui.curses.init_pair")
    @patch("panel.core_status", return_value=dict(running=False))
    @patch("panel.system_proxy_status", return_value=dict(enabled=False))
    def test_dashboard(self, proxy, status, init_pair):
        screen = Mock()
        app = tui.App(screen, None)
        self.addCleanup(app.measure_pool.shutdown)
        app.refilter()
        for h, w in ((10, 40), (24, 80), (45, 160)):
            screen.getmaxyx.return_value = h, w
            for index, action in enumerate(tui.ACTIONS):
                screen.reset_mock()
                app.index = index
                app.draw()
                lines = []
                for (y, x, part, _), _ in screen.addstr.call_args_list:
                    self.assertTrue(0 <= y < h)
                    self.assertLess(x + tui.cells(part), w)
                    lines.append(part)
                text = "".join(lines)
                for label in (*tui.TABS, action, "系统代理", str(tui.panel.CONTROLLER_PORT)):
                    self.assertIn(label, text)
        init_pair.assert_not_called()
