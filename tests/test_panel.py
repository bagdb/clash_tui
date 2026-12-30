#!/usr/bin/env python3
"""面板离线逻辑测试：python3 -m unittest discover -s tests -v"""
import base64
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("CLASH_DIR", tempfile.mkdtemp(prefix="clash-panel-test-"))
import panel  # noqa: E402


class SubscriptionTest(unittest.TestCase):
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
        self.assertIn("mixed-port: 7890", yaml)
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
        self.assertIn("mixed-port: 7890", normal)
        self.assertIn("external-controller: 127.0.0.1:9090", normal)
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


class StatusTest(unittest.TestCase):
    def test_status_shape(self):
        status = panel.core_status()
        for key in ("running", "core_installed", "config_exists", "geoip_ready"):
            self.assertIn(key, status)


if __name__ == "__main__":
    unittest.main()
