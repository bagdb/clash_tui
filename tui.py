"""Clash/Mihomo 全屏终端面板。只有主线程访问 curses。"""
from contextlib import contextmanager
import curses
import os
import queue
import subprocess
import threading
import time
import unicodedata
import urllib.request
from http.client import HTTPException
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import panel

MAX_CONTENT_WIDTH = 116
TABS = ("状态", "节点", "订阅", "测试", "设置", "日志")
MODES = {"rule": "规则", "global": "全局", "direct": "直连"}
ACTIONS = ("启动普通代理", "启动 TUN（需 root）", "重启", "停止", "运行模式", "策略组", "清理运行文件")
PORTS = ("混合代理端口", "控制端口")
SUBS = ("订阅链接", "本地文件路径")
HELP = (
    ("Tab / Shift-Tab", "切换页签"),
    ("↑↓  k/j", "移动或选择输入框"),
    ("PgUp/PgDn  g/G", "翻页、跳首尾（列表）"),
    ("Enter  r", "确认、刷新（日志跳末尾）"),
    ("弹窗", "切换内核或清理按 y 确认，失败按任意键关闭"),
    ("?  q", "关闭帮助、退出"),
    ("← → / Enter", "状态 · 切模式或切组，Enter 选节点"),
    ("[ ]  ← →", "节点 · 切换组、地区"),
    ("/", "节点 · 搜索，留空清除"),
    ("t / f", "测速 / 测后选最快，中途可 Enter 切换"),
    ("↑↓ Enter r", "订阅 · 选择、切换、刷新"),
    ("a e d l", "订阅 · 添加、改名、删除、本地导入"),
    ("Enter  t/r", "测试 · 单站 / 全部站点"),
    ("输入 Enter Esc", "设置 · 改端口、保存、恢复"),
    ("退格  Enter  Esc", "删除、提交、取消"),
)
BOLD, DIM, REV = curses.A_BOLD, curses.A_DIM, curses.A_REVERSE


def palette(use_color=True):
    styles = {"normal": 0, "cyan": BOLD, "green": BOLD, "yellow": BOLD,
              "red": REV | BOLD, "dim": DIM}
    result = {(key, selected): (REV | BOLD) if selected else attr
              for key, attr in styles.items() for selected in (False, True)}
    if use_color and curses.has_colors() and curses.COLORS >= 8:
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            background = curses.COLOR_BLACK
        default = -1 if background == -1 else curses.COLOR_WHITE
        colors = {"normal": default, "dim": default, "cyan": curses.COLOR_CYAN,
                  "green": curses.COLOR_GREEN, "yellow": curses.COLOR_YELLOW,
                  "red": curses.COLOR_RED}
        # ANSI 0–15 随终端主题变化。256 色下用色立方的纯白和深蓝。
        white, blue = ((231, 25) if curses.COLORS >= 256 else
                       (15 if curses.COLORS >= 16 else curses.COLOR_WHITE, curses.COLOR_BLUE))
        try:
            curses.init_pair(1, white, blue)
            for key in styles:
                result[key, True] = curses.color_pair(1) | BOLD
        except curses.error:
            pass
        for i, (key, fg) in enumerate(colors.items(), 2):
            if i >= curses.COLOR_PAIRS:
                break
            try:
                curses.init_pair(i, fg, background)
                result[key, False] = curses.color_pair(i) | (DIM if key == "dim" else 0)
            except curses.error:
                break
        # 固定文字和底色，避免反显时文字沿用终端的默认背景色。
        for i, (key, fg, bg) in enumerate((
                ("normal_badge", curses.COLOR_BLACK, curses.COLOR_YELLOW),
                ("tun_badge", curses.COLOR_WHITE, curses.COLOR_MAGENTA)), len(colors) + 2):
            if i >= curses.COLOR_PAIRS:
                break
            try:
                curses.init_pair(i, fg, bg)
                result[key, False] = curses.color_pair(i)
            except curses.error:
                break
    result.setdefault(("normal_badge", False), result["yellow", False] | REV)
    result.setdefault(("tun_badge", False), result["normal", True])
    return result


def delay_level(ms, tested=False):
    # 沿用 f3fb867 的有效延迟分级：<150 ms 绿，150–400 ms 黄，>400 ms 红。
    if ms is None and not tested:
        return "dim"
    if not ms or ms < 0 or ms > 400:
        return "red"
    return "green" if ms < 150 else "yellow"


SITES = (
    ("Apple", "https://www.apple.com"),
    ("GitHub", "https://github.com"),
    ("Google", "https://www.google.com"),
    ("YouTube", "https://www.youtube.com"),
    ("ChatGPT", "https://chatgpt.com"),
    ("Claude", "https://claude.ai"),
    ("Gemini", "https://gemini.google.com"),
    ("OpenAI API", "https://api.openai.com"),
    ("Anthropic API", "https://api.anthropic.com"),
    ("X", "https://x.com"),
)


def site_class(code):
    if code is None:
        return "fail"
    if code == 200:
        return "ok"
    if 300 <= code < 400:
        return "redirect"
    return "blocked" if code in (401, 403, 429, 451) else "error"


def site_result(code=None, ms=None, reason=""):
    kind = site_class(code)
    if kind == "fail":
        return f"✗ 失败：{reason}", "red"
    label, color = {
        "ok": ("✓ 可达", delay_level(ms)),
        "redirect": ("! 非200", "yellow"),
        "blocked": ("! 受限", "yellow"),
        "error": ("✗ 异常", "red"),
    }[kind]
    return f"{label} {ms} ms HTTP {code}", color


class LocalProxy(urllib.request.ProxyHandler):
    def proxy_open(self, req, proxy, scheme):
        # 始终通过本机代理建立 HTTPS 隧道，忽略环境中的 NO_PROXY。
        req.set_proxy(urlsplit(proxy).netloc, "http")


class FirstResponse(urllib.request.HTTPErrorProcessor):
    def https_response(self, request, response):
        # 保留首个状态码，包括重定向和 HTTP 错误。
        return response


def probe_site(url):
    proxy = f"http://127.0.0.1:{panel.MIXED_PORT}"
    opener = urllib.request.build_opener(LocalProxy({"https": proxy}), FirstResponse())
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Clash Core TUI)"})
    start = time.monotonic()
    try:
        with opener.open(request, timeout=8) as response:
            ms = max(1, round((time.monotonic() - start) * 1000))
            return site_result(response.status, ms)
    except (OSError, HTTPException) as error:
        cause = getattr(error, "reason", error)
        if isinstance(cause, TimeoutError):
            return site_result(reason="超时")
        if isinstance(cause, ConnectionRefusedError):
            return site_result(reason="代理拒绝连接")
        return site_result(reason=str(cause) or "连接异常")


def message_level(message):
    if any(word in message for word in ("失败", "错误", "超时", "无可用", "异常")):
        return "red"
    if not message or message.startswith(("处理中", "测速 ")):
        return "cyan"
    return "green"


