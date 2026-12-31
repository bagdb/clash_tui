#!/usr/bin/env python3
"""面板离线逻辑测试：python3 -m unittest discover -s tests -v"""
import base64
import os
from pathlib import Path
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
        expected = {
            "default-nameserver": ["223.5.5.5", "119.29.29.29"],
            "nameserver": ["https://8.8.8.8/dns-query", "https://1.1.1.1/dns-query"],
            "proxy-server-nameserver": ["https://223.5.5.5/dns-query"],
            "direct-nameserver": ["https://223.5.5.5/dns-query"],
        }
        for key, servers in expected.items():
            start = lines.index(f"  {key}:") + 1
            end = start
            while end < len(lines) and lines[end].startswith("    -"):
                end += 1
            self.assertEqual(lines[start:end], [f'    - "{server}"' for server in servers], key)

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


class ProcessTest(unittest.TestCase):
    @patch("panel.os.kill", side_effect=[PermissionError(), ProcessLookupError()])
    def test_probe(self, kill):
        self.assertTrue(panel.pid_alive(123))
        self.assertFalse(panel.pid_alive(123))
        self.assertFalse(panel.pid_alive(-1))

    @patch("panel.port_open", return_value=True)
    @patch("panel.read_pid", return_value=os.getpid())
    @patch("panel.os.stat", return_value=os.stat_result((0,) * 10))
    def test_owner(self, stat, read, port):
        status = panel.core_status()
        self.assertTrue(status["running"])
        stat.assert_any_call(f"/proc/{os.getpid()}")
        self.assertEqual(status["owner"], "root")
        with patch("panel.pwd.getpwuid", side_effect=KeyError):
            self.assertEqual(panel.core_status()["owner"], "0")

    @patch("panel.os.geteuid", return_value=1000)
    @patch("panel.stop_core")
    def test_restart_tun_preserves_process(self, stop, uid):
        with self.assertRaisesRegex(RuntimeError, "sudo"):
            panel.restart_core("tun")
        stop.assert_not_called()

    @patch("panel.os.remove", side_effect=PermissionError)
    @patch("panel.subprocess.run")
    def test_remove_pid(self, run, remove):
        run.return_value.returncode = 0
        panel.remove_pid()
        self.assertEqual(run.call_args.args[0], ["sudo", "-n", "rm", "-f", "--", panel.PID_FILE])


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
        mock("panel.os.getpid", return_value=42)
        self.entries = mock("panel.os.listdir", return_value=[])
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

    def simulate_core(self, *argv):
        self.entries.return_value = ["self", "42", "123"]
        cmdline = os.fsencode("\0".join(argv) + "\0")

        def read_cmdline(path):
            self.assertEqual(str(path), "/proc/123/cmdline")
            return cmdline

        reader = patch.object(Path, "read_bytes", autospec=True, side_effect=read_cmdline)
        self.addCleanup(reader.stop)
        reader.start()
        self.ports.return_value = True

    @patch("panel.pid_owner", return_value="agdb")
    def test_discover_missing_pid(self, owner):
        self.simulate_core(panel.CORE_BIN)
        status = panel.core_status()
        self.assertTrue(status["running"])
        self.assertEqual(status["owner"], "agdb")
        self.assertEqual(status["pid"], 123)
        self.assertEqual(panel.read_pid(), 123)

    @patch("panel.pid_owner", return_value="root")
    def test_discover_stale_pid(self, owner):
        Path(panel.PID_FILE).write_text("999")
        self.simulate_core("clash", "-d", panel.BASE_DIR, "-f", panel.TUN_CONFIG)
        self.assertTrue(panel.core_status()["running"])
        self.assertEqual(panel.read_pid(), 123)

    def test_foreign_listeners(self):
        for argv in [("clash", "-d", "/other", "-f", "config.yaml"),
                     ("clash", "-d", panel.BASE_DIR, "-f", "/other/config.yaml"),
                     (panel.CORE_BIN, "-t")]:
            with self.subTest(argv=argv), patch.object(Path, "read_bytes",
                    return_value=os.fsencode("\0".join(argv))):
                self.entries.return_value = ["123"]
                self.ports.return_value = True
                status = panel.core_status()
                self.assertFalse(status["running"])
                self.assertIsNone(status["pid"])
                with self.assertRaisesRegex(RuntimeError, "占用"):
                    panel.start_core()
                self.assertFalse(Path(panel.PID_FILE).exists())

    @patch("panel.pid_owner", return_value="root")
    @patch("panel.open_runtime", side_effect=PermissionError)
    def test_start_discovered_readonly_pid(self, write, owner):
        self.simulate_core("clash", "-d", panel.BASE_DIR, "-f", "config.yaml")
        result = panel.start_core()
        self.assertTrue(result["running"])
        self.assertIn("已在运行", result["message"])
        self.spawn.assert_not_called()
        write.assert_called_once_with(panel.PID_FILE, "w")

    @patch("panel.os.geteuid", return_value=0)
    @patch("panel.start_core")
    @patch("panel.os.waitpid", side_effect=ChildProcessError)
    @patch("panel.os.kill", side_effect=PermissionError)
    def test_restart_discovered_tun(self, kill, wait, start, uid):
        self.simulate_core(panel.CORE_BIN, "-f", panel.TUN_CONFIG)
        panel.pid_mode.return_value = "tun"

        def stopped(*args, **kwargs):
            self.alive.side_effect = None
            self.alive.return_value = False
            self.entries.return_value = []
            raise ChildProcessError

        wait.side_effect = stopped
        panel.restart_core()
        self.assertEqual(self.check.call_args.args[0], ["sudo", "-n", "kill", "-TERM", "123"])
        start.assert_called_once_with("tun")

    @patch("panel.os.waitpid", side_effect=ChildProcessError)
    @patch("panel.os.kill", side_effect=PermissionError)
    def test_sudo_stop(self, kill, wait):
        Path(panel.PID_FILE).write_text("123")
        self.alive.side_effect = [True] * 51 + [False, False]
        panel.stop_core()
        self.assertEqual([c.args[0] for c in self.check.call_args_list],
                         [["sudo", "-n", "kill", "-TERM", "123"],
                          ["sudo", "-n", "kill", "-KILL", "123"]])
        self.assertFalse(Path(panel.PID_FILE).exists())

    @patch("panel.os.kill", side_effect=PermissionError)
    def test_password_required(self, kill):
        Path(panel.PID_FILE).write_text("123")
        self.check.return_value.returncode = 1
        self.check.return_value.stderr = "sudo: a password is required"
        with self.assertRaises(panel.SudoPasswordRequired):
            panel.stop_core()
        self.assertEqual(panel.read_pid(), 123)

    def test_readonly_runtime(self):
        base = Path(panel.PID_FILE).parent
        paths = [Path(panel.PID_FILE), Path(panel.LOG_FILE)]
        paths.extend(base / name for name in ("cache.db", "cache.db-shm", "cache.db-wal"))
        for path in paths:
            path.write_text("stale")
            path.chmod(0o400)
        self.ports.side_effect = [False, False, True, True]
        access = os.access

        def writable(path, mode):
            return False if mode == os.W_OK and Path(path) in paths else access(path, mode)

        with patch("panel.BASE_DIR", str(base)), patch("panel.os.access", side_effect=writable):
            panel.start_core()
        self.assertEqual(panel.read_pid(), 123)
        self.assertEqual(paths[1].read_bytes(), b"")
        self.assertFalse(any(path.exists() for path in paths[2:]))

    @patch("panel.os.geteuid", return_value=0)
    @patch("panel.os.fchown")
    def test_root_start(self, chown, uid):
        self.ports.side_effect = [False, False, True, True]
        panel.start_core()
        owner = os.stat(panel.BASE_DIR)
        self.assertEqual([c.args[1:] for c in chown.call_args_list],
                         [(owner.st_uid, owner.st_gid)] * 2)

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
