#!/usr/bin/env python3
"""Clash/Mihomo 本地面板：纯 Python 标准库实现，零第三方依赖、零联网下载。

面板负责：启停/重启内核、普通/TUN 模式、订阅更新（链接或粘贴内容）、
节点分组/测速/切换、运行模式、日志查看。所有组件都应预先放在项目目录里
（内核压缩包 + vendor/ 下的 Geo 数据），面板本身不从任何站点下载程序或数据，
唯一联网动作是用户主动填写订阅链接时拉取订阅内容。

环境变量：
  CLASH_DIR    项目目录（默认：本文件所在目录）
  PANEL_HOST   监听地址（默认 127.0.0.1；改 0.0.0.0 前务必设置令牌）
  PANEL_PORT   监听端口（默认 9097）
  PANEL_TOKEN  访问令牌（默认读 CLASH_DIR/panel.token，setup.sh 会生成）
"""
import base64
import concurrent.futures
import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import threading
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.abspath(os.environ.get("CLASH_DIR") or os.path.dirname(os.path.abspath(__file__)))
CORE_BIN = os.path.join(BASE_DIR, "clash")
CONFIG = os.path.join(BASE_DIR, "config.yaml")
TUN_CONFIG = os.path.join(BASE_DIR, "config-tun.yaml")
PID_FILE = os.path.join(BASE_DIR, "clash.pid")
LOG_FILE = os.path.join(BASE_DIR, "clash.log")
SUB_FILE = os.path.join(BASE_DIR, "subscription.url")
TOKEN_FILE = os.path.join(BASE_DIR, "panel.token")


PORTS_FILE = os.path.join(BASE_DIR, "ports.json")
PORT_ENV = ("CLASH_MIXED_PORT", "CLASH_CONTROLLER_PORT")


def parse_port(value, name):
    digits = str(value).lstrip("0")
    if not re.fullmatch(r"[0-9]{1,5}", digits) or int(digits) > 65535:
        raise ValueError(f"{name} 必须是 1–65535 的十进制整数")
    return int(digits)


def env_port(name, default):
    try:
        return parse_port(os.environ.get(name, default), name)
    except ValueError as error:
        raise SystemExit(str(error)) from error


def effective_ports(mixed, controller):
    ports = env_port(PORT_ENV[0], mixed), env_port(PORT_ENV[1], controller)
    if ports[0] == ports[1]:
        raise ValueError("混合代理端口与控制端口不能相同，请检查环境变量和设置")
    return ports


