import base64
import curses
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import Mock, patch

import panel
import tui


class FetchSubscriptionTest(unittest.TestCase):
    url = "https://a.example/sub"

    def error(self, code):
        return HTTPError(self.url, code, "rejected", {}, BytesIO())

    @patch("panel.urllib.request.build_opener")
    def test_user_agent_order_and_traffic(self, build):
        agents = ["clash.meta/v1.19.32", "ClashforWindows/0.20.39", "clash-verge/v2.4.2"]
        for codes in ([], [403], [403, 406]):
            with self.subTest(codes=codes):
                request = build.return_value.open
                request.reset_mock()
                body = base64.b64encode(b"trojan://pw@a.example:443#NodeA") if codes else b"proxies: []"
                response = BytesIO(body)
                response.headers = {"subscription-userinfo": "upload=1; download=2; total=10; expire=99"}
                request.side_effect = [self.error(code) for code in codes] + [response]
                raw, traffic = panel.fetch_subscription(self.url)
                self.assertEqual([args[0].get_header("User-agent") for args, _ in request.call_args_list],
                                 agents[:len(codes) + 1])
                self.assertIn("NodeA" if codes else "proxies: []", panel.normalize_subscription(raw))
                self.assertEqual(traffic, dict(upload=1, download=2, total=10, expire=99))

    @patch("panel.urllib.request.build_opener")
    @patch("panel.port_open", return_value=False)
    def test_stop_on_last_attempt_or_other_error(self, reachable, build):
        for codes in ([406, 403, 403], [403, 500], [404]):
            with self.subTest(codes=codes):
                reachable.reset_mock()
                request = build.return_value.open
                request.reset_mock()
                errors = [self.error(code) for code in codes]
                request.side_effect = errors
                with self.assertRaises(HTTPError) as raised:
                    panel.fetch_subscription(self.url)
                self.assertIs(raised.exception, errors[-1])
                self.assertEqual(request.call_count, len(codes))
                raised.exception.close()
                if codes[-1] == 403:
                    reachable.assert_called_once_with(panel.MIXED_PORT)
                else:
                    reachable.assert_not_called()

    @patch("panel.MIXED_PORT", 17890)
    @patch("panel.port_open", return_value=True)
    @patch("panel.urllib.request.build_opener")
    def test_proxy_restarts_agent_chain(self, build, reachable):
        response = BytesIO(b"proxies: []")
        response.headers = {"subscription-userinfo": "upload=1; download=2; total=10"}
        request = build.return_value.open
        request.side_effect = [self.error(c) for c in (403, 403, 406, 406, 403)] + [response]
        raw, traffic = panel.fetch_subscription(self.url)
        self.assertEqual(raw, "proxies: []")
        self.assertEqual(traffic["total"], 10)
        reachable.assert_called_once_with(17890)
        proxy = "http://127.0.0.1:17890"
        self.assertEqual([call.args[0].proxies for call in build.call_args_list],
                         [{}, {"http": proxy, "https": proxy}])
        self.assertEqual([call.args[0].get_header("User-agent") for call in request.call_args_list],
                         list(panel.SUBSCRIPTION_USER_AGENTS) * 2)

    @patch("panel.port_open", return_value=True)
    @patch("panel.urllib.request.build_opener")
    def test_proxy_failure_preserves_connection_error(self, build, reachable):
        original = ConnectionRefusedError("direct connection refused")
        request = build.return_value.open
        request.side_effect = [original] + [self.error(403) for _ in range(3)]
        with self.assertRaises(ConnectionRefusedError) as raised:
            panel.fetch_subscription(self.url)
        self.assertIs(raised.exception, original)
        self.assertEqual(request.call_count, 4)
        self.assertEqual(build.call_count, 2)

    @patch("panel.port_open", return_value=True)
    @patch("panel.urllib.request.build_opener")
    def test_proxy_timeout_preserves_last_direct_http_error(self, build, reachable):
        original = self.error(403)
        self.addCleanup(original.close)
        request = build.return_value.open
        request.side_effect = [self.error(403), self.error(406), original, TimeoutError()]
        with self.assertRaises(HTTPError) as raised:
            panel.fetch_subscription(self.url)
        self.assertIs(raised.exception, original)
        self.assertEqual(request.call_count, 4)


class SubscriptionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for key, filename in (("SUB_FILE", "subscription.url"), ("CONFIG", "config.yaml"),
                              ("TUN_CONFIG", "config-tun.yaml"), ("PID_FILE", "clash.pid")):
            self.replace(key, str(self.root / filename))
        self.replace("effective_pid", None)
        self.fetch = self.replace("fetch_subscription", ("trojan://pw@a.example:443#A", None))

    def replace(self, key, value):
        target = patch.object(panel, key, value) if isinstance(value, str) else patch.object(panel, key, return_value=value)
        self.addCleanup(target.stop)
        return target.start()

    def test_migrate_once(self):
        legacy = Path(panel.SUB_FILE)
        legacy.write_text("https://a.example/path?token=test\n")
        state = panel.load_subscriptions()
        first, = state["subscriptions"]
        self.assertEqual(first["name"], "a.example")
        self.assertEqual(state["active_id"], first["id"])
        self.assertFalse(legacy.exists())
        self.assertEqual(panel.load_subscriptions(), state)
        self.assertEqual((self.root / "subscriptions.json").stat().st_mode & 0o777, 0o600)

    def add_two(self):
        for domain in ("a", "b"):
            panel.manage_subscription("add", url=f"https://{domain}.example/sub")
        a, b = panel.load_subscriptions()["subscriptions"]
        return a["id"], b["id"]

    def files(self):
        return {p.name: p.read_bytes() for p in self.root.iterdir()}

    def test_switch_and_refresh(self):
        a, b = self.add_two()
        before = self.files()
        traffic = panel.parse_traffic("upload=2;download=3;total=10;expire=99")
        self.fetch.return_value = ("trojan://pw@b.example:443#B", traffic)
        with patch("panel.time.time", return_value=100):
            panel.manage_subscription("refresh", b)
        state = panel.load_subscriptions()
        self.assertEqual(state["active_id"], a)
        self.assertEqual(state["subscriptions"][1]["traffic"], traffic)
        self.assertEqual(state["subscriptions"][1]["updated"], 100)
        for config in ("config.yaml", "config-tun.yaml"):
            self.assertEqual(self.files()[config], before[config])
        panel.manage_subscription("switch", b)
        self.assertEqual(panel.load_subscriptions()["active_id"], b)
        for filename in (panel.CONFIG, panel.TUN_CONFIG):
            self.assertIn("b.example", Path(filename).read_text())
            self.assertIn("fake-ip", Path(filename).read_text())
        self.fetch.return_value = ("trojan://pw@c.example:443#C", None)
        panel.manage_subscription("refresh", b)
        self.assertIn("c.example", Path(panel.CONFIG).read_text())
        self.assertIsNone(panel.load_subscriptions()["subscriptions"][1]["traffic"])

    def test_edit_and_delete(self):
        a, b = self.add_two()
        with self.assertRaises(ValueError):
            panel.manage_subscription("delete", a)
        panel.manage_subscription("rename", b, "备用")
        self.assertEqual(panel.load_subscriptions()["subscriptions"][1]["name"], "备用")
        panel.manage_subscription("delete", b)
        self.assertEqual(len(panel.load_subscriptions()["subscriptions"]), 1)

    def test_local_card(self):
        online, _ = self.add_two()
        raw = "trojan://pw@local.example:443#Local"
        local = panel.import_local(raw, "离线")["imported_id"]
        state = panel.load_subscriptions()
        self.assertEqual(state["active_id"], local)
        self.assertEqual(state["subscriptions"][-1]["source"], "local")
        path = self.root / "subscriptions-cache" / (local + ".yaml")
        self.assertEqual(path.read_text(), raw)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        panel.manage_subscription("switch", online)
        self.fetch.reset_mock()
        with self.assertRaisesRegex(ValueError, "重新本地导入"):
            panel.manage_subscription("refresh", local)
        panel.manage_subscription("link", local, url="https://local.example/sub")
        with patch("panel.effective_pid", return_value=42), patch("panel.pid_mode", return_value="tun"), patch("panel.restart_core") as restart:
            panel.manage_subscription("switch", local)
            restart.assert_called_once_with("tun")
        self.fetch.assert_not_called()
        for config in (panel.CONFIG, panel.TUN_CONFIG):
            self.assertIn("local.example", Path(config).read_text())
            self.assertIn("fake-ip", Path(config).read_text())
        panel.manage_subscription("switch", online)
        before = Path(panel.CONFIG).read_bytes()
        panel.manage_subscription("refresh", local)
        self.assertEqual(path.read_text(), self.fetch.return_value[0])
        self.assertEqual(Path(panel.CONFIG).read_bytes(), before)
        self.assertEqual(panel.load_subscriptions()["active_id"], online)
        with patch("panel.save_subscriptions", side_effect=OSError("写入失败")):
            with self.assertRaises(OSError):
                panel.manage_subscription("delete", local)
        self.assertEqual(path.read_text(), self.fetch.return_value[0])
        panel.manage_subscription("delete", local)
        self.assertFalse(path.exists())
        self.assertEqual(len(panel.load_subscriptions()["subscriptions"]), 2)

    def test_local_refresh(self):
        raw = "trojan://pw@local.example:443#Local"
        local = panel.import_local(raw, url="https://local.example/sub")["imported_id"]
        path = panel.local_cache_path(local)
        before = panel.load_subscriptions()
        self.fetch.side_effect = [TimeoutError(), ("", None)]
        for error in (RuntimeError, ValueError):
            with self.assertRaisesRegex(error, "保留本地缓存"):
                panel.manage_subscription("refresh", local)
            self.assertEqual(path.read_text(), raw)
            self.assertEqual(panel.load_subscriptions(), before)
        self.fetch.side_effect = None
        updated = "trojan://pw@new.example:443#New"
        traffic = panel.parse_traffic("upload=1;download=2;total=3")
        self.fetch.return_value = updated, traffic
        panel.manage_subscription("refresh", local)
        self.assertEqual(path.read_text(), updated)
        self.assertEqual(panel.load_subscriptions()["subscriptions"][0]["traffic"], traffic)
        self.assertIn("new.example", Path(panel.CONFIG).read_text())

    def test_local_restart_rollback(self):
        raw = "trojan://pw@local.example:443#Local"
        local = panel.import_local(raw, url="https://local.example/sub")["imported_id"]
        before = panel.load_subscriptions()
        panel.effective_pid.side_effect = [42, None]
        with patch("panel.pid_mode", return_value="tun"), patch("panel.restart_core", side_effect=RuntimeError("重启失败")), patch("panel.start_core"):
            with self.assertRaisesRegex(RuntimeError, "重启失败"):
                panel.manage_subscription("refresh", local)
        self.assertEqual(panel.local_cache_path(local).read_text(), raw)
        self.assertEqual(panel.load_subscriptions(), before)
        self.assertIn("local.example", Path(panel.CONFIG).read_text())

    @patch("tui.palette", return_value={})
    @patch("panel.core_status", return_value={})
    def test_import_dialog_and_download_hint(self, status, palette):
        pool = Mock()
        app = tui.App(None, pool)
        self.addCleanup(app.measure_pool.shutdown)
        app.tab = "订阅"
        path = self.root / "本地.yaml"
        path.write_text("trojan://pw@local.example:443#Local")
        pool.submit.return_value.result.return_value = tui.import_file(path)
        for key in "l" + str(path) + "\n":
            app.handle(key)
        pool.submit.assert_called_with(tui.import_file, str(path))
        app.poll()
        self.assertEqual(app.dialog, "本地订阅名称")
        self.assertEqual(app.value, path.name)
        app.handle("\x1b")
        app.handle("u")
        self.assertEqual(app.dialog, "本地订阅链接")
        self.fetch.side_effect = TimeoutError()
        with self.assertRaisesRegex(RuntimeError, "本地导入"):
            panel.manage_subscription("add", url="https://blocked.example")

    def test_failed_download_and_parse(self):
        a, b = self.add_two()
        before = self.files()
        self.fetch.side_effect = [TimeoutError(), TimeoutError(), ("", None)]
        for action, target in (("switch", b), ("refresh", a), ("switch", b)):
            with self.assertRaises((TimeoutError, ValueError)):
                panel.manage_subscription(action, target)
            self.assertEqual(before, self.files())

    def test_restart_failure(self):
        a, b = self.add_two()
        before = self.files()
        self.fetch.return_value = ("trojan://pw@b.example:443#B", None)
        panel.effective_pid.side_effect = [42, None]
        with patch("panel.pid_mode", return_value="tun"), patch("panel.restart_core", side_effect=RuntimeError("重启失败")), patch("panel.start_core") as start:
            with self.assertRaisesRegex(RuntimeError, "重启失败"):
                panel.manage_subscription("switch", b)
            start.assert_called_once_with("tun")
        self.assertEqual(before, self.files())

    def test_traffic(self):
        for header in (None, "", "total=0;download=1;upload=2", "upload=x;download=2;total=4"):
            self.assertIsNone(panel.parse_traffic(header))
        data = panel.parse_traffic(" Download = 2147483648; upload=1073741824; total=4294967296; expire=2000000000")
        self.assertEqual(data["expire"], 2000000000)
        self.assertIn("3GB/4GB", tui.traffic_line(data))

    @patch("tui.palette", return_value={})
    @patch("panel.core_status", return_value={})
    def test_card_keys(self, status, palette):
        a, b = self.add_two()
        app = tui.App(None, None)
        self.addCleanup(app.measure_pool.shutdown)
        app.tab = "订阅"
        app.submit = Mock()
        app.handle(curses.KEY_DOWN)
        app.handle("r")
        app.submit.assert_called_with(panel.manage_subscription, "refresh", b)
        app.handle("\n")
        app.submit.assert_called_with(panel.manage_subscription, "switch", b)
        app.handle("d")
        app.handle("y")
        app.submit.assert_called_with(panel.manage_subscription, "delete", b)
        for key in "ahttps://c.example/q?d=r\n\n":
            app.handle(key)
        app.submit.assert_called_with(panel.manage_subscription, "add", None, "c.example", "https://c.example/q?d=r")

    @patch("tui.palette", return_value={})
    @patch("panel.core_status", return_value={})
    def test_card_layout(self, status, palette):
        self.add_two()
        app = tui.App(None, None)
        self.addCleanup(app.measure_pool.shutdown)
        app.tab = "订阅"
        app.subscriptions[0]["traffic"] = panel.parse_traffic("upload=0;download=1073741824;total=2147483648")
        app.put = Mock()
        app.start, app.h, app.w = 3, 24, 80
        app.form()
        lines = [call.args[2] for call in app.put.call_args_list]
        self.assertIn("https://a.example/sub", lines)
        self.assertIn("https://b.example/sub", lines)
        self.assertEqual(sum("激活中" in line for line in lines), 1)
        self.assertEqual(sum("GB/" in line for line in lines), 1)
        for height in range(10, 25):
            app.h, app.w = height, 40
            for app.index in range(4):
                app.put.reset_mock()
                app.form()
                self.assertTrue(all(3 <= call.args[0] < height-2 for call in app.put.call_args_list))
                self.assertIn("▶", [call.args[2] for call in app.put.call_args_list])

    def test_storage_failure_rolls_back_configs(self):
        _, b = self.add_two()
        before = self.files()
        self.fetch.return_value = ("trojan://pw@b.example:443#B", None)
        with patch("panel.save_subscriptions", side_effect=OSError("写入失败")):
            with self.assertRaises(OSError):
                panel.manage_subscription("switch", b)
        self.assertEqual(before, self.files())


class DownloadTest(unittest.TestCase):
    @patch("urllib.request.build_opener")
    def test_userinfo_response(self, opener):
        from email.message import Message
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b"proxies: []"
        response.headers = Message()
        response.headers["Subscription-Userinfo"] = "upload=2; download=5; total=10"
        raw, traffic = panel.fetch_subscription("https://a.example/sub")
        self.assertEqual(raw, "proxies: []")
        self.assertEqual(traffic, dict(upload=2, download=5, total=10, expire=None))
        self.assertEqual(opener.call_args.args[0].proxies, {})
