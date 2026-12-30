import curses
import unittest
from concurrent.futures import Future
from unittest.mock import Mock, patch
from urllib.error import URLError

import tui


class SiteTests(unittest.TestCase):
    def test_sites(self):
        self.assertEqual(tui.TABS, ("状态", "节点", "订阅", "测试", "设置", "日志"))
        self.assertEqual(len(dict(tui.SITES)), 10)
        self.assertEqual(dict(tui.SITES)["Claude"], "https://claude.ai")
        self.assertTrue(all(url.startswith("https://") for _, url in tui.SITES))

    def test_results(self):
        self.assertEqual(tui.site_class(None), "fail")
        self.assertEqual(tui.site_class(404), "ok")
        self.assertEqual(tui.site_class(403), "blocked")
        self.assertEqual(tui.site_result(403, 150), ("150 ms HTTP 403 可达但受限", "yellow"))
        self.assertEqual(tui.site_result(200, 149)[1], "green")
        self.assertEqual(tui.site_result(200, 401)[1], "red")

    @patch("tui.panel.MIXED_PORT", 8123)
    @patch("urllib.request.proxy_bypass", return_value=True)
    @patch("urllib.request.HTTPSHandler.https_open")
    def test_proxy(self, send, bypass):
        send.return_value.__enter__.return_value.status = 403
        result, _ = tui.probe_site("https://chatgpt.com")
        self.assertIn("HTTP 403 可达但受限", result)
        request, = send.call_args[0]
        self.assertEqual(request.host, "127.0.0.1:8123")
        self.assertEqual(request._tunnel_host, "chatgpt.com")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.timeout, 8)
        send.side_effect = URLError(TimeoutError())
        self.assertEqual(tui.probe_site("https://x.com"), ("失败：超时", "red"))

    @patch("tui.palette", return_value={})
    @patch("panel.core_status", return_value={"running": False})
    def test_controls_and_progress(self, status, palette):
        pool = Mock()
        pool.submit.side_effect = lambda *args: Future()
        app = tui.App(None, None, pool)
        app.due = float("inf")
        app.height = 10
        for _ in range(3):
            app.handle("\t")
        self.assertEqual(app.items(), tui.SITES)
        app.handle(curses.KEY_DOWN)
        app.handle("\n")
        self.assertIn("内核未运行", app.results["GitHub"][0])
        pool.submit.assert_not_called()
        app.status["running"] = True
        app.handle("\n")
        pool.submit.assert_called_once_with(tui.probe_site, "https://github.com")
        app.handle("t")
        self.assertEqual(len(app.pending), len(tui.SITES))
        app.pending["Apple"].set_result(tui.site_result(200, 50))
        app.poll()
        self.assertIn("HTTP 200", app.results["Apple"][0])
        self.assertIn("测试中", app.results["GitHub"][0])
        app.handle("r")
        self.assertEqual(pool.submit.call_count, len(tui.SITES) + 1)