def load_ports():
    try:
        saved = json.loads(Path(PORTS_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved = {}
    except ValueError as error:
        raise SystemExit(f"ports.json 格式错误：{error}") from error
    if not isinstance(saved, dict):
        raise SystemExit("ports.json 必须是 JSON 对象")
    try:
        return effective_ports(saved.get("mixed", 7890), saved.get("controller", 9090))
    except ValueError as error:
        raise SystemExit(str(error)) from error


def use_ports(mixed, controller):
    global MIXED_PORT, CONTROLLER_PORT, CONTROLLER_ADDR, CONTROLLER
    MIXED_PORT, CONTROLLER_PORT = mixed, controller
    CONTROLLER_ADDR = f"127.0.0.1:{controller}"
    CONTROLLER = "http://" + CONTROLLER_ADDR


use_ports(*load_ports())
TEST_URL = "http://www.gstatic.com/generate_204"


def panel_token():
    token = os.environ.get("PANEL_TOKEN", "").strip()
    if token:
        return token
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


# ---------------------------------------------------------------- 进程管理
def read_pid():
    try:
        with open(PID_FILE, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def pid_alive(pid):
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return False


def matches_core(argv):
    if not argv[0] or "-t" in argv or os.path.basename(argv[0]) == "sudo":
        return False
    if argv[0] == CORE_BIN:
        return True
    options = list(zip(argv[1:], argv[2:]))
    configs = (CONFIG, TUN_CONFIG, "config.yaml", "config-tun.yaml")
    return ("-d", BASE_DIR) in options and any(("-f", path) in options for path in configs)


def effective_pid():
    pid = read_pid()
    if pid_alive(pid):
        return pid

    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    own_pid = os.getpid()
    for entry in entries:
        if not entry.isdigit() or int(entry) == own_pid:
            continue
        try:
            data = Path("/proc", entry, "cmdline").read_bytes()
        except OSError:
            continue
        argv = os.fsdecode(data).rstrip("\0").split("\0")
        pid = int(entry)
        if matches_core(argv) and pid_alive(pid):
            try:
                with open_runtime(PID_FILE, "w") as stream:
                    stream.write(str(pid))
            except OSError:
                pass
            return pid
    return None


def pid_owner(pid):
    try:
        uid = os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OSError):
        return str(uid)


def pid_mode(pid):
    """从 /proc/<pid>/cmdline 判断普通/TUN 模式（非 Linux 时返回 unknown）。"""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().decode("utf-8", "ignore")
    except OSError:
        return "unknown"
    return "tun" if "config-tun.yaml" in cmd else "normal"


def port_open(port):
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def core_status():
    pid = effective_pid()
    alive = pid is not None
    proxy = port_open(MIXED_PORT)
    controller = port_open(CONTROLLER_PORT)
    running = alive and proxy and controller
    return {
        "running": running,
        "abnormal": alive and not running,
        "pid": pid if alive else None,
        "owner": pid_owner(pid) if alive else None,
        "mode": pid_mode(pid) if alive else None,
        "core_installed": os.path.isfile(CORE_BIN) and os.access(CORE_BIN, os.X_OK),
        "config_exists": os.path.isfile(CONFIG),
        "tun_config_exists": os.path.isfile(TUN_CONFIG),
        "subscription_saved": os.path.isfile(SUB_FILE),
        "geoip_ready": os.path.isfile(os.path.join(BASE_DIR, "geoip.metadb")),
        "geosite_ready": os.path.isfile(os.path.join(BASE_DIR, "geosite.dat")),
        "proxy_listening": proxy,
        "controller_listening": controller,
        "is_root": hasattr(os, "geteuid") and os.geteuid() == 0,
        "base_dir": BASE_DIR,
    }


def prepare_runtime():
    caches = [os.path.join(BASE_DIR, name) for name in ("cache.db", "cache.db-shm", "cache.db-wal")]
    for path in (PID_FILE, LOG_FILE, *caches):
        if os.path.exists(path) and not os.access(path, os.W_OK):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as error:
                raise RuntimeError(f"无法删除不可写的运行文件 {path}：{error}") from error


def open_runtime(path, mode):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW, 0o600)

    stream = open(path, mode, opener=opener)
    try:
        if os.geteuid() == 0:
            owner = os.stat(BASE_DIR)
            os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
            os.fchmod(stream.fileno(), 0o600)
        return stream
    except BaseException:
        stream.close()
        raise


def start_core(mode="normal"):
    status = core_status()
    if status["running"]:
        return {"ok": True, "message": "内核已在运行", **status}
    if status["abnormal"]:
        raise RuntimeError("内核进程仍在运行，但代理或控制端口未监听，请检查日志并重启")
    occupied = []
    if status["proxy_listening"]:
        occupied.append(f"混合代理端口 {MIXED_PORT}")
    if status["controller_listening"]:
        occupied.append(f"控制端口 {CONTROLLER_PORT}")
    if occupied:
        raise RuntimeError("、".join(occupied) + " 已被占用，可能是其他用户或进程占用。"
                           "请更换端口（例如 CLASH_MIXED_PORT=7891 CLASH_CONTROLLER_PORT=9091），"
                           "然后重新更新订阅或运行 ./setup.sh")
    config = TUN_CONFIG if mode == "tun" else CONFIG
    if not (os.path.isfile(CORE_BIN) and os.access(CORE_BIN, os.X_OK)):
        raise RuntimeError("内核未安装：请先运行 ./setup.sh（只用本地预置组件，不联网）")
    if not os.path.isfile(config):
        raise RuntimeError("配置文件不存在：请先在面板里填写订阅并更新，或运行 ./setup.sh 生成默认配置")
    if mode == "tun" and not (hasattr(os, "geteuid") and os.geteuid() == 0):
        raise RuntimeError("TUN 模式需要 root：请用 sudo 启动面板，或改用普通模式")
    # 环境变量可能在保存设置后被添加或移除。
    if os.path.isfile(PORTS_FILE):
        path = Path(config)
        before = path.read_bytes()
        after = port_config(before, MIXED_PORT, CONTROLLER_PORT)
        if before != after:
            write_private(path, after)
    prepare_runtime()
    check = subprocess.run([CORE_BIN, "-t", "-d", BASE_DIR, "-f", config],
                           capture_output=True, text=True, timeout=30)
    if check.returncode != 0:
        raise RuntimeError("配置校验失败：" + (check.stdout + check.stderr).strip()[-500:])
    with open_runtime(LOG_FILE, "ab") as log:
        proc = subprocess.Popen([CORE_BIN, "-d", BASE_DIR, "-f", config],
                                stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                start_new_session=True, cwd=BASE_DIR)
    try:
        with open_runtime(PID_FILE, "w") as f:
            f.write(str(proc.pid))
        for _ in range(30):
            if proc.poll() is not None:
                raise RuntimeError("内核启动后退出，最近日志：" + tail_log(15))
            status = core_status()
            if status["running"] and status["pid"] == proc.pid and proc.poll() is None:
                label = "TUN" if mode == "tun" else "普通"
                return {"ok": True, "message": f"已启动（{label}模式）", **status}
            time.sleep(0.3)
        raise RuntimeError("启动超时，代理或控制端口未监听，最近日志：" + tail_log(15))
    except BaseException:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if read_pid() == proc.pid:
            try:
                os.remove(PID_FILE)
            except OSError:
                pass
        raise


class SudoPasswordRequired(RuntimeError):
    pass


def sudo_noninteractive(*args):
    result = subprocess.run(["sudo", "-n", *args], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, env=dict(os.environ, LC_ALL="C"))
    if result.returncode:
        reason = result.stderr.strip()
        if "password" in reason.lower():
            raise SudoPasswordRequired("需要 sudo 密码，请在 TUI 中操作")
        raise RuntimeError(f"sudo {args[0]} 失败：{reason}")


def signal_core(pid, sig):
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            sudo_noninteractive("kill", "-" + sig.name[3:], str(pid))
        except RuntimeError:
            if pid_alive(pid):
                raise


def remove_pid():
    try:
        os.remove(PID_FILE)
    except FileNotFoundError:
        pass
    except PermissionError:
        sudo_noninteractive("rm", "-f", "--", PID_FILE)


def stop_core():
    pid = effective_pid()
    if pid is None:
        remove_pid()
        return {"ok": True, "message": "内核未运行", **core_status()}
    for sig, attempts in ((signal.SIGTERM, 50), (signal.SIGKILL, 10)):
        signal_core(pid, sig)
        for _ in range(attempts):
            # 回收本面板启动的子进程，避免把僵尸进程当作仍在运行。
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            if not pid_alive(pid):
                remove_pid()
                return {"ok": True, "message": "已停止", **core_status()}
            time.sleep(0.2)
    raise RuntimeError(f"停止超时，进程 {pid} 仍存在")


def tail_log(lines=200):
    try:
        with open(LOG_FILE, "rb") as f:
            data = f.read()[-200_000:].decode("utf-8", "ignore")
        return "\n".join(data.splitlines()[-lines:])
    except OSError:
        return ""


# ---------------------------------------------------------------- 订阅处理
def looks_like_yaml(text):
    head = "\n".join(text.splitlines()[:200])
    return any(k in head for k in ("mixed-port:", "port:", "proxies:", "proxy-groups:", "rules:"))


def strip_top_block(text, key):
    out, skipping = [], False
    for line in text.splitlines():
        if re.match(rf"^{re.escape(key)}\s*:", line):
            skipping = True
            continue
        if skipping and line and not line[0] in " \t":
            skipping = False
        if not skipping:
            out.append(line)
    return "\n".join(out).rstrip() + "\n"


def set_top_scalar(text, key, value):
    pattern = re.compile(rf"^{re.escape(key)}\s*:.*$", re.MULTILINE)
    if pattern.search(text):
        return pattern.sub(f"{key}: {value}", text, count=1)
    return f"{key}: {value}\n" + text


TUN_BLOCK = """tun:
  enable: true
  stack: mixed
  auto-route: true
  auto-detect-interface: true
  strict-route: false
  dns-hijack:
    - any:53
"""


def finalize_yaml(text, tun):
    """保证面板能接管：统一混合端口、控制接口和 DNS；按模式开关 TUN。"""
    text = strip_top_block(text, "tun")
    text = set_top_scalar(text, "mixed-port", str(MIXED_PORT))
    text = set_top_scalar(text, "external-controller", CONTROLLER_ADDR)
    text = set_top_scalar(text, "allow-lan", "false")
    text = strip_top_block(text, "dns") + DNS_BLOCK
    if tun:
        text += TUN_BLOCK
    return text


def _b64decode_text(value):
    compact = re.sub(r"\s+", "", value)
    if not compact:
        return ""
    for cand in (compact, compact.replace("-", "+").replace("_", "/")):
        try:
            return base64.b64decode(cand + "=" * (-len(cand) % 4)).decode("utf-8")
        except Exception:
            continue
    return ""


def _q(query, *names, default=""):
    for n in names:
        if query.get(n):
            return query[n][0]
    return default


def _unique(name, used):
    base = (name or "node").strip() or "node"
    cand, i = base, 2
    while cand in used:
        cand, i = f"{base} {i}", i + 1
    used.add(cand)
    return cand


def parse_node_link(line, used):
    line = line.strip()
    if "://" not in line:
        return None
    scheme = line.split("://", 1)[0].lower()
    name = urllib.parse.unquote(urllib.parse.urlsplit(line).fragment or "")
    if any(m in name for m in ("剩余流量", "套餐到期", "官网地址")):
        return None
    try:
        if scheme == "vmess":
            data = json.loads(_b64decode_text(line.split("://", 1)[1]) or "{}")
            if not data.get("add") or not data.get("id"):
                return None
            proxy = {"name": _unique(data.get("ps") or name, used), "type": "vmess",
                     "server": data["add"], "port": int(data.get("port") or 443),
                     "uuid": data["id"], "alterId": int(data.get("aid") or 0),
                     "cipher": data.get("scy") or "auto", "udp": True}
            if str(data.get("tls", "")).lower() == "tls":
                proxy["tls"] = True
                if data.get("sni"):
                    proxy["servername"] = data["sni"]
            if data.get("net") == "ws":
                proxy["network"] = "ws"
                proxy["ws-opts"] = {"path": data.get("path") or "/"}
                if data.get("host"):
                    proxy["ws-opts"]["headers"] = {"Host": data["host"]}
            return proxy
        if scheme == "ss":
            body = line[5:].split("#", 1)[0]
            if "@" not in body:  # 整体 base64 形式
                body = _b64decode_text(body)
            userinfo, _, hostport = body.rpartition("@")
            if ":" not in userinfo:
                userinfo = _b64decode_text(userinfo)
            cipher, _, password = userinfo.partition(":")
            host, _, port = hostport.rpartition(":")
            if not (cipher and password and host and port.isdigit()):
                return None
            return {"name": _unique(name, used), "type": "ss", "server": host,
                    "port": int(port), "cipher": cipher,
                    "password": urllib.parse.unquote(password), "udp": True}
        parsed = urllib.parse.urlsplit(line)
        query = urllib.parse.parse_qs(parsed.query)
        server, port = parsed.hostname, parsed.port
        if not server:
            return None
        if scheme == "vless":
            uuid = urllib.parse.unquote(parsed.username or "")
            if not uuid:
                return None
            proxy = {"name": _unique(name, used), "type": "vless", "server": server,
                     "port": port or 443, "uuid": uuid, "udp": True}
            security = _q(query, "security", default="none")
            if security in ("tls", "reality"):
                proxy["tls"] = True
            if _q(query, "sni", "servername"):
                proxy["servername"] = _q(query, "sni", "servername")
            if _q(query, "fp", "fingerprint"):
                proxy["client-fingerprint"] = _q(query, "fp", "fingerprint")
            if _q(query, "flow"):
                proxy["flow"] = _q(query, "flow")
            network = _q(query, "type", default="tcp")
            if network != "tcp":
                proxy["network"] = network
            if network == "ws":
                proxy["ws-opts"] = {"path": _q(query, "path", default="/") or "/"}
                if _q(query, "host"):
                    proxy["ws-opts"]["headers"] = {"Host": _q(query, "host")}
            elif network == "grpc" and _q(query, "serviceName"):
                proxy["grpc-opts"] = {"grpc-service-name": _q(query, "serviceName")}
            if security == "reality" and _q(query, "pbk"):
                proxy["reality-opts"] = {"public-key": _q(query, "pbk"),
                                         "short-id": _q(query, "sid")}
            return proxy
        if scheme in ("hysteria2", "hy2"):
            password = urllib.parse.unquote(parsed.username or "")
            if not password:
                return None
            proxy = {"name": _unique(name, used), "type": "hysteria2", "server": server,
                     "port": port or 443, "password": password, "udp": True}
            if _q(query, "sni"):
                proxy["sni"] = _q(query, "sni")
            if _q(query, "mport", "ports"):
                proxy["ports"] = _q(query, "mport", "ports")
            return proxy
        if scheme == "trojan":
            password = urllib.parse.unquote(parsed.username or "")
            if not password:
                return None
            proxy = {"name": _unique(name, used), "type": "trojan", "server": server,
                     "port": port or 443, "password": password, "udp": True}
            if _q(query, "sni", "peer"):
                proxy["sni"] = _q(query, "sni", "peer")
            return proxy
    except Exception:
        return None
    return None


def _scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)


