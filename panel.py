"""Clash/Mihomo 终端界面的内核管理、订阅、节点和代理设置。"""
import base64
import concurrent.futures
import http.client
import json
import os
import pwd
import re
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
import uuid

BASE_DIR = os.path.abspath(os.environ.get("CLASH_DIR") or os.path.dirname(os.path.abspath(__file__)))
CORE_BIN = os.path.join(BASE_DIR, "clash")
CONFIG = os.path.join(BASE_DIR, "config.yaml")
TUN_CONFIG = os.path.join(BASE_DIR, "config-tun.yaml")
PID_FILE = os.path.join(BASE_DIR, "clash.pid")
LOG_FILE = os.path.join(BASE_DIR, "clash.log")
SUB_FILE = os.path.join(BASE_DIR, "subscription.url")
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
        # sudo 子进程无法 waitpid 回收原 TUI 的子进程。
        try:
            with open(f"/proc/{pid}/stat", "rb") as stat:
                return not stat.read().rpartition(b") ")[2].startswith(b"Z ")
        except OSError:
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
        "subscription_saved": os.path.isfile(SUB_FILE) or subscription_path().is_file(),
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
    return result.stdout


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


def stop_core(expected=None):
    pid = effective_pid()
    if expected and pid != expected[0]:
        raise RuntimeError("内核进程已变化，请刷新后重试")
    if pid is None:
        remove_pid()
        return {"ok": True, "message": "内核未运行", **core_status()}
    for sig, attempts in ((signal.SIGTERM, 50), (signal.SIGKILL, 10)):
        if expected:
            # sudo 验证或等待退出期间，PID 文件和进程都可能变化。
            argv = os.fsdecode(Path(f"/proc/{pid}/cmdline").read_bytes()).rstrip("\0").split("\0")
            if not matches_core(argv) or (pid, pid_owner(pid), pid_mode(pid)) != expected:
                raise RuntimeError("无法确认原内核身份，请刷新后重试")
        signal_core(pid, sig)
        for _ in range(attempts):
            # 回收本面板启动的子进程，避免把僵尸进程当作仍在运行。
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            if not pid_alive(pid):
                if not expected or read_pid() == pid:
                    remove_pid()
                return {"ok": True, "message": "已停止", **core_status()}
            time.sleep(0.2)
    raise RuntimeError(f"停止超时，进程 {pid} 仍存在")


def project_owner():
    return pwd.getpwuid(os.stat(BASE_DIR).st_uid)


def start_normal_as(account):
    if account.pw_uid == 0:
        return start_core("normal")
    # 整个启动流程都降权，包括清理旧缓存、配置校验和 PID/日志写入。
    env = dict(os.environ, CLASH_DIR=BASE_DIR, CLASH_MIXED_PORT=str(MIXED_PORT),
               CLASH_CONTROLLER_PORT=str(CONTROLLER_PORT))
    child = subprocess.run(
        ["runuser", "-u", account.pw_name, "--", sys.executable, "-I",
         os.path.abspath(__file__), "--start-normal", str(account.pw_uid)],
        env=env, capture_output=True, text=True)
    if child.returncode:
        raise RuntimeError(child.stderr.strip() or f"runuser 退出码 {child.returncode}")
    result = json.loads(child.stdout)
    if result.get("owner") != account.pw_name:
        raise RuntimeError("运行中的内核用户与目录主人不一致")
    return result


def sudo_tun(pid=None, owner=None):
    args = [] if pid is None else [str(pid), owner]
    try:
        output = sudo_noninteractive(
            "/usr/bin/env", f"CLASH_DIR={BASE_DIR}", f"CLASH_MIXED_PORT={MIXED_PORT}",
            f"CLASH_CONTROLLER_PORT={CONTROLLER_PORT}", sys.executable, "-I",
            os.path.abspath(__file__), "--start-tun", *args)
        result = json.loads(output)
    except (OSError, RuntimeError, ValueError) as error:
        if pid is None:
            raise
        state = "旧内核仍在运行" if pid_alive(pid) else "旧内核已停止"
        if isinstance(error, SudoPasswordRequired):
            raise SudoPasswordRequired(f"{state}：{error}") from error
        raise RuntimeError(f"{state}：{error}") from error
    if not result.get("ok"):
        raise RuntimeError(result["message"])
    return result


