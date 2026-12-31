#!/usr/bin/env python3
"""面板离线逻辑测试：python3 -m unittest discover -s tests -v"""
import base64
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("CLASH_DIR", tempfile.mkdtemp(prefix="clash-panel-test-"))
import panel  # noqa: E402


class NodeTest(unittest.TestCase):
    @patch("panel.controller_api")
    def test_exclude_global(self, api):
        api.return_value = {"proxies": {
            "GLOBAL": {"type": "Selector", "all": ["香港"]},
            "🚀节点选择": {"type": "Selector", "all": ["GLOBAL", "香港"]},
            "香港": {"type": "Vmess"},
        }}
        groups = panel.list_nodes()["groups"]
        self.assertEqual([g["name"] for g in groups], ["🚀节点选择"])
        self.assertEqual([n["name"] for n in groups[0]["nodes"]], ["香港"])


class PortTest(unittest.TestCase):
    def test_port_range(self):
        for value in ("1", "65535", "017890", "", "0", "-1", "65536", "1.5", "abc"):
            with self.subTest(value=value), patch.dict(os.environ, CLASH_MIXED_PORT=value):
                if value in ("1", "65535", "017890"):
                    self.assertEqual(panel.env_port("CLASH_MIXED_PORT", 7890), int(value))
                else:
                    with self.assertRaisesRegex(SystemExit, "CLASH_MIXED_PORT"):
                        panel.env_port("CLASH_MIXED_PORT", 7890)

    def test_startup_and_finalize(self):
        for mixed, controller in ((7890, 9090), (17890, 19090)):
            env = os.environ.copy()
            for key in ("CLASH_MIXED_PORT", "CLASH_CONTROLLER_PORT"):
                env.pop(key, None)
            if mixed != 7890:
                env.update(CLASH_MIXED_PORT=str(mixed), CLASH_CONTROLLER_PORT=str(controller))
            output = subprocess.check_output([sys.executable, "-c", r"""
import panel
for tun in (False, True):
    print(panel.finalize_yaml("mixed-port: 1234\nexternal-controller: localhost:5678\n", tun))
print(panel.CONTROLLER)
"""], cwd=os.path.dirname(panel.__file__), env=env, text=True)
            self.assertEqual(output.splitlines().count(f"mixed-port: {mixed}"), 2)
            self.assertEqual(output.splitlines().count(
                f"external-controller: 127.0.0.1:{controller}"), 2)
            self.assertIn(f"http://127.0.0.1:{controller}", output)


class SubscriptionTest(unittest.TestCase):
    def assert_dns(self, config):
        lines = config.splitlines()
        self.assertEqual(lines.count("dns:"), 1)
        self.assertIn("  respect-rules: true", lines)
        for key in ("nameserver", "proxy-server-nameserver"):
            start = lines.index(f"  {key}:") + 1
            self.assertEqual(lines[start:start + 2], [
                '    - "https://8.8.8.8/dns-query"',
                '    - "https://1.1.1.1/dns-query"',
            ])
            self.assertFalse(lines[start + 2].startswith("    -"))
        self.assertIn('  default-nameserver:\n    - "223.5.5.5"\n    - "119.29.29.29"', config)
        self.assertEqual(config.count("223.5.5.5"), 1)

    def test_finalize_replaces_or_adds_dns(self):
        for old in ("", "dns:\n  nameserver:\n    - 192.0.2.1\n"):
            for tun in (False, True):
                with self.subTest(old=old, tun=tun):
                    config = panel.finalize_yaml(old + "proxies: []\n", tun)
                    self.assert_dns(config)
                    self.assertNotIn("192.0.2.1", config)
                    self.assertIn("proxies: []", config)

    def test_node_config_dns(self):
        self.assert_dns(panel.build_config_from_nodes([{"name": "test"}]))

    def test_node_links_to_config(self):
        links = "\n".join([
            "vless://11111111-2222-3333-4444-555555555555@jp.example.com:443"
            "?security=tls&sni=jp.example.com&type=ws&path=%2Fws#日本东京01",
            "trojan://secret@us.example.com:443?sni=us.example.com#美国01",
            "hysteria2://pw@sg.example.com:443?sni=sg.example.com#新加坡01",
            "ss://" + base64.b64encode(b"aes-256-gcm:pw123").decode() + "@hk.example.com:8388#香港01",
        ])
        yaml = panel.normalize_subscription(links)
        for name in ("日本东京01", "美国01", "新加坡01", "香港01"):
            self.assertIn(name, yaml)
        self.assertIn(f"mixed-port: {panel.MIXED_PORT}", yaml)
        self.assertIn("GEOIP,CN,DIRECT", yaml)

    def test_base64_subscription(self):
        raw = "trojan://pw@a.example.com:443#节点A\n"
        encoded = base64.b64encode(raw.encode()).decode()
        self.assertIn("节点A", panel.normalize_subscription(encoded))

    def test_yaml_passthrough_and_finalize(self):
        src = ("port: 7891\ntun:\n  enable: true\nproxies: []\n"
               "proxy-groups: []\nrules:\n  - MATCH,DIRECT\n")
        normal = panel.finalize_yaml(panel.normalize_subscription(src), tun=False)
        tun = panel.finalize_yaml(panel.normalize_subscription(src), tun=True)
        self.assertIn(f"mixed-port: {panel.MIXED_PORT}", normal)
        self.assertIn(f"external-controller: {panel.CONTROLLER_ADDR}", normal)
        self.assertNotIn("tun:", normal)
        self.assertIn("tun:\n  enable: true", tun)

    def test_placeholder_rejected(self):
        with self.assertRaises(ValueError):
            panel.normalize_subscription("proxies:\n  - {name: x, server: 127.0.0.1, port: 6666}\n")

    def test_apply_subscription_writes_both_configs(self):
        result = panel.apply_subscription("trojan://pw@a.example.com:443#节点A")
        self.assertTrue(result["ok"])
        self.assertTrue(os.path.isfile(panel.CONFIG))
        self.assertTrue(os.path.isfile(panel.TUN_CONFIG))
        self.assertEqual(oct(os.stat(panel.CONFIG).st_mode)[-3:], "600")