def dump_yaml(value, indent=0):
    pad, lines = " " * indent, []
    if isinstance(value, dict):
        for k, item in value.items():
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}{k}:")
                lines.extend(dump_yaml(item, indent + 2))
            else:
                lines.append(f"{pad}{k}: {_scalar(item)}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}-")
                lines.extend(dump_yaml(item, indent + 2))
            else:
                lines.append(f"{pad}- {_scalar(item)}")
    return lines


DOH_SERVERS = ["https://8.8.8.8/dns-query", "https://1.1.1.1/dns-query"]
DNS_CONFIG = {
    "enable": True,
    "ipv6": False,
    "enhanced-mode": "fake-ip",
    "fake-ip-range": "198.18.0.1/16",
    "fake-ip-filter": ["*.lan", "*.local", "localhost.ptlogin2.qq.com"],
    "listen": "127.0.0.1:1053",
    "default-nameserver": ["223.5.5.5", "119.29.29.29"],
    "nameserver": DOH_SERVERS,
    "proxy-server-nameserver": ["https://223.5.5.5/dns-query"],
    "direct-nameserver": ["https://223.5.5.5/dns-query"],
    "respect-rules": True,
}
DNS_BLOCK = "\n".join(dump_yaml({"dns": DNS_CONFIG})) + "\n"