def root_tun(args):
    if os.geteuid() != 0:
        raise RuntimeError("启动 TUN 需要 root")
    if not args:
        result = start_core("tun")
        if result.get("mode") != "tun":
            raise RuntimeError("已有其他模式的内核在运行，请刷新后确认切换")
        return result
    if (len(args) != 2 or not re.fullmatch(r"[1-9][0-9]{0,9}", args[0])
            or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*[$]?", args[1])):
        raise ValueError("切换参数无效，旧内核尚未停止")
    return switch_core("tun", int(args[0]), args[1])


def switch_core(mode, pid, owner, target=None):
    previous = "normal" if mode == "tun" else "tun"
    try:
        if mode == "normal" and os.geteuid() == 0:
            account = project_owner()
            if target is not None and target != account:
                raise RuntimeError("项目目录主人已变化，请重新确认")
            target = account
        else:
            target = None
        stop_core(expected=(pid, owner, previous))
    except Exception as error:
        alive = pid_alive(pid)
        state = "旧内核仍在运行" if alive else "旧内核已停止"
        if alive and isinstance(error, SudoPasswordRequired):
            raise SudoPasswordRequired(f"{state}：{error}") from error
        raise RuntimeError(f"{state}，停止操作失败：{error}") from error
    try:
        result = start_normal_as(target) if target else start_core(mode)
        if result.get("mode", mode) != mode:
            raise RuntimeError("已有其他模式的内核在运行")
        return result
    except Exception as error:
        raise RuntimeError(f"旧内核已停止，新内核启动失败：{error}") from error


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
        write_private(Path(path), finalize_yaml(base_yaml, tun).encode())
    node_count = len(re.findall(r"(?m)^\s*-\s*name:", base_yaml)) or None
    return {"ok": True, "message": "配置已更新（普通 + TUN 双份）", "nodes_hint": node_count}


SUBSCRIPTION_USER_AGENTS = (
    "clash.meta/v1.19.32",
    "ClashforWindows/0.20.39",
    "clash-verge/v2.4.2",
)


def fetch_subscription(url):
    try:
        return _download_subscription(url, {})
    except (OSError, http.client.HTTPException) as direct_error:
        if isinstance(direct_error, urllib.error.HTTPError) and direct_error.code not in (403, 406):
            raise
        try:
            port = MIXED_PORT
            if port_open(port):
                proxy = f"http://127.0.0.1:{port}"
                result = _download_subscription(url, {"http": proxy, "https": proxy})
                if isinstance(direct_error, urllib.error.HTTPError):
                    direct_error.close()
                return result
        except urllib.error.HTTPError as proxy_error:
            proxy_error.close()
        except (OSError, http.client.HTTPException):
            pass
        raise


def _download_subscription(url, proxies):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    for attempt, ua in enumerate(SUBSCRIPTION_USER_AGENTS, start=1):
        req = urllib.request.Request(url, headers={
            "User-Agent": ua,
            "Accept": "text/plain, application/yaml, application/x-yaml, */*"})
        try:
            resp = opener.open(req, timeout=30)
        except urllib.error.HTTPError as exc:
            if exc.code not in (403, 406) or attempt == len(SUBSCRIPTION_USER_AGENTS):
                raise
            exc.close()
            continue
        with resp as response:
            return response.read().decode("utf-8", "ignore"), parse_traffic(response.headers.get("subscription-userinfo"))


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


def subscription_path():
    return Path(SUB_FILE).with_name("subscriptions.json")


def subscription_domain(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("请输入有效的 HTTP(S) 订阅链接")
    return parts.hostname


def new_subscription(url, name=""):
    domain = subscription_domain(url)
    return dict(id=uuid.uuid4().hex, name=name.strip() or domain, url=url,
                updated=None, traffic=None)


def save_subscriptions(state):
    if not state["subscriptions"]:
        subscription_path().unlink(missing_ok=True)
        return
    data = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    write_private(subscription_path(), data.encode())


def load_subscriptions():
    path = subscription_path()
    if path.exists():
        if path.stat().st_mode & 0o777 != 0o600:
            path.chmod(0o600)
        state = json.loads(path.read_text(encoding="utf-8"))
        for item in state["subscriptions"]:
            if item.get("source") == "local":
                local_cache_path(item["id"])
            if item.get("source") != "local" or item["url"]:
                subscription_domain(item["url"])
            if not item["name"] or not item["id"]:
                raise ValueError("订阅名称或 ID 为空")
        return state
    state = dict(active_id=None, subscriptions=[])
    legacy = Path(SUB_FILE)
    if legacy.is_file():
        url = legacy.read_text(encoding="utf-8").strip()
        if url:
            item = new_subscription(url)
            state = dict(active_id=item["id"], subscriptions=[item])
            save_subscriptions(state)
            legacy.unlink()
    return state


def parse_traffic(header):
    values = {}
    for field in (header or "").split(";"):
        key, _, value = field.partition("=")
        if re.fullmatch(r"[0-9]{1,20}", value.strip()):
            values[key.strip().lower()] = int(value)
    if not values.get("total") or not {"upload", "download"} <= values.keys():
        return None
    return {key: values.get(key) for key in ("upload", "download", "total", "expire")}


def install_subscription(state, raw, restart=True):
    paths = [Path(CONFIG), Path(TUN_CONFIG)]
    before = {p: p.read_bytes() if p.exists() else None for p in paths}
    mode = None
    restarted = False
    try:
        result = apply_subscription(raw)
        if restart:
            pid = read_pid()
            if pid_alive(pid) or (pid := effective_pid()) is not None:
                mode = pid_mode(pid) or "normal"
                restart_core(mode)
                restarted = True
                result["message"] += "，内核已自动重启生效"
        if state is not None:
            save_subscriptions(state)
        return result
    except Exception as error:
        failures = []
        for path, data in before.items():
            try:
                if not path.exists() or path.read_bytes() != data:
                    apply_file(path, data)
            except OSError as exc:
                failures.append(str(exc))
        if mode and not failures:
            try:
                if restarted:
                    restart_core(mode)
                elif effective_pid() is None:
                    start_core(mode)
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            raise RuntimeError(f"{error}，回滚异常：{'、'.join(failures)}") from error
        raise


def local_cache_path(item_id):
    if not re.fullmatch(r"[0-9a-f]{32}", item_id):
        raise ValueError("本地订阅 ID 无效")
    return subscription_path().parent / "subscriptions-cache" / (item_id + ".yaml")


def save_local_content(state, item, raw, restart=True):
    path = local_cache_path(item["id"])
    path.parent.mkdir(mode=0o700, exist_ok=True)
    previous = path.read_bytes() if path.exists() else None
    write_private(path, raw.encode("utf-8"), 0o600)
    try:
        if state["active_id"] == item["id"]:
            return install_subscription(state, raw, restart=restart)
        save_subscriptions(state)
        return {"ok": True, "message": "已刷新本地订阅"}
    except Exception:
        apply_file(path, previous)
        raise


def import_local(raw, name="本地订阅", url=""):
    state = load_subscriptions()
    if url:
        subscription_domain(url)
    item = dict(id=uuid.uuid4().hex, name=name.strip() or "本地订阅", source="local",
                url=url, updated=int(time.time()), traffic=None)
    state["subscriptions"].append(item)
    state["active_id"] = item["id"]
    result = save_local_content(state, item, raw, restart=False)
    result["imported_id"] = item["id"]
    return result


def manage_subscription(action, item_id=None, name="", url=""):
    state = load_subscriptions()
    items = state["subscriptions"]
    adding = action == "add"
    if adding:
        if any(row["url"] == url for row in items):
            raise ValueError("该订阅链接已保存")
        item = new_subscription(url, name)
        items.append(item)
        if len(items) == 1:
            action = "switch"
    else:
        item = next((row for row in items if row["id"] == item_id), None)
        if not item:
            raise ValueError("未找到订阅")
    local = item.get("source") == "local"
    active = state["active_id"] == item["id"]
    if action == "delete":
        if active:
            raise ValueError("请先切换到其他订阅，再删除当前订阅")
        if local:
            path = local_cache_path(item_id)
            previous = path.read_bytes() if path.exists() else None
            path.unlink(missing_ok=True)
        items.remove(item)
        try:
            save_subscriptions(state)
        except Exception:
            if local and previous is not None:
                write_private(path, previous, 0o600)
            raise
        return {"ok": True, "message": "已删除订阅"}
    elif action == "link" and local:
        if url:
            subscription_domain(url)
        item["url"] = url
        message = "已更新本地订阅链接"
    elif action == "rename":
        item["name"] = name.strip() or (item["name"] if local else subscription_domain(item["url"]))
        message = "已修改订阅名称"
    elif action in ("add", "switch", "refresh"):
        if local and action == "switch":
            raw = local_cache_path(item_id).read_text(encoding="utf-8")
            state["active_id"] = item_id
            return install_subscription(state, raw)
        if local and not item["url"]:
            raise ValueError("未填写链接，请按 l 重新本地导入更新，或按 u 设置链接")
        try:
            response = fetch_subscription(item["url"])
        except Exception as exc:
            if adding:
                raise RuntimeError(f"下载失败，可按 l 改用本地导入。{exc}") from exc
            if local:
                raise RuntimeError(f"刷新失败，已保留本地缓存。{exc}") from exc
            raise
        raw, traffic = response if isinstance(response, tuple) else (response, None)
        item.update(updated=int(time.time()), traffic=traffic)
        if local:
            try:
                normalize_subscription(raw)
            except ValueError as exc:
                raise ValueError(f"刷新失败，已保留本地缓存。{exc}") from exc
            return save_local_content(state, item, raw)
        if action == "switch" or active:
            state["active_id"] = item["id"]
            return install_subscription(state, raw)
        normalize_subscription(raw)
        message = "已添加订阅" if action == "add" else "已刷新订阅"
    else:
        raise ValueError("未知订阅操作")
    save_subscriptions(state)
    return {"ok": True, "message": message}


def update_subscription(url):
    state = load_subscriptions()
    for item in state["subscriptions"]:
        if (url and item["url"] == url) or (not url and item["id"] == state["active_id"]):
            return manage_subscription("switch", item["id"])
    if not url:
        raise ValueError("请填写订阅链接")
    return manage_subscription("add", url=url)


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
    cache = Path(BASE_DIR) / "subscriptions-cache"
    if cache.is_dir() and not cache.is_symlink():
        for path in cache.glob("*.yaml"):
            if re.fullmatch(r"[0-9a-f]{32}", path.stem):
                path.unlink()
                removed.append(str(path.relative_to(BASE_DIR)))
    for name in ("config.yaml", "config-tun.yaml", "subscription.url", "subscriptions.json",
                 "clash.pid", "clash.log", "cache.db", "cache.db-shm",
                 "cache.db-wal", "panel.token"):
        p = os.path.join(BASE_DIR, name)
        if os.path.isfile(p):
            os.remove(p)
            removed.append(name)
    return {"ok": True, "message": "已清理运行文件（内核与 Geo 预置组件保留）",
            "removed": removed}


if __name__ == "__main__" and sys.argv[1:2] == ["--start-normal"]:
    if os.geteuid() == 0 or os.geteuid() != int(sys.argv[2]):
        sys.exit("启动用户与确认的目录主人不一致")
    try:
        print(json.dumps(start_core("normal")))
    except Exception as error:
        sys.exit(str(error))

if __name__ == "__main__" and sys.argv[1:2] == ["--start-tun"]:
    try:
        result = root_tun(sys.argv[2:])
    except Exception as error:
        result = {"ok": False, "message": str(error)}
    print(json.dumps(result))