def scrollbar(top, count, height):
    if height <= 0 or count <= height:
        return 0, max(0, height)
    size = max(1, height * height // count)
    return round((height - size) * top / (count - height)), size


def edit_text(value, raw):
    if KEYS.get(raw) == "erase":
        return value[:-1]
    return value + raw if isinstance(raw, str) and raw.isprintable() else value


def cells(text):
    return sum(char_width(c) for c in text)


def char_width(c):
    if unicodedata.category(c) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def log_level(line):
    for token in line.lower().split():
        level = token.split("level=", 1)[-1].strip('[]"():,')
        if level in ("error", "fatal", "panic"):
            return "red"
        if level in ("warn", "warning"):
            return "yellow"
        if level == "info":
            return "green"
    return "normal"


def site_display(result, color, compact=False):
    if color in ("dim", "cyan"):
        return "○ " + result, color
    if compact:
        result = result.replace(" ms HTTP ", "ms ")
    return result, color


def wrap_cells(text, width):
    if width < 1:
        return []
    lines = []
    for paragraph in text.replace("\r\n", "\n").split("\n"):
        row, used = [], 0
        for char in paragraph:
            if not char.isprintable():
                char = " "
            size = cells(char)
            if size > width:
                char, size = "?", 1
            if used + size > width:
                lines.append("".join(row))
                row, used = [], 0
            row.append(char)
            used += size
        lines.append("".join(row))
    return lines


def input_tail(value, width):
    return clip(reversed(value), width)[::-1]


KEYS = {
    curses.KEY_UP: "up", "k": "up", curses.KEY_DOWN: "down", "j": "down",
    curses.KEY_LEFT: "left", curses.KEY_RIGHT: "right",
    curses.KEY_NPAGE: "next", curses.KEY_PPAGE: "prev",
    "\t": "tab", curses.KEY_BTAB: "backtab", "\x1b": "esc",
    "\n": "enter", "\r": "enter", curses.KEY_ENTER: "enter",
    curses.KEY_BACKSPACE: "erase", "\b": "erase", "\x7f": "erase",
}


def cycle(items, current, step):
    return items[(items.index(current) + step) % len(items)] if current in items else items[0]


def default_group(groups):
    candidates = [g for g in groups if g["name"] != "GLOBAL"]
    selectors = [g for g in candidates if str(g["type"]).lower() in ("selector", "select")]
    for group in selectors:
        if "节点选择" in group["name"]:
            return group["name"]
    if selectors:
        return selectors[0]["name"]
    return next((g["name"] for g in candidates if g["nodes"]),
                candidates[0]["name"] if candidates else "")


def filter_nodes(nodes, query="", region="全部"):
    query = query.casefold()
    return [n for n in nodes if (region == "全部" or n["country"] == region)
            and query in n["name"].casefold()]


def viewport(index, top, count, height):
    height = max(1, height)
    index = max(0, min(index, count - 1))
    top = max(0, min(top, index, count - height), index - height + 1)
    return index, top


def log_tail(line, offset):
    if not offset:
        return line
    for i, char in enumerate(line):
        size = char_width(char)
        if offset <= 0 and size:
            # Keep the remaining cell of a partially hidden wide glyph blank.
            return " " * -offset + line[i:]
        offset -= size
    return ""


def clip(line, width):
    out = []
    for char in line:
        if not char.isprintable():
            char = " "
        width -= char_width(char)
        if width < 0:
            break
        out.append(char)
    return "".join(out)


def snapshot():
    status = panel.core_status()
    groups = []
    if status["running"]:
        try:
            cfg = panel.controller_api("GET", "/configs", timeout=3)
            status.update(run_mode=str(cfg.get("mode")).lower(),
                          port=cfg.get("mixed-port", panel.MIXED_PORT))
            groups = panel.list_nodes()["groups"]
        except Exception as error:
            status["error"] = str(error)
    return status, groups


def import_file(path):
    path = Path(path).expanduser()
    return panel.import_local(path.read_text(encoding="utf-8-sig"), path.name)


def measure(names, events, cancel):
    best = None
    for start in range(0, len(names), 8):
        if cancel.is_set():
            return
        batch = panel.test_delays(names[start:start + 8])["results"]
        for row in batch:
            delay = row["delay"]
            if delay and delay > 0 and (best is None or delay < best["delay"]):
                best = row
        events.put((batch, f"测速中 {start + len(batch)}/{len(names)}"))
    return best


def select_fastest(group, best):
    panel.select_node(group, best["name"])
    return {"message": f"f 测速完成，{group} 已切换到最快节点 {best['name']}  {best['delay']} ms"}


def relative_time(timestamp):
    if not timestamp:
        return "未更新"
    age = time.time() - timestamp
    for seconds, label in ((86400, "天"), (3600, "小时"), (60, "分钟")):
        if age >= seconds:
            return f"{int(age // seconds)}{label}前"
    return "刚刚"


def traffic_line(traffic):
    used = traffic["upload"] + traffic["download"]
    total = traffic["total"]
    filled = min(12, used * 12 // total)
    bar = "━" * filled + "─" * (12-filled)
    def size(value):
        return f"{value / 2**30:.2f}".rstrip("0").rstrip(".") + "GB"
    line = f"{bar}  {size(used)}/{size(total)}"
    expire = traffic.get("expire")
    if expire and expire < 253402300800:
        line += time.strftime("  %Y-%m-%d 到期", time.localtime(expire))
    return line


class App:
    def __init__(self, screen, pool, probes=None):
        self.measure_pool = ThreadPoolExecutor(max_workers=1)
        self.measurement = self.fastest_job = None
        self.measure_status = ""
        self.selection = None
        self.notice_until = 0
        self.probes = probes
        self.pending = {}
        self.results = {}
        self.screen, self.pool = screen, pool
        self.w = self.start = 0
        self.tab = TABS[0]
        self.status = panel.core_status()
        self.groups = []
        self.group = self.query = self.message = ""
        self.failure = self.refresh_error = ""
        self.subscription_job = False
        self.submitted_field = None
        self.region = "全部"
        self.log_offset = 0
        self.rows, self.logs = [], []
        self.delays = {}
        self.index = self.top = 0
        self.dialog = self.value = ""
        self.pending_switch = None
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.refresh = self.job = None
        self.due = 0
        self.styles = palette("NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb")
        self.fields = ["", ""]
        self.subscriptions, self.active_id = [], None
        self.reload_subscriptions()
        self.reset_ports()

    def reset_ports(self):
        self.ports = [str(panel.MIXED_PORT), str(panel.CONTROLLER_PORT)]
        self.edited_ports = set()

    def refilter(self):
        self.active = next((g for g in self.groups if g["name"] == self.group), {})
        nodes = self.active.get("nodes", [])
        self.regions = ["全部"] + sorted({n["country"] for n in nodes})
        if self.region not in self.regions:
            self.region = "全部"
        self.rows = filter_nodes(nodes, self.query, self.region)

    def cycle_group(self, step):
        if len(self.groups) > 1:
            self.group = cycle([g["name"] for g in self.groups], self.group, step)
            self.region = "全部"
            self.refilter()

    def notify(self, message):
        if message_level(message) == "red":
            self.failure = "\n".join(filter(None, (self.failure, message)))
            self.popup_start = time.monotonic()
            self.message = ""
        else:
            self.message = message
            if message_level(message) == "green" and time.monotonic() >= self.notice_until:
                self.notice(message, seconds=3)

    def notice(self, text, seconds=2):
        self.notice_text = text
        self.notice_until = time.monotonic() + seconds

    def busy(self, *, allow_measurement=False):
        if self.job or (self.measurement and not allow_measurement):
            self.notice("处理中，请稍后重试" if self.job else "测速中，请稍后重试")
            return True
        return False

    def submit(self, func, *args):
        retryable = (panel.stop_core, panel.clean_runtime, panel.restart_core,
                     panel.switch_core, panel.sudo_tun)
        self.subscription_job = func in (panel.manage_subscription, panel.update_subscription, import_file, panel.clean_runtime)
        self.retry = (func, args) if func in retryable else None
        self.job = self.pool.submit(func, *args)
        if not self.measurement:
            self.message = "处理中…"

    def job_result(self):
        try:
            return self.job.result()
        except panel.SudoPasswordRequired:
            if not self.retry:
                raise
        # poll 只在主线程执行。每次操作最多交互验证一次。
        func, args = self.retry
        self.retry = None
        switching = func is panel.switch_core or (func is panel.sudo_tun and args)
        prefix = "旧内核尚未停止，" if switching else ""
        try:
            with self.suspended():
                if subprocess.run(["sudo", "-v"]).returncode:
                    raise RuntimeError(prefix + "sudo 验证失败")
        except OSError as error:
            raise RuntimeError(prefix + f"sudo 验证失败：{error}") from error
        except KeyboardInterrupt:
            raise RuntimeError(prefix + "已取消 sudo 验证") from None
        self.job = self.pool.submit(func, *args)
        return None

    @contextmanager
    def suspended(self):
        curses.def_prog_mode()
        try:
            curses.endwin()
            yield
        finally:
            curses.reset_prog_mode()
            self.screen.refresh()

    def proxy_terminal(self, *, tmux_only=False):
        home = str(Path.home())
        env = panel.proxy_environment(panel.MIXED_PORT)
        tip = f"已设置代理 {env['http_proxy']}，输入 exit 返回 TUI。"
        if os.environ.get("TMUX"):
            # tmux 服务端可能保留旧环境，直接传给新窗口中的 env。
            command = ["tmux", "new-window", "-c", home, "env",
                       *(f"{key}={value}" for key, value in env.items()),
                       "bash", "-c", 'echo "$1" && exec bash -i', "bash", tip]
            try:
                if subprocess.run(command, capture_output=True).returncode == 0:
                    return
            except OSError:
                pass
        if tmux_only:
            return
        try:
            with self.suspended():
                print(tip, flush=True)
                subprocess.run(["bash", "-i"], cwd=home, env={**os.environ, **env})
        except KeyboardInterrupt:
            self.notice("已退出代理终端")
        finally:
            self.refresh = None
            self.due = 0

    def test_sites(self, sites):
        for name, url in sites:
            if name in self.pending:
                continue
            if not self.status.get("running"):
                self.results[name] = site_result(reason="内核未运行")
                continue
            self.results[name] = ("测试中…", "cyan")
            self.pending[name] = self.probes.submit(probe_site, url)

    def poll(self):
        for name, future in list(self.pending.items()):
            if future.done():
                del self.pending[name]
                try:
                    self.results[name] = future.result()
                except Exception as error:
                    self.results[name] = site_result(reason=str(error))
        if self.refresh and self.refresh.done():
            try:
                self.status, groups = self.refresh.result()
                if self.status.get("error"):
                    raise RuntimeError(self.status["error"])
                self.refresh_error = ""
                self.groups = groups
                if not any(g["name"] == self.group for g in self.groups):
                    self.group = default_group(self.groups)
                self.refilter()
            except Exception as error:
                reason = f"刷新失败：{error}"
                if reason != self.refresh_error:
                    self.notify(reason)
                self.refresh_error = reason
            self.refresh = None
            self.due = time.monotonic() + 5
        measured = self.measurement and self.measurement.done()
        while not self.events.empty():
            batch, progress = self.events.get_nowait()
            self.measure_status = progress
            self.delays.update(((self.measure_group, n["name"]), n["delay"]) for n in batch)
        if self.job and self.job.done():
            try:
                result = self.job_result()
                if result is None:
                    return
                if self.selection:
                    group, name = self.selection
                    for item in self.groups:
                        if item["name"] == group:
                            item["now"] = name
                    suffix = f"，f 会为 {self.measure_group} 选最快（如有可用结果）" if self.auto_select else ""
                    self.notice(f"已切换 {group} -> {name}（测速{'已结束' if measured else '继续中'}{suffix}）")
                else:
                    if "enabled" in result and result.get("ok"):
                        state = "已开启" if result["enabled"] else "已关闭"
                        self.notice(f"{state}，clash-tui 退出自动生效，./tui.sh 新标签页或 unset 后 source ~/.bashrc", seconds=8)
                        if result["enabled"] and os.environ.get("TMUX"):
                            self.proxy_terminal(tmux_only=True)
                    if self.job is self.fastest_job:
                        self.measure_status = result["message"]
                    elif not self.measurement or not result.get("ok"):
                        self.notify(result["message"])
                if self.subscription_job:
                    self.reload_subscriptions()
                    self.delays.clear()
                    if self.tab == "订阅":
                        self.index = min(self.index, max(0, len(self.subscriptions)-1))
                        if result.get("imported_id") and not self.dialog:
                            self.index = next(i for i, row in enumerate(self.subscriptions)
                                              if row["id"] == result["imported_id"])
                            self.dialog, self.value = "本地订阅名称", self.subscriptions[self.index]["name"]
                if self.submitted_field and message_level(result["message"]) != "red":
                    i, value = self.submitted_field
                    if self.fields[i] == value:
                        self.fields[i] = ""
                if result.get("ports_saved"):
                    self.reset_ports()
                    self.status["port"] = panel.MIXED_PORT
            except Exception as error:
                if self.job is self.fastest_job:
                    self.measure_status = ""
                self.notify(f"失败：{error}")
            self.submitted_field = None
            if self.job is self.fastest_job:
                self.fastest_job = None
            self.job = self.selection = None
            self.due = 0
        # 手动切换先完成，再提交 f 的最终切换。
        if measured and not self.job:
            try:
                self.measure_status = ""
                best = self.measurement.result()
                if not best:
                    self.notify("测速完成，无可用结果")
                elif self.auto_select:
                    self.submit(select_fastest, self.measure_group, best)
                    self.fastest_job = self.job
                    self.measure_status = "正在切换到最快节点…"
                else:
                    self.measure_status = f"测速完成，最快 {best['delay']} ms  {best['name']}（{self.measure_group}）"
            except Exception as error:
                self.notify(f"测速失败：{error}")
            self.measurement = None
            self.due = 0
        if not self.measurement and not self.job and not self.refresh and time.monotonic() >= self.due:
            self.refresh = self.pool.submit(snapshot)

    def items(self):
        return {"状态": ACTIONS, "订阅": self.subscriptions + list(SUBS), "设置": PORTS + ("系统代理",), "节点": self.rows, "测试": SITES, "日志": self.logs}[self.tab]

    def put(self, y, x, line, color="normal", attr=0, end=None, selected=False):
        limit = min(self.w - 1, end if end is not None else self.w)
        if 0 <= y < self.h and 0 <= x < limit:
            part = clip(line, limit - x)
            try:
                self.screen.addstr(y, x, part, self.styles[color, selected] | (0 if selected else attr))
            except curses.error:
                pass
            return x + cells(part)
        return x

    def box(self, y, x, h, w, title="", focus=False, clear=False, color=None):
        if w < 2 or h < 2:
            return
        color = color or ("cyan" if focus else "dim")
        for offset, corners in ((0, "╭╮"), (h-1, "╰╯")):
            self.put(y+offset, x, corners[0] + "─"*(w-2) + corners[1], color)
        for row in range(y+1, y+h-1):
            if clear:
                self.put(row, x+1, " "*(w-2))
            self.put(row, x, "│", color)
            self.put(row, x+w-1, "│", color)
        if title:
            self.put(y, x+2, f" {title} ", color, BOLD, x+w-1)

    def field(self, y, x, w, title, value, focus):
        self.box(y, x, 3, w, title, focus, True)
        if focus:
            self.put(y+1, x+1, " " * (w-2), selected=True)
        tail = input_tail(value, w-5)
        pos = self.put(y+1, x+2, tail, end=x+w-2, selected=focus)
        if focus and w >= 5:
            self.cursor = y+1, pos

    def proxy_field(self, y, title, focus):
        self.box(y, 2, 3, self.content_width-4, title, focus, True)
        if focus:
            self.put(y+1, 3, " " * (self.content_width-6), selected=True)
        end = self.content_width-4
        try:
            proxy = panel.system_proxy_status()
        except (OSError, RuntimeError):
            self.put(y+1, 4, "读取失败", "red", BOLD, end, selected=focus)
            return
        enabled = proxy["enabled"]
        user = "root" if proxy["root"] else proxy["home"]
        x = self.put(y+1, 4, " 开 " if enabled else " 关 ",
                     "green" if enabled else "dim", BOLD | REV if enabled else REV, end, selected=focus)
        x = self.put(y+1, x, f" · {proxy['port'] or panel.MIXED_PORT} · ", end=end, selected=focus)
        x = self.put(y+1, x, " t " if enabled else " Enter ", "cyan", BOLD | REV, end, selected=focus)
        x = self.put(y+1, x, " 打开代理终端" if enabled else " 开启后新标签页自动走代理", end=end, selected=focus)
        self.put(y+1, x, f" · {user}", "dim", end=end, selected=focus)

    def header(self, mode):
        s = self.status
        x = self.put(0, 0, " MIHOMO ", "cyan", BOLD)
        state, color = ("运行中", "green") if s["running"] else ("未运行", "red")
        if s.get("abnormal"):
            state = "异常：端口未监听"
        x = self.put(0, x, f" {state} ", color, BOLD | REV)
        if s["running"] or s.get("abnormal"):
            kind = {"tun": "TUN", "normal": "普通"}.get(s["mode"], "未知模式")
            badge = {"normal": "normal_badge", "tun": "tun_badge"}.get(s["mode"], "yellow")
            if s.get("owner") in ("root", "0"):
                badge = "tun_badge"
            x = self.put(0, x+1, f" {kind}（{s.get('owner') or '未知'}） ", badge, BOLD if badge != "yellow" else BOLD | REV)
        if self.w >= 68:
            for label, value in (("模式", mode), ("PID", s.get("pid") or "—"),
                                 ("端口", s.get("port", panel.MIXED_PORT))):
                x = self.put(0, x+2, label+" ", "dim")
                x = self.put(0, x, str(value), attr=BOLD)
        if self.start == 3 and self.tab == "状态" and self.h >= 20 and self.w >= 60:
            x = 1
            for label, key in (("内核", "core_installed"), ("配置", "config_exists"),
                               ("订阅", "subscription_saved"), ("GeoIP", "geoip_ready"),
                               ("GeoSite", "geosite_ready")):
                ready = s.get(key)
                x = self.put(1, x, ("✓ " if ready else "○ ") + label + "    ",
                             "green" if ready else "dim")
        elif self.start == 3:
            x = self.put(1, 1, "策略组 ", "dim")
            x = self.put(1, x, self.group or "—", end=self.w//2)
            self.put(1, x, "  →  " + (self.active.get("now") or "—"), "green", BOLD)
        gap = 2
        available = self.w-1 - sum(map(cells, TABS)) - gap*(len(TABS)-1)
        pad = " " * max(0, min(2, available//(2*len(TABS))))
        x = 1
        for tab in TABS:
            active = tab == self.tab
            x = self.put(self.start-1, x, pad + tab + pad,
                         "cyan" if active else "normal", BOLD | REV if active else BOLD) + gap

    @property
    def content_width(self):
        return min(self.w-1, MAX_CONTENT_WIDTH)

    @property
    def frame_height(self):
        return self.h - self.start - 2

    def dashboard(self, mode):
        s = self.status
        port = s.get("port", panel.MIXED_PORT)
        node = self.active.get("now") or "—"
        try:
            enabled = panel.system_proxy_status()["enabled"]
            switch, color = ("● 开", "green") if enabled else ("○ 关", "dim")
        except (OSError, RuntimeError):
            switch, color = "未知", "yellow"
        y, w = self.start, self.content_width
        roomy = self.h >= 20 and w >= 59
        title = "内核操作" if roomy else f"{mode}  代理 {port}  控制 {panel.CONTROLLER_PORT}"
        self.box(y, 0, self.frame_height, w, title, True)
        y += 1
        if roomy:
            w -= 2
            col = (w+1)//3
            cards = (
                ("内核运行", ("异常" if s.get("abnormal") else
                          "● 运行中" if s["running"] else "○ 未运行"),
                 "green" if s["running"] else "yellow", f"PID  {s.get('pid') or '—'}"),
                ("运行模式", mode, "cyan", f"策略组  {self.group or '—'}"),
                ("系统代理", switch, color, "设置页切换"),
            )
            for i, (title, value, tone, detail) in enumerate(cards):
                x = 1+i*col
                width = col-1 if i < 2 else w+1-x
                self.box(y, x, 4, width, title, True)
                self.put(y+1, x+3, value, tone, BOLD)
                self.put(y+2, x+3, detail, "dim", end=x+width-1)
            y += 4
            self.box(y, 1, 3, w, "本地端口  /  当前节点", True)
            x = self.put(y+1, 3, f"代理 {port}   控制 {panel.CONTROLLER_PORT}   │   ")
            self.put(y+1, x, node, "green", BOLD, w-2)
            y += 3
            w += 2
        else:
            self.put(self.h-2, 1, "系统代理 " + switch, color, BOLD)
            self.put(self.h-2, 16, "节点 " + node)
        descriptions = ("使用本地 HTTP / SOCKS 端口", "通过虚拟网卡接管流量",
                        "重新加载配置并启动", "结束当前内核进程",
                        "← →  切换规则、全局或直连", "← → 切组，Enter 选节点", "删除配置、订阅、缓存和日志")
        for i, label in enumerate(ACTIONS):
            row = y+i-self.top
            if not y <= row < self.h-3:
                continue
            selected = i == self.index
            if selected:
                self.put(row, 1, " "*(w-2), selected=True)
            self.put(row, 2, "▶" if selected else "○", "cyan", BOLD, selected=selected)
            if label == "运行模式":
                label += f" ‹ {mode} ›"
            divider = 26
            if label == "策略组":
                divider = min(44, w-27) if w >= 56 else w-1
                label += f" ‹ {clip(self.group or '—', divider-17)} ›"
            self.put(row, 5, label, end=divider, selected=selected)
            desc = descriptions[i] if w >= 56 else ("本地端口", "虚拟网卡", "重载配置",
                                                     "结束进程", "← → 切换", "", "需确认")[i]
            self.put(row, divider, "│ " + desc, "normal" if selected else "dim",
                     end=w-1, selected=selected)

    def reload_subscriptions(self):
        try:
            state = panel.load_subscriptions()
            self.subscriptions = state["subscriptions"]
            self.active_id = state["active_id"]
            self.status["subscription_saved"] = bool(self.subscriptions)
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.notify(f"读取订阅失败：{error}")

    def subscription_form(self):
        w = self.content_width
        n = len(self.subscriptions)
        available = self.frame_height - 2
        self.box(self.start, 0, self.frame_height, w, f"订阅管理 · {n} 条", True)
        y = self.start + 1
        if available < 3 or w < 12:
            self.put(y, 1, "请放大窗口", "dim", end=w-1)
            return
        # 小窗口优先展示当前卡片或正在编辑的输入框。
        fields = [0, 1] if available >= (10 if n else 6) else []
        if not fields and self.index >= n:
            fields = [self.index-n]
        budget = available - 3 * len(fields)
        if n and budget >= 3:
            selected = min(self.index, n-1)
            start = max(0, selected - max(0, budget//4 - 1))
            for i in range(start, n):
                item = self.subscriptions[i]
                focus = self.index == i
                active = item["id"] == self.active_id
                traffic = item.get("traffic")
                show_bar = bool(traffic) and budget >= 4
                # 为选中项及之前的每张卡片预留一行链接和可选流量条。
                reserved = max(0, selected-i) * 4
                limit = max(1, budget - 2 - int(show_bar) - reserved)
                links = wrap_cells(item["url"] or "未设置链接 · 按 u 编辑", w-9)[:limit]
                height = 2 + len(links) + int(show_bar)
                mark = "● 激活中 " if active else ""
                domain = panel.subscription_domain(item["url"]) if item["url"] else item["name"]
                label = item["name"] + (" · " + domain if domain != item["name"] else "")
                if item.get("source") == "local":
                    mark += "本地 "
                title = f"{mark}{i+1}/{n}  {relative_time(item.get('updated'))}  {label}"
                self.box(y, 2, height, w-4, title, color="green" if active else "cyan" if focus else "dim")
                if focus:
                    self.put(y+1, 1, "▶", "cyan", selected=True)
                for j, line in enumerate(links):
                    self.put(y+1+j, 4, line, end=w-4, selected=focus)
                if show_bar:
                    self.put(y+height-2, 4, traffic_line(traffic), "green" if active else "cyan", end=w-4)
                y += height
                budget -= height
                if budget < 3:
                    break
        for i in fields:
            focus = self.index == n+i
            if focus:
                self.put(y+1, 1, "▶", "cyan", BOLD, selected=True)
            label = ("[a] 添加订阅 · Enter 设置名称", "[l] 本地文件路径 · Enter 导入")[i]
            self.field(y, 2, w-4, label, self.fields[i], focus)
            y += 3
        if y < self.h-3:
            self.put(y, 3, "本地卡片按 u 编辑链接 · 首次导入后需手动重启运行中的内核", "dim", end=w-1)

    def form(self):
        if self.tab == "订阅":
            return self.subscription_form()
        fields = self.ports
        overrides = "、".join(name for name in panel.PORT_ENV if name in os.environ)
        title = "环境变量覆盖：" + overrides if overrides else "端口设置"
        note = ("保存后需去掉对应环境变量并重新启动才生效" if overrides
                else "端口范围 1–65535，保存后自动重启运行中的内核")
        available = self.frame_height - 2
        if available < 3 or self.w < 11:
            if self.start < self.h-2:
                self.put(self.start, 0, "请放大窗口", "dim")
            return
        w = self.content_width
        compact = available < 3 * len(self.items())
        self.box(self.start, 0, self.frame_height, w, title, True)
        y = self.start+1
        for i, label in enumerate(self.items()):
            focus = i == self.index
            if compact and not focus:
                continue
            if focus:
                self.put(y+1, 1, "▶", "cyan", BOLD, selected=True)
            if i == len(PORTS):
                self.proxy_field(y, label, focus)
            else:
                self.field(y, 2, w-4, label, fields[i], focus)
            y += 3
        if y < self.h-3:
            if self.w < 52 and not overrides:
                note = "端口 1–65535 · 保存后重启内核"
            self.put(y, 3, note, "dim", end=w-1)

    def listing(self, items):
        n = len(items)
        compact = self.w < 68
        if self.tab == "节点":
            width = max(4, (self.content_width-22)//3)
            info = (f"组 {clip(self.group, width) or '—'}  地区 {clip(self.region, width)}"
                    f"  搜索 {self.query or '—'}")
        elif self.tab == "测试":
            info = (f"本机代理 127.0.0.1:{panel.MIXED_PORT}" if self.status.get("running")
                    else "内核未运行，请先在状态页启动内核")
        elif self.tab == "日志":
            self.scroll_log(0)
            info = f"日志 横滚 {self.log_offset}  r 刷新至末尾"
        title = f"{self.index+bool(n)}/{n}  {info}"
        w = self.content_width
        lines = []
        if not n:
            msg = "暂无日志" if self.tab == "日志" else "暂无节点，请检查内核、订阅或筛选条件"
            if self.tab == "节点" and self.active and not self.active["nodes"]:
                msg = "本组无直属节点，请用 [ ] 切换到其他策略组"
            lines = wrap_cells(msg, w-4)[:self.height]
        rows = min(self.height, n or len(lines))
        self.box(self.start, 0, self.frame_height, w, title, True)
        if not n:
            for j, part in enumerate(lines):
                self.put(self.start+1+j, 2, part, "dim", end=w-2)
            return
        offset, size = scrollbar(self.top, n, self.height)
        for line in range(rows):
            y = self.start+1+line
            thumb = offset <= line < offset+size
            if n > self.height:
                self.put(y, w-2, "█" if thumb else "░", "cyan" if thumb else "dim")
            i = self.top+line
            row = items[i]
            selected = i == self.index
            def write(x, text, color="normal", attr=0):
                return self.put(y, x, text, color, attr, w-2, selected)

            if selected:
                write(1, " " * max(0, w-3))
                write(1, "▶", "cyan", BOLD)
            if self.tab == "节点":
                name = row["name"]
                delay_key = (self.group, name)
                ms = self.delays.get(delay_key, row["delay"])
                level = delay_level(ms, delay_key in self.delays)
                delay = "—" if level == "dim" else ("超时" if not ms or ms < 0 else f"{ms} ms")
                current = name == self.active.get("now")
                if current:
                    write(3, "●", "green", BOLD)
                write(5, clip(row["country"], 6 if compact else 8))
                write(12 if compact else 15, clip(delay, 9), level, BOLD)
                if not compact:
                    bars = {"green": "━━━", "yellow": "━━·", "red": "━··", "dim": "···"}
                    write(25, bars[level] if ms and ms > 0 else "···", level)
                write(22 if compact else 31, name, "green" if current else "normal",
                      BOLD if current else 0)
            elif self.tab == "测试":
                name, url = row
                result, color = site_display(*self.results.get(name, ("未测", "dim")), compact)
                write(3, name, attr=BOLD)
                if not compact:
                    write(19, urlsplit(url).netloc, "dim")
                write(17 if compact else 40, result, color, BOLD)
            else:
                write(3, log_tail(row, self.log_offset), log_level(row), BOLD if selected else 0)

    def centered(self, w, h):
        return (self.content_width-w)//2, self.start + (self.frame_height-h)//2

    def help_panel(self):
        w, h = min(60, self.content_width), min(len(HELP)+2, self.frame_height)
        x, y = self.centered(w, h)
        self.box(y, x, h, w, "快捷键  /  ? 关闭", True, True)
        for i, (key, desc) in enumerate(HELP[:max(0, h-2)]):
            self.put(y+1+i, x+2, key, "cyan", BOLD, x+w-1)
            self.put(y+1+i, x+18, "│", "dim", end=x+w-1)
            self.put(y+1+i, x+20, desc, end=x+w-1)

    def popup(self):
        if self.failure:
            title, color = "操作失败", "red"
            body, hint = self.failure, "按任意键关闭"
        elif self.dialog == "删除订阅":
            title, color = "确认删除订阅", "yellow"
            body = f"删除「{self.subscriptions[self.index]['name']}」？"
            hint = "y 确认删除 / 其他键取消"
        elif self.pending_switch:
            mode, _, owner, *target = self.pending_switch
            title, color = "确认切换内核模式", "cyan"
            if mode == "tun":
                body = f"将停止 {owner} 的普通代理，并以 root 启动 TUN。"
            elif target:
                body = f"将停止 root 的 TUN，并以项目目录主人 {target[0].pw_name} 启动普通代理。"
            else:
                body = "将通过 sudo 停止 root 的 TUN，并以当前用户启动普通代理。"
            hint = "y 确认切换 / 其他键取消"
        else:
            title, color = "确认清理", "cyan"
            body = "将停止内核并删除配置、订阅、缓存和日志，保留内核与 Geo 数据。"
            hint = "y 确认清理 / 其他键取消"
        w = min(68, self.content_width)
        width = max(2, w-4)
        lines = wrap_cells(body, width)
        if cells(hint) > width:
            hint = "任意键关闭" if self.failure else "y确认 其余取消"
        h = min(self.frame_height, len(lines)+5)
        x, y = self.centered(w, h)
        capacity = max(1, h-4)
        pages = (len(lines)+capacity-1)//capacity
        page = int((time.monotonic()-self.popup_start)//5) % pages
        if pages > 1:
            title += f" {page+1}/{pages}"
        self.box(y, x, h, w, title, clear=True, color=color)
        for i, line in enumerate(lines[page*capacity:(page+1)*capacity]):
            self.put(y+1+i, x+2, line, end=x+w-1)
        if h >= 4:
            self.put(y+h-2, x+max(2, (w-cells(hint))//2), hint, color, BOLD, x+w-1)

    def toast(self, message):
        w = min(self.content_width, 68, max(24, cells(message)+6))
        lines = wrap_cells(message, w-4)[:max(0, self.frame_height-2)]
        h = len(lines)+2
        x, y = self.centered(w, h)
        self.cursor = None
        self.box(y, x, h, w, "提示", clear=True, color=message_level(message))
        for i, line in enumerate(lines):
            self.put(y+1+i, x+2, line, attr=BOLD)

    def draw(self):
        self.h, self.w = self.screen.getmaxyx()
        self.start = 3 if self.h >= 14 else 2
        self.height = max(1, self.frame_height - 2)
        if self.tab == "状态" and self.h >= 20 and self.w >= 60:
            self.height -= 7  # 状态卡片和端口框
        self.screen.erase()
        self.cursor = None
        mode = MODES.get(self.status.get("run_mode"), "—")
        self.header(mode)
        items = self.items()
        self.index, self.top = viewport(self.index, self.top, len(items), self.height)
        if self.tab in ("订阅", "设置"):
            self.form()
        elif self.tab == "状态":
            self.dashboard(mode)
        else:
            self.listing(items)
        if self.tab != "状态" or self.h >= 20 and self.w >= 60:
            self.put(self.h-2, 1, "─" * max(0, self.content_width-2), "dim")
        if self.tab == "节点" and self.measure_status:
            self.put(self.h-2, 1, self.measure_status + " ", "cyan", end=self.content_width-1)
        hint = "Tab/Shift-Tab 切页 ↑↓/jk 移动 Enter 确认 r 刷新 ? 帮助 q 退出"
        if self.dialog == "搜索" or self.tab == "订阅":
            hint = "Enter 提交 Esc 取消 Backspace 删除"
            if self.tab == "订阅":
                if not self.dialog:
                    hint = "↑↓ 选择 Enter 切换 r 刷新 a 添加 e 改名 d 删除 l 本地 Tab 切页 ? 帮助"
                else:
                    if self.dialog == "编辑":
                        hint += " ↑↓ 换框"
        elif self.tab == "设置":
            hint = ("Enter/←→ 切换系统代理  t 打开代理终端  ↑↓ 选择  Tab 切页"
                    if self.index == len(PORTS) else "↑↓ 选择 Enter 保存端口 Esc 恢复端口 Tab 切页")
        elif self.tab == "节点":
            hint = "/ 搜索 [] 切组 ←→ 地区 t 测速 f 最快 g/G 首尾 Tab 切页 ? 帮助 q 退出"
        elif self.tab == "测试":
            hint = "↑↓ 选择 Enter 测单站 t/r 测全部 Tab 切页 ? 帮助 q 退出"
        elif self.tab == "日志":
            hint = "←→/hl 横滚 ↑↓ 浏览 PgUp/PgDn 翻页 g/G 首尾 r 刷新 Tab 切页 ? 帮助 q 退出"
        if self.w < 68 and not self.dialog:
            action = {"节点": "/ 搜索 t 测速", "测试": "t 全测",
                      "订阅": "Enter 切换 a 添加", "设置": "Enter 确认"}.get(self.tab, "Enter 执行")
            hint = f"Tab 切页 {action} ? 帮助 q 退出"
            if self.tab == "日志":
                hint = "←→/hl 横滚 r 刷新 Tab 切页 q 退出"
            elif self.tab == "订阅":
                hint = "↑↓选 Enter切换 a加 r刷 e改 d删 l本地 ?帮助"
        if self.tab == "状态" and self.index == ACTIONS.index("策略组") and self.w < 57:
            hint = "← → 切组，Enter 选节点"
        x = 1
        for i, token in enumerate(hint.split()):
            x = self.put(self.h-1, x, token+" ", "dim" if i%2 else "cyan", 0 if i%2 else BOLD)
        if self.frame_height < 3 or self.content_width < 5:
            self.cursor = None
        elif self.failure or self.dialog in ("确认", "删除订阅"):
            self.cursor = None
            self.popup()
        elif self.dialog == "帮助":
            self.cursor = None
            self.help_panel()
        elif self.dialog in ("搜索", "添加订阅", "修改名称", "本地订阅名称", "本地订阅链接"):
            w = min(64, self.content_width)
            x, y = self.centered(w, 3)
            title = {"搜索": "搜索节点 · 留空清除", "本地订阅名称": "本地订阅名称 · 留空保留原名",
                     "本地订阅链接": "本地订阅链接 · 留空清除"}.get(self.dialog, self.dialog + " · 名称留空使用域名")
            self.field(y, x, w, title, self.value, True)
        elif not self.dialog:
            if time.monotonic() < self.notice_until:
                self.toast(self.notice_text)
            elif self.job and self.job is not self.fastest_job and not self.measurement:
                self.toast(self.message if message_level(self.message) == "cyan" else "处理中…")
        try:
            if self.cursor:
                self.screen.move(*self.cursor)
            curses.curs_set(int(bool(self.cursor)))
        except curses.error:
            pass
        self.screen.refresh()

    def edit(self, raw, key):
        dialog = self.dialog
        if dialog == "删除订阅":
            if raw == "y":
                self.submit(panel.manage_subscription, "delete", self.subscriptions[self.index]["id"])
        elif dialog == "确认":
            switch, self.pending_switch = self.pending_switch, None
            if raw == "y":
                if switch:
                    if switch[0] == "tun" and not self.status.get("is_root"):
                        self.submit(panel.sudo_tun, *switch[1:])
                    else:
                        self.submit(panel.switch_core, *switch)
                else:
                    self.submit(panel.clean_runtime)
        elif key == "enter":
            value = self.value.strip()
            if dialog == "添加订阅":
                self.submit(panel.manage_subscription, "add", None, value, self.fields[0].strip())
                self.submitted_field = (0, self.fields[0])
            elif dialog == "本地订阅链接":
                self.submit(panel.manage_subscription, "link", self.subscriptions[self.index]["id"], "", value)
            elif dialog in ("修改名称", "本地订阅名称"):
                self.submit(panel.manage_subscription, "rename", self.subscriptions[self.index]["id"], value)
            elif dialog == "搜索":
                self.query = value
                self.index = self.top = 0
                self.refilter()
        elif key != "esc":
            self.value = edit_text(self.value, raw)
            return
        self.dialog = self.value = ""

    def action(self, key):
        i = self.index
        if self.tab == "状态":
            if ACTIONS[i] == "策略组":
                if key in ("left", "right"):
                    self.cycle_group(1 if key == "right" else -1)
                elif key == "enter":
                    self.tab, self.query, self.region = "节点", "", "全部"
                    self.refilter()
                    self.top = 0
                    self.index = next((i for i, node in enumerate(self.rows)
                                       if node["name"] == self.active.get("now")), 0)
            elif ACTIONS[i] == "运行模式":
                mode = cycle(tuple(MODES), self.status.get("run_mode"), -1 if key == "left" else 1)
                self.submit(panel.set_mode, mode)
            elif key == "enter":
                if ACTIONS[i] == "清理运行文件":
                    self.dialog = "确认"
                    self.popup_start = time.monotonic()
                elif i < 2:
                    mode = ("normal", "tun")[i]
                    status = self.status
                    owner = status.get("owner")
                    root = status.get("is_root")
                    current = status.get("mode")
                    if (status.get("running") or status.get("abnormal")) and (
                        (mode == "tun" and current == "normal" and owner)
                        or (mode == "normal" and current == "tun" and owner == "root")
                    ):
                        switch = (mode, status["pid"], owner)
                        if mode == "normal" and root:
                            try:
                                switch += (panel.project_owner(),)
                            except (KeyError, OSError) as error:
                                self.notify(f"读取项目目录主人失败，旧内核尚未停止：{error}")
                                return
                        self.pending_switch = switch
                        self.dialog = "确认"
                        self.popup_start = time.monotonic()
                    elif mode == "tun" and not root and not status.get("pid"):
                        self.submit(panel.sudo_tun)
                    else:
                        self.submit(panel.start_core, mode)
                else:
                    self.submit((panel.restart_core, panel.stop_core)[i - 2])
        elif self.tab == "节点" and self.rows:
            if key == "enter":
                args = self.group, self.rows[i]["name"]
                if self.measurement:
                    self.selection = args
                    self.job = self.pool.submit(panel.select_node, *args)
                else:
                    self.submit(panel.select_node, *args)
            elif key in ("t", "f"):
                self.measure_group = self.group
                self.auto_select = key == "f"
                self.measurement = self.measure_pool.submit(
                    measure, [n["name"] for n in self.rows], self.events, self.cancel)
                self.measure_status = f"测速中 0/{len(self.rows)}"

    def form_key(self, raw, key):
        n = len(self.subscriptions)
        if self.job and self.subscription_job:
            self.busy()
            return
        editing = self.dialog == "编辑"
        if not editing:
            if key in ("up", "down", "next", "prev"):
                step = 1 if key in ("down", "next") else -1
                self.index = min(n+1, max(0, self.index+step))
                return
            if key in ("a", "l"):
                self.index = n + int(key == "l")
                self.dialog = "编辑"
                return
            if self.index < n:
                item = self.subscriptions[self.index]
                if self.busy():
                    return
                if key in ("enter", "r"):
                    self.submit(panel.manage_subscription, "refresh" if key == "r" else "switch", item["id"])
                elif key == "d":
                    if item["id"] == self.active_id:
                        self.notify("删除失败：请先切换到其他订阅")
                    else:
                        self.dialog = "删除订阅"
                        self.popup_start = time.monotonic()
                elif key == "e":
                    self.dialog = "本地订阅名称" if item.get("source") == "local" else "修改名称"
                    self.value = item["name"]
                elif key == "u" and item.get("source") == "local":
                    self.dialog, self.value = "本地订阅链接", item["url"]
                elif raw in ("h", "H"):  # 直接粘贴 HTTP(S) 地址
                    self.index, self.dialog = n, "编辑"
                    self.fields[0] = raw
                return
        i = self.index-n
        if key in ("up", "down", "next", "prev") and isinstance(raw, int):
            self.dialog = ""
            self.form_key(raw, key)
        elif key == "esc":
            self.fields[i] = self.dialog = ""
        elif key == "enter" and (editing or self.fields[i]):
            if self.busy():
                return
            value = self.fields[i].strip()
            if i == 0 and value:
                try:
                    self.value = panel.subscription_domain(value)
                except ValueError as error:
                    self.notify(f"添加失败：{error}")
                    return
                self.dialog = "添加订阅"
            else:
                self.submit(import_file if i else panel.update_subscription, value)
                self.submitted_field = (i, self.fields[i])
                self.dialog = ""
        elif key in ("enter", "erase") or isinstance(raw, str) and raw.isprintable():
            self.dialog = "编辑"
            self.fields[i] = edit_text(self.fields[i], raw)

    def port_key(self, raw, key):
        i = self.index
        if key == "esc":
            self.reset_ports()
        elif key in ("up", "down", "next", "prev"):
            self.index = max(0, min(len(PORTS), i + (1 if key in ("down", "next") else -1)))
        elif self.busy(allow_measurement=i == len(PORTS)):
            return
        elif i == len(PORTS):
            if key in ("enter", "left", "right", "t"):
                try:
                    if key == "t":
                        self.proxy_terminal()
                    else:
                        self.submit(panel.set_system_proxy, not panel.system_proxy_status()["enabled"])
                except (OSError, RuntimeError, curses.error) as error:
                    self.notify(f"失败：{error}")
        elif key == "enter":
            self.submit(panel.set_ports, *self.ports)
        elif key == "erase" or isinstance(raw, str) and raw.isprintable():
            if key != "erase" and i not in self.edited_ports:
                self.ports[i] = ""
            self.edited_ports.add(i)
            self.ports[i] = edit_text(self.ports[i], raw)

    def handle(self, raw):
        key = KEYS.get(raw, raw)
        if raw == curses.KEY_RESIZE:
            return
        if self.failure:
            self.failure = ""
            return
        if self.dialog == "帮助":
            self.dialog = ""
            return key == "q"
        if self.tab == "设置" and key not in ("tab", "backtab", "q", "?", "r"):
            self.port_key(raw, key)
            return
        if self.tab == "订阅" and self.dialog in ("", "编辑") and key not in ("tab", "backtab"):
            # 编辑期间，字母快捷键也是链接或路径的一部分。
            if self.dialog or raw not in ("q", "?"):
                self.form_key(raw, key)
                return
        if self.dialog == "编辑":
            self.dialog = ""
        if self.dialog:
            self.edit(raw, key)
            return
        if key == "q":
            return True
        if key == "?":
            self.dialog = "帮助"
        elif key in ("tab", "backtab"):
            self.tab = cycle(TABS, self.tab, 1 if key == "tab" else -1)
            self.index = self.top = 0
            if self.tab == "日志":
                self.read_log()
        elif self.tab == "测试" and key in ("enter", "t", "r"):
            self.test_sites([SITES[self.index]] if key == "enter" else SITES)
        elif key == "r":
            self.refresh_error = ""
            self.due = 0
            self.delays.clear()
            if self.tab == "日志":
                self.read_log()
        elif self.tab == "日志" and key in ("left", "right", "h", "l"):
            self.scroll_log(8 if key in ("right", "l") else -8)
        elif key in ("up", "down", "next", "prev"):
            self.index += {"up": -1, "down": 1, "next": self.height, "prev": -self.height}[key]
        elif key in ("g", "G") and self.tab != "订阅":
            self.index = 0 if key == "g" else len(self.items()) - 1
        elif self.tab == "节点" and key == "/":
            self.dialog, self.value = "搜索", self.query
        elif self.tab == "节点" and key in ("[", "]", "left", "right"):
            if key in ("left", "right"):
                self.region = cycle(self.regions, self.region, 1 if key == "right" else -1)
                self.refilter()
            else:
                self.cycle_group(1 if key == "]" else -1)
            self.index = self.top = 0
        elif self.tab == "状态" and self.index == ACTIONS.index("策略组"):
            self.action(key)
        elif self.tab == "节点" and key == "enter" and not self.job:
            self.action(key)
        elif (key == "enter" or self.tab == "节点" and key in ("t", "f")
              or self.tab == "状态" and self.index == ACTIONS.index("运行模式") and key in ("left", "right")):
            if not self.busy():
                self.action(key)

    @property
    def logs(self):
        return self._logs

    @logs.setter
    def logs(self, lines):
        self._logs = lines
        self.log_width = max(map(cells, lines), default=0)
        self.scroll_log(0)

    def scroll_log(self, delta):
        # Text starts at x=3 and ends before the scrollbar at w-2.
        available = max(0, self.content_width - 5)
        self.log_offset = max(0, min(self.log_offset + delta, self.log_width - available))

    def read_log(self):
        self.log_offset = 0
        self.logs = panel.tail_log().splitlines()
        self.index = len(self.logs) - 1

    def run(self):
        self.refilter()
        self.screen.timeout(120)
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(40)
        try:
            while True:
                self.poll()
                self.draw()
                try:
                    raw = self.screen.get_wch()
                except curses.error:
                    continue
                if self.handle(raw):
                    break
        finally:
            self.cancel.set()
            self.measure_pool.shutdown()


def main(screen):
    with ThreadPoolExecutor(max_workers=1) as pool, ThreadPoolExecutor(max_workers=len(SITES)) as probes:
        App(screen, pool, probes).run()


if __name__ == "__main__":
    curses.wrapper(main)