def build_config_from_nodes(proxies):
    names = [p["name"] for p in proxies]
    config = {
        "mixed-port": MIXED_PORT, "allow-lan": False, "bind-address": "127.0.0.1",
        "mode": "rule", "log-level": "info", "external-controller": CONTROLLER_ADDR,
        "unified-delay": True, "tcp-concurrent": True,
        "dns": DNS_CONFIG,
        "proxies": proxies,
        "proxy-groups": [
            {"name": "🚀 节点选择", "type": "select",
             "proxies": ["♻️ 自动选择"] + names + ["DIRECT"]},
            {"name": "♻️ 自动选择", "type": "url-test", "url": TEST_URL,
             "interval": 300, "tolerance": 50, "proxies": names},
        ],
        "rules": ["GEOIP,CN,DIRECT", "MATCH,🚀 节点选择"],
    }
    return "\n".join(dump_yaml(config)) + "\n"


def normalize_subscription(raw_text):
    """订阅原文 -> 基础 YAML 文本（未加 TUN）。支持 Clash YAML / base64 / 节点链接列表。"""
    text = raw_text.strip()
    if not text:
        raise ValueError("订阅内容为空")
    if "不支持您的代理软件" in text or "127.0.0.1:6666" in text or (
            "127.0.0.1" in text and "port: 6666" in text):
        raise ValueError("订阅服务返回了占位配置，请确认订阅链接支持 Clash/Mihomo 客户端")
    if looks_like_yaml(text):
        return text
    decoded = _b64decode_text(text)
    content = decoded if decoded and ("://" in decoded or looks_like_yaml(decoded)) else text
    if looks_like_yaml(content):
        return content
    used, proxies = set(), []
    for line in content.replace("\r", "\n").split("\n"):
        proxy = parse_node_link(line, used)
        if proxy:
            proxies.append(proxy)
    if not proxies:
        raise ValueError("无法从订阅内容解析出节点（支持 YAML、base64、vless/vmess/ss/trojan/hysteria2 链接）")
    return build_config_from_nodes(proxies)


def apply_subscription(raw_text):
    base_yaml = normalize_subscription(raw_text)
    for path, tun in ((CONFIG, False), (TUN_CONFIG, True)):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(finalize_yaml(base_yaml, tun))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    node_count = len(re.findall(r"(?m)^\s*-\s*name:", base_yaml)) or None
    return {"ok": True, "message": "配置已更新（普通 + TUN 双份）", "nodes_hint": node_count}


def fetch_subscription(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "mihomo",
        "Accept": "text/plain, application/yaml, application/x-yaml, */*"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 直连，不绕本机代理
    with opener.open(req, timeout=30) as resp:
        return resp.read().decode("utf-8", "ignore")


# ---------------------------------------------------------------- 内核控制接口
def controller_api(method, path, data=None, timeout=10):
    if not core_status()["running"]:
        raise RuntimeError("本目录内核未正常运行，无法访问控制接口")
    body = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
    req = urllib.request.Request(CONTROLLER + path, data=body, method=method,
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode()) if raw else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"控制接口 HTTP {e.code}: {e.read().decode('utf-8', 'ignore')[:200]}")
    except OSError as e:
        raise RuntimeError(f"连不上内核控制接口（内核是否已启动？）: {e}")


COUNTRY_KEYWORDS = [
    ("日本", ("日本", "东京", "大阪", "japan", "tokyo", "osaka")),
    ("新加坡", ("新加坡", "singapore")),
    ("美国", ("美国", "美國", "圣何塞", "洛杉矶", "阿什本", "united states", "san jose", "los angeles")),
    ("韩国", ("韩国", "韓國", "首尔", "korea", "seoul")),
    ("台湾", ("台湾", "台灣", "taiwan")),
    ("香港", ("香港", "hong kong")),
    ("英国", ("英国", "英國", "伦敦", "united kingdom", "london")),
    ("德国", ("德国", "德國", "germany")),
    ("法国", ("法国", "法國", "france")),
    ("加拿大", ("加拿大", "canada")),
    ("澳大利亚", ("澳大利亚", "澳洲", "australia")),
    ("印度", ("印度", "india")),
]
FLAG_COUNTRY = {"JP": "日本", "SG": "新加坡", "US": "美国", "KR": "韩国", "TW": "台湾",
                "HK": "香港", "GB": "英国", "UK": "英国", "DE": "德国", "FR": "法国",
                "CA": "加拿大", "AU": "澳大利亚", "IN": "印度", "NL": "荷兰", "CH": "瑞士"}


def detect_country(name):
    chars = list(name)
    for i in range(len(chars) - 1):
        a, b = ord(chars[i]), ord(chars[i + 1])
        if 0x1F1E6 <= a <= 0x1F1FF and 0x1F1E6 <= b <= 0x1F1FF:
            code = chr(a - 0x1F1E6 + 65) + chr(b - 0x1F1E6 + 65)
            if code in FLAG_COUNTRY:
                return FLAG_COUNTRY[code]
    lower = name.lower()
    for country, words in COUNTRY_KEYWORDS:
        if any(w in name or w in lower for w in words):
            return country
    return "其他"