class CountryTest(unittest.TestCase):
    def test_detect(self):
        self.assertEqual(panel.detect_country("🇯🇵 日本东京 01"), "日本")
        self.assertEqual(panel.detect_country("US Los Angeles 02"), "美国")
        self.assertEqual(panel.detect_country("神秘节点"), "其他")


class CoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def mock(target, **kwargs):
            patcher = patch(target, **kwargs)
            self.addCleanup(patcher.stop)
            return patcher.start()

        for name in ("PID_FILE", "LOG_FILE", "CONFIG", "CORE_BIN", "SUB_FILE"):
            mock("panel." + name, new=os.path.join(tmp.name, name))
        for path in (panel.CONFIG, panel.CORE_BIN):
            open(path, "w").close()
            os.chmod(path, 0o700)
        self.ports = mock("panel.port_open", return_value=False)
        self.alive = mock("panel.pid_alive", side_effect=lambda pid: pid == 123)
        mock("panel.pid_mode", return_value="normal")
        mock("panel.time.sleep")
        self.check = mock("panel.subprocess.run")
        self.check.return_value.returncode = 0
        self.spawn = mock("panel.subprocess.Popen")
        self.proc = self.spawn.return_value
        self.proc.pid = 123
        self.proc.poll.return_value = None

    def test_conflicts(self):
        for port in (panel.MIXED_PORT, panel.CONTROLLER_PORT):
            with self.subTest(port=port):
                self.ports.side_effect = lambda p: p == port
                with self.assertRaises(RuntimeError) as caught:
                    panel.start_core()
                for hint in (str(port), "其他用户", "CLASH_MIXED_PORT", "CLASH_CONTROLLER_PORT", "订阅"):
                    self.assertIn(hint, str(caught.exception))
                self.assertFalse(os.path.exists(panel.PID_FILE))
        self.check.assert_not_called()
        self.spawn.assert_not_called()

    def test_start_waits_for_both_ports(self):
        self.ports.side_effect = [False, False, True, False, True, True]
        self.assertTrue(panel.start_core()["running"])
        self.assertEqual(panel.read_pid(), 123)
        self.proc.terminate.assert_not_called()

    def test_abnormal(self):
        with open(panel.PID_FILE, "w") as f:
            f.write("123")
        for port in (panel.MIXED_PORT, panel.CONTROLLER_PORT):
            self.ports.side_effect = lambda p: p == port
            status = panel.core_status()
            self.assertTrue(status["abnormal"])
            self.assertFalse(status["running"])
            self.assertEqual(status["pid"], 123)
            with self.assertRaisesRegex(RuntimeError, "未监听"):
                panel.start_core()
        self.spawn.assert_not_called()

    def test_timeout(self):
        self.ports.side_effect = lambda p: panel.read_pid() == 123 and p == panel.MIXED_PORT
        self.proc.wait.side_effect = [subprocess.TimeoutExpired("core", 2), 0]
        with self.assertRaisesRegex(RuntimeError, "超时"):
            panel.start_core()
        self.proc.terminate.assert_called_once()
        self.proc.kill.assert_called_once()
        self.assertFalse(os.path.exists(panel.PID_FILE))

    def test_exit(self):
        self.proc.poll.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "退出"):
            panel.start_core()
        self.proc.terminate.assert_not_called()
        self.assertFalse(os.path.exists(panel.PID_FILE))

    @patch("panel.fetch_subscription")
    @patch("panel.apply_subscription", return_value={"message": "更新成功"})
    def test_restart_conflict(self, apply, fetch):
        self.ports.return_value = True
        with self.assertRaisesRegex(RuntimeError, "占用"):
            panel.restart_core()
        self.alive.side_effect = [True, False, False, False]
        with self.assertRaisesRegex(RuntimeError, "占用"):
            panel.update_subscription("https://example.org/sub")
        self.spawn.assert_not_called()


class StatusTest(unittest.TestCase):
    def test_status_shape(self):
        with patch.object(panel, "port_open", return_value=False):
            status = panel.core_status()
        for key in ("running", "core_installed", "config_exists", "geoip_ready"):
            self.assertIn(key, status)


if __name__ == "__main__":
    unittest.main()