GROUP_TYPES = {"selector", "select", "urltest", "url-test", "fallback",
               "loadbalance", "load-balance", "relay"}
SPECIAL = {"DIRECT", "REJECT", "REJECT-DROP", "PASS", "GLOBAL"}


def list_nodes():
    proxies = controller_api("GET", "/proxies").get("proxies", {})
    groups = []
    for name, info in proxies.items():
        if name == "GLOBAL":
            continue
        if not isinstance(info, dict) or not isinstance(info.get("all"), list):
            continue
        nodes = []
        for node in info["all"]:
            node_info = proxies.get(node, {})
            ntype = str(node_info.get("type", "")).lower() if isinstance(node_info, dict) else ""
            if node in SPECIAL or ntype in GROUP_TYPES:
                continue
            history = node_info.get("history") or []
            delay = history[-1].get("delay") if history and isinstance(history[-1], dict) else None
            nodes.append({"name": node, "type": node_info.get("type", ""),
                          "country": detect_country(node), "delay": delay or None})
        groups.append({"name": name, "type": info.get("type", ""),
                       "now": info.get("now", ""), "nodes": nodes})
    # 可手动切换的 selector 组排前面
    groups.sort(key=lambda g: (str(g["type"]).lower() not in ("selector", "select"), g["name"]))
    return {"groups": groups}


def test_delays(names, timeout_ms=5000):
    def one(name):
        path = (f"/proxies/{urllib.parse.quote(name, safe='')}/delay"
                f"?timeout={timeout_ms}&url={urllib.parse.quote(TEST_URL, safe='')}")
        try:
            result = controller_api("GET", path, timeout=timeout_ms / 1000 + 3)
            return {"name": name, "delay": result.get("delay")}
        except Exception as e:
            return {"name": name, "delay": None, "error": str(e)[:120]}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(names)))) as ex:
        results = list(ex.map(one, names))
    results.sort(key=lambda r: (r["delay"] is None, r["delay"] or 10 ** 9, r["name"]))
    return {"results": results}


# ---------------------------------------------------------------- 共享操作
def write_private(path, data, mode=None):
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
            if mode is not None:
                os.fchmod(tmp.fileno(), mode)
        os.replace(tmp.name, path)
    except BaseException:
        os.unlink(tmp.name)
        raise


PROXY_START = b"# >>> clash_tui system proxy >>>"
PROXY_END = b"# <<< clash_tui system proxy <<<"
PROXY_BLOCK = re.compile(rb"^" + PROXY_START + rb"\r?\n.*?^" + PROXY_END + rb"(?:\r?\n|\Z)", re.M | re.S)
PROXY_SEPARATOR = b"# clash_tui added preceding newline\n"
PROXY_LOCK = threading.Lock()


def read_optional(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def system_proxy_status(home=None):
    home = Path(home) if home is not None else Path.home()
    block = PROXY_BLOCK.search(read_optional(home / ".bashrc") or b"")
    port = block and re.search(rb"(?m)^export http_proxy=http://127\.0\.0\.1:([0-9]{1,5})\r?$", block[0])
    return {"enabled": bool(block), "port": int(port[1]) if port else None,
            "home": str(home), "root": os.geteuid() == 0}


def proxy_environment(port):
    http = f"http://127.0.0.1:{port}"
    values = {"http_proxy": http, "https_proxy": http,
              "all_proxy": f"socks5h://127.0.0.1:{port}", "no_proxy": "localhost,127.0.0.1"}
    return {key: value for name, value in values.items() for key in (name, name.upper())}


def proxy_changes(home, enabled, port):
    bash = (home / ".bashrc").resolve()
    apt = home / ".config/apt/apt.conf.d/99clash-tui-proxy.conf"
    before = read_optional(bash)
    data = before or b""
    blocks = list(PROXY_BLOCK.finditer(data))
    for marker in (PROXY_START, PROXY_END):
        if data.splitlines().count(marker) != len(blocks):
            raise ValueError("~/.bashrc 系统代理标记不完整，请检查")
    values = proxy_environment(port)
    http = values["http_proxy"]
    exports = "".join(f"export {key}={value}\n" for key, value in values.items()).encode()

    def managed(separator):
        return PROXY_START + b"\n" + separator + exports + PROXY_END + b"\n"

    for block in reversed(blocks):
        start = block.start()
        separator = PROXY_SEPARATOR if PROXY_SEPARATOR in block[0] else b""
        replacement = managed(separator) if enabled and block is blocks[0] else b""
        if not replacement and separator and start and block.end() == len(data):
            start -= 1
        data = data[:start] + replacement + data[block.end():]
    if enabled and not blocks:
        if data and not data.endswith(b"\n"):
            data += b"\n" + managed(PROXY_SEPARATOR)
        else:
            data += managed(b"")

    conf = None
    if enabled:
        apt.parent.mkdir(parents=True, exist_ok=True)
        conf = "".join(f'Acquire::{scheme}::Proxy "{http}";\n' for scheme in ("http", "https")).encode()
    changes = {apt: (read_optional(apt), conf)}
    if data != (before or b""):
        changes[bash] = before, data
    return changes


def apply_file(path, data):
    if data is None:
        path.unlink(missing_ok=True)
    else:
        mode = path.stat().st_mode & 0o7777 if path.exists() else None
        write_private(path, data, mode)


def set_system_proxy(enabled, home=None):
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须为布尔值")
    home = Path(home) if home is not None else Path.home()
    with PROXY_LOCK:
        changes = proxy_changes(home, enabled, MIXED_PORT)
        written = []
        try:
            for path, (before, after) in changes.items():
                if before != after:
                    apply_file(path, after)
                    written.append(path)
        except OSError:
            for path in reversed(written):
                apply_file(path, changes[path][0])
            raise
        return {"ok": True, **system_proxy_status(home),
                "message": f"系统代理已{'开启' if enabled else '关闭'}，新开终端生效"}


def port_config(data, mixed, controller):
    text = set_top_scalar(data.decode(), "mixed-port", str(mixed))
    return set_top_scalar(text, "external-controller", f"127.0.0.1:{controller}").encode()


def set_ports(mixed, controller, home=None):
    with PROXY_LOCK:
        return _set_ports(mixed, controller, Path(home) if home is not None else Path.home())


def _set_ports(mixed, controller, home):
    mixed = parse_port(mixed, "混合代理端口")
    controller = parse_port(controller, "控制端口")
    if mixed == controller:
        raise ValueError("混合代理端口与控制端口不能相同")
    old = MIXED_PORT, CONTROLLER_PORT
    new = effective_ports(mixed, controller)
    message = f"混合代理 {mixed}，控制 {controller}"
    if (mixed, controller) == old:
        return {"ok": True, "ports_saved": True, "message": message + "，无变更，未重启"}
    status = core_status()
    running = status["running"] or status.get("abnormal", False)
    for label, port, current in zip(("混合代理", "控制"), (mixed, controller), old):
        if port != current and not (status["running"] and port in old) and port_open(port):
            raise ValueError(f"{label}端口 {port} 已被占用")

    settings = Path(PORTS_FILE)
    data = (json.dumps(dict(mixed=mixed, controller=controller)) + "\n").encode()
    changes = {}
    for path in (Path(CONFIG), Path(TUN_CONFIG)):
        if path.exists():
            before = path.read_bytes()
            changes[path] = before, port_config(before, *new)
    changes[settings] = (settings.read_bytes() if settings.exists() else None), data

    proxy_files = {}
    if system_proxy_status(home)["enabled"]:
        proxy_files = proxy_changes(home, True, new[0])
        changes.update(proxy_files)

    written = []
    restarting = False
    mode = status.get("mode") or "normal"
    try:
        for path, (before, after) in changes.items():
            if path in proxy_files:
                apply_file(path, after)
            else:
                write_private(path, after)
            written.append(path)
        use_ports(*new)
        if running and new != old:
            restarting = True
            restart_core(mode)
    except Exception as error:
        use_ports(*old)
        failures = []
        for path in reversed(written):
            try:
                before = changes[path][0]
                apply_file(path, before)
            except OSError as rollback:
                failures.append(str(rollback))
        if restarting and not failures:
            try:
                start_core(mode)
            except Exception as recovery:
                failures.append(str(recovery))
        result = "回滚异常：" + "、".join(failures) if failures else "已回滚"
        raise RuntimeError(f"端口应用失败（{result}）：{error}") from error

    if restarting:
        message += f"，内核已重启（{new[0]}/{new[1]}）" if new != (mixed, controller) else "，内核已重启生效"
    elif running:
        message += "，当前端口未变，未重启"
    else:
        message += "，内核未运行，下次启动生效"
    if new != (mixed, controller):
        message += "，覆盖项需去掉环境变量"
    return {"ok": True, "ports_saved": True, "message": "已保存：" + message}


def restart_core(mode=None):
    if not mode:
        pid = effective_pid()
        mode = pid_mode(pid) if pid is not None else "normal"
    if mode == "tun" and os.geteuid() != 0:
        raise RuntimeError("重启 TUN 需要 root，请用 sudo ./tui.sh 重启，或先停止再启动普通代理")
    if mode not in ("normal", "tun"):
        raise RuntimeError("无法确认运行模式，请先停止再选择启动模式")
    stop_core()
    return start_core(mode)


def update_subscription(url):
    if url:
        with open(SUB_FILE, "w", encoding="utf-8") as f:
            f.write(url + "\n")
        os.chmod(SUB_FILE, 0o600)
    elif os.path.isfile(SUB_FILE):
        with open(SUB_FILE, encoding="utf-8") as f:
            url = f.read().strip()
    if not url:
        raise ValueError("请填写订阅链接")
    result = apply_subscription(fetch_subscription(url))
    if pid_alive(read_pid()):
        restart_core(pid_mode(read_pid()) or "normal")
        result["message"] += "，内核已自动重启生效"
    return result


def select_node(group, name):
    if not group or not name:
        raise ValueError("缺少 group/name")
    controller_api("PUT", f"/proxies/{urllib.parse.quote(group, safe='')}",
                   {"name": name})
    return {"ok": True, "message": f"已切换 {group} -> {name}"}


def set_mode(mode):
    if mode not in ("rule", "global", "direct"):
        raise ValueError("mode 只能是 rule/global/direct")
    controller_api("PATCH", "/configs", {"mode": mode})
    return {"ok": True, "message": f"运行模式已切换为 {mode}"}


def clean_runtime():
    stop_core()
    removed = []
    for name in ("config.yaml", "config-tun.yaml", "subscription.url",
                 "clash.pid", "clash.log", "cache.db", "cache.db-shm",
                 "cache.db-wal"):
        p = os.path.join(BASE_DIR, name)
        if os.path.isfile(p):
            os.remove(p)
            removed.append(name)
    return {"ok": True, "message": "已清理运行文件（内核与 Geo 预置组件保留）",
            "removed": removed}


# ---------------------------------------------------------------- HTTP 层
class Handler(BaseHTTPRequestHandler):
    server_version = "ClashPanel/1.0"

    def log_message(self, fmt, *args):  # 静默访问日志，避免刷屏
        pass

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _authorized(self):
        token = panel_token()
        if not token:
            return True
        given = (self.headers.get("X-Panel-Token", "")
                 or urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("token", [""])[0])
        return hmac.compare_digest(given, token)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}")

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/":
            return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        if not self._authorized():
            return self._json(401, {"ok": False, "error": "令牌不正确（URL 后加 ?token=面板令牌）"})
        try:
            if path == "/api/system-proxy":
                return self._json(200, system_proxy_status())
            if path == "/api/status":
                status = core_status()
                if status["running"]:
                    try:
                        status["version"] = controller_api("GET", "/version", timeout=3).get("version")
                        status["run_mode"] = controller_api("GET", "/configs", timeout=3).get("mode")
                    except Exception:
                        pass
                return self._json(200, status)
            if path == "/api/nodes":
                return self._json(200, list_nodes())
            if path == "/api/logs":
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                return self._json(200, {"logs": tail_log(int(qs.get("lines", ["200"])[0]))})
            return self._json(404, {"ok": False, "error": "not found"})
        except Exception as e:
            return self._json(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if not self._authorized():
            return self._json(401, {"ok": False, "error": "令牌不正确"})
        try:
            body = self._body()
            if path == "/api/system-proxy":
                return self._json(200, set_system_proxy(body.get("enabled")))
            if path == "/api/start":
                return self._json(200, start_core(body.get("mode", "normal")))
            if path == "/api/stop":
                return self._json(200, stop_core())
            if path == "/api/restart":
                return self._json(200, restart_core(body.get("mode")))
            if path == "/api/subscription":
                url = (body.get("url") or "").strip()
                return self._json(200, update_subscription(url))
            if path == "/api/subscription/paste":
                result = apply_subscription(body.get("content") or "")
                return self._json(200, result)
            if path == "/api/nodes/select":
                group, name = body.get("group"), body.get("name")
                return self._json(200, select_node(group, name))
            if path == "/api/nodes/test":
                names = body.get("names") or []
                if not names:
                    raise ValueError("没有要测速的节点")
                return self._json(200, test_delays(names, int(body.get("timeout") or 5000)))
            if path == "/api/mode":
                mode = body.get("mode")
                return self._json(200, set_mode(mode))
            if path == "/api/clean":
                return self._json(200, clean_runtime())
            return self._json(404, {"ok": False, "error": "not found"})
        except Exception as e:
            return self._json(500, {"ok": False, "error": str(e)})


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clash 面板</title>
<style>
body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#0f1420;color:#e6ebf5}
.wrap{max-width:980px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:22px;margin:8px 0 16px}
.card{background:#182034;border:1px solid #263252;border-radius:12px;padding:16px;margin-bottom:14px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
button{background:#2b6cb0;color:#fff;border:0;border-radius:8px;padding:8px 14px;cursor:pointer;font-size:14px}
button.secondary{background:#33415e}button.danger{background:#9b2c2c}button:disabled{opacity:.5;cursor:wait}
input,textarea,select{background:#0f1729;color:#e6ebf5;border:1px solid #33415e;border-radius:8px;padding:8px;font-size:14px}
input[type=text]{flex:1;min-width:260px}textarea{width:100%;min-height:70px;box-sizing:border-box}
.badge{display:inline-block;padding:2px 10px;border-radius:99px;font-size:12px;background:#33415e}
.on{background:#276749}.off{background:#9b2c2c}
.node{display:flex;justify-content:space-between;gap:8px;padding:8px 10px;border:1px solid #263252;border-radius:8px;margin:6px 0;cursor:pointer}
.node:hover{border-color:#2b6cb0}.node.current{border-color:#48bb78;background:#16281e}
.delay{color:#9ae6b4;font-variant-numeric:tabular-nums}.muted{color:#93a4c3;font-size:13px}
pre{background:#0a0f1c;border-radius:8px;padding:12px;max-height:320px;overflow:auto;font-size:12px;white-space:pre-wrap}
#msg{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#1a365d;color:#fff;
padding:10px 18px;border-radius:10px;display:none;max-width:90vw;box-shadow:0 4px 24px rgba(0,0,0,.5)}
</style></head><body><div class="wrap">
<h1>Clash / Mihomo 面板</h1>

<div class="card"><div class="row" id="status">加载中…</div>
<div class="row" style="margin-top:12px">
<button onclick="act('/api/start',{mode:'normal'})">▶ 启动普通代理</button>
<button onclick="act('/api/start',{mode:'tun'})">▶ 启动 TUN（需 root）</button>
<button class="secondary" onclick="act('/api/restart',{})">↻ 重启</button>
<button class="danger" onclick="act('/api/stop',{})">■ 停止</button>
<span class="muted">运行模式：</span>
<select id="runmode" onchange="act('/api/mode',{mode:this.value})">
<option value="rule">规则</option><option value="global">全局</option><option value="direct">直连</option></select>
</div><p class="muted">本机代理地址 http://127.0.0.1:__MIXED_PORT__（HTTP/SOCKS 混合端口）</p>
<button id="systemproxy" disabled>系统代理</button> <span class="muted">新开终端生效</span></div>

<div class="card"><b>订阅</b>
<div class="row" style="margin-top:10px">
<input type="text" id="suburl" placeholder="粘贴订阅链接（留空则用已保存的链接更新）">
<button onclick="updateSub()">更新订阅</button></div>
<details style="margin-top:10px"><summary class="muted">完全离线导入：粘贴订阅内容 / 配置 YAML / 节点链接</summary>
<textarea id="paste" placeholder="粘贴 Clash YAML、base64 订阅或 vless:// 等节点链接（每行一个）"></textarea>
<button class="secondary" onclick="pasteSub()">导入粘贴内容</button></details></div>

<div class="card"><div class="row"><b>节点</b>
<select id="group" onchange="renderNodes()"></select>
<select id="country" onchange="renderNodes()"><option value="">全部地区</option></select>
<input type="text" id="search" placeholder="搜索节点" oninput="renderNodes()" style="flex:1;min-width:140px">
<button class="secondary" onclick="loadNodes()">刷新</button>
<button onclick="testNodes(false)">测速当前列表</button>
<button onclick="testNodes(true)">测速并选最快</button></div>
<div id="nodes" style="margin-top:10px"><p class="muted">内核启动后这里显示节点。</p></div></div>

<div class="card"><div class="row"><b>日志</b>
<button class="secondary" onclick="loadLogs()">刷新日志</button>
<button class="danger" onclick="if(confirm('停止内核并删除配置/订阅/日志？内核与 Geo 预置组件会保留。'))act('/api/clean',{})">清理运行文件</button>
</div><pre id="logs">（暂无）</pre></div>
</div><div id="msg"></div>
<script>
const token=new URLSearchParams(location.search).get('token')||localStorage.getItem('panel_token')||'';
if(token)localStorage.setItem('panel_token',token);
let groups=[],delays={};
function msg(t){const m=document.getElementById('msg');m.textContent=t;m.style.display='block';
clearTimeout(m._t);m._t=setTimeout(()=>m.style.display='none',4200);}
async function api(path,body){const r=await fetch(path,{method:body?'POST':'GET',
headers:{'Content-Type':'application/json','X-Panel-Token':token},
body:body?JSON.stringify(body):undefined});const d=await r.json().catch(()=>({}));
if(!r.ok)throw new Error(d.error||('HTTP '+r.status));return d;}
async function act(path,body){try{const d=await api(path,body);msg(d.message||'完成');}
catch(e){msg('失败：'+e.message);}refresh();}
async function updateSub(){msg('正在拉取订阅…');
try{const d=await api('/api/subscription',{url:document.getElementById('suburl').value.trim()});
msg(d.message);}catch(e){msg('失败：'+e.message);}refresh();}
async function pasteSub(){try{const d=await api('/api/subscription/paste',
{content:document.getElementById('paste').value});msg(d.message+'，请启动/重启内核生效');}
catch(e){msg('失败：'+e.message);}refresh();}
async function refreshProxy(){
const button=document.getElementById('systemproxy');
try{const p=await api('/api/system-proxy');
button.textContent='系统代理 '+(p.enabled?'开 · '+p.port:'关')+'（'+(p.root?'root ':'')+p.home+'）';
button.disabled=false;
button.onclick=()=>act('/api/system-proxy',{enabled:!p.enabled});
}catch(e){button.disabled=true;button.textContent='系统代理读取失败';}}
async function refresh(){refreshProxy();try{const s=await api('/api/status');
document.getElementById('status').innerHTML=
`<span class="badge ${s.running?'on':'off'}">${s.running?'运行中':s.abnormal?'异常：端口未监听':'未运行'}</span>`+
(s.pid?`<span class="badge">${s.mode==='tun'?'TUN 模式':s.mode==='normal'?'普通模式':'未知模式'}（${(s.owner||'未知').replaceAll('&','&amp;').replaceAll('<','&lt;')}） · PID ${s.pid}</span>`:'')+
`<span class="badge">内核 ${s.core_installed?'已安装':'未安装（运行 setup.sh）'}</span>`+
`<span class="badge">配置 ${s.config_exists?'已有':'无'}</span>`+
`<span class="badge">Geo ${s.geoip_ready&&s.geosite_ready?'已预置':'缺失'}</span>`+
(s.version?`<span class="badge">${s.version}</span>`:'');
if(s.run_mode)document.getElementById('runmode').value=s.run_mode;
if(s.running)loadNodes();}catch(e){document.getElementById('status').textContent='状态获取失败：'+e.message;}}
async function loadNodes(){try{const d=await api('/api/nodes');groups=d.groups;
const sel=document.getElementById('group'),cur=sel.value;
sel.innerHTML=groups.map(g=>`<option value="${g.name}">${g.name}（${g.nodes.length}）</option>`).join('');
if(groups.some(g=>g.name===cur))sel.value=cur;renderNodes();}
catch(e){document.getElementById('nodes').innerHTML='<p class="muted">节点获取失败：'+e.message+'</p>';}}
function currentGroup(){return groups.find(g=>g.name===document.getElementById('group').value);}
function visibleNodes(){const g=currentGroup();if(!g)return[];
const c=document.getElementById('country').value,q=document.getElementById('search').value.trim().toLowerCase();
return g.nodes.filter(n=>(!c||n.country===c)&&(!q||n.name.toLowerCase().includes(q)));}
function renderNodes(){const g=currentGroup();if(!g)return;
const csel=document.getElementById('country'),ccur=csel.value;
const countries=[...new Set(g.nodes.map(n=>n.country))];
csel.innerHTML='<option value="">全部地区</option>'+countries.map(c=>`<option>${c}</option>`).join('');
if(countries.includes(ccur))csel.value=ccur;
document.getElementById('nodes').innerHTML=
`<p class="muted">策略组 ${g.name} · 当前：${g.now||'—'}（点击节点切换）</p>`+
visibleNodes().map(n=>{const d=delays[n.name]!==undefined?delays[n.name]:n.delay;
return `<div class="node ${n.name===g.now?'current':''}" onclick="selectNode('${g.name.replace(/'/g,"\\'")}','${n.name.replace(/'/g,"\\'")}')">
<span>${n.name} <span class="muted">${n.country} · ${n.type}</span></span>
<span class="delay">${d?d+' ms':''}</span></div>`;}).join('')||'<p class="muted">无匹配节点</p>';}
async function selectNode(group,name){try{const d=await api('/api/nodes/select',{group,name});
msg(d.message);}catch(e){msg('失败：'+e.message);}loadNodes();}
async function testNodes(pickFastest){const nodes=visibleNodes();if(!nodes.length)return msg('当前列表没有节点');
msg('测速中（'+nodes.length+' 个）…');
try{const d=await api('/api/nodes/test',{names:nodes.map(n=>n.name)});
d.results.forEach(r=>delays[r.name]=r.delay);renderNodes();
const best=d.results.find(r=>r.delay);
if(best&&pickFastest)await selectNode(document.getElementById('group').value,best.name);
else msg(best?('最快：'+best.name+' '+best.delay+' ms'):'全部测速失败');}
catch(e){msg('测速失败：'+e.message);}}
async function loadLogs(){try{const d=await api('/api/logs?lines=200');
document.getElementById('logs').textContent=d.logs||'（暂无日志）';}
catch(e){msg('日志失败：'+e.message);}}
refresh();loadLogs();setInterval(refresh,15000);
</script></body></html>
""".replace("__MIXED_PORT__", str(MIXED_PORT))


def main():
    host = os.environ.get("PANEL_HOST", "127.0.0.1")
    port = int(os.environ.get("PANEL_PORT", "9097"))
    if host not in ("127.0.0.1", "localhost", "::1") and not panel_token():
        print("拒绝启动：监听非本机地址时必须先设置 PANEL_TOKEN 或运行 ./setup.sh 生成令牌",
              file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((host, port), Handler)
    token = panel_token()
    suffix = f"?token={token}" if token else ""
    print(f"Clash 面板已启动: http://{host}:{port}/{suffix}")
    print(f"项目目录: {BASE_DIR}（Ctrl+C 停止面板，不影响已启动的内核）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
