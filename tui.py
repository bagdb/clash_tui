"""Clash/Mihomo 全屏终端面板。只有主线程访问 curses。"""
import curses
import queue
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import panel

TABS = ("状态", "节点", "订阅", "日志")
MODES = {"rule": "规则", "global": "全局", "direct": "直连"}
ACTIONS = ("启动普通代理", "启动 TUN（需 root）", "重启", "停止", "运行模式", "清理运行文件")
SUBS = ("更新订阅链接（留空使用已保存链接）", "从本地文件导入（运行中需手动重启）")
HELP = (
    "Tab / Shift-Tab  切换页签     q 退出     ? 关闭帮助",
    "↑↓ 或 k/j 移动    PgUp/PgDn 翻页    Enter 确认    r 刷新",
    "状态  在运行模式上用 ← → 或 Enter 切换规则、全局、直连",
    "节点  [ ] 切换策略组    ← → 切换地区    / 搜索（留空清除）",
    "      t 测速筛选结果    f 测速并切换到最快节点",
    "订阅  输入链接或文件路径，退格删除，Enter 提交，Esc 取消",
    "日志  ↑↓ 滚动，r 重新读取并跳到末尾",
)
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


def filter_nodes(nodes, query="", region="全部"):
    query = query.casefold()
    return [n for n in nodes if (region == "全部" or n["country"] == region)
            and query in n["name"].casefold()]


def viewport(index, top, count, height):
    height = max(1, height)
    index = max(0, min(index, count - 1))
    top = max(0, min(top, index, count - height), index - height + 1)
    return index, top


def clip(line, width):
    out = []
    for char in line:
        if not char.isprintable():
            char = " "
        width -= 2 if unicodedata.east_asian_width(char) in "WF" else 1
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
    return panel.apply_subscription(Path(path).expanduser().read_text(encoding="utf-8-sig"))


def measure(group, names, fastest, events, cancel):
    best = None
    for start in range(0, len(names), 8):
        if cancel.is_set():
            return
        batch = panel.test_delays(names[start:start + 8])["results"]
        for row in batch:
            delay = row["delay"]
            if delay and delay > 0 and (best is None or delay < best["delay"]):
                best = row
        events.put((batch, f"测速 {start + len(batch)}/{len(names)}"))
    if not best:
        return {"message": "测速完成，无可用结果"}
    if fastest and not cancel.is_set():
        panel.select_node(group, best["name"])
    label = "已切换到最快节点" if fastest else "最快"
    return {"message": f"{label} {best['name']}  {best['delay']} ms"}


class App:
    def __init__(self, screen, pool):
        self.screen, self.pool = screen, pool
        self.tab = TABS[0]
        self.status = panel.core_status()
        self.groups = []
        self.group = self.query = self.message = ""
        self.region = "全部"
        self.rows, self.logs = [], []
        self.delays = {}
        self.index = self.top = 0
        self.dialog = self.value = ""
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.refresh = self.job = None
        self.due = 0
        self.accent = curses.A_BOLD
        if curses.has_colors() and curses.COLORS >= 8:
            try:
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_CYAN, -1)
                self.accent |= curses.color_pair(1)
            except curses.error:
                pass

    def refilter(self):
        self.active = next((g for g in self.groups if g["name"] == self.group), {})
        nodes = self.active.get("nodes", [])
        self.regions = ["全部"] + sorted({n["country"] for n in nodes})
        if self.region not in self.regions:
            self.region = "全部"
        self.rows = filter_nodes(nodes, self.query, self.region)

    def submit(self, func, *args):
        self.job = self.pool.submit(func, *args)
        self.message = "处理中…"

    def poll(self):
        if self.refresh and self.refresh.done():
            try:
                self.status, self.groups = self.refresh.result()
                if not any(g["name"] == self.group for g in self.groups):
                    first = next((g for g in self.groups if g["nodes"]), None)
                    self.group = (first or (self.groups or [{}])[0]).get("name", "")
                self.refilter()
            except Exception as error:
                self.message = str(error)
            self.refresh = None
            self.due = time.monotonic() + 5
        finished = self.job and self.job.done()
        while not self.events.empty():
            batch, self.message = self.events.get_nowait()
            self.delays.update((n["name"], n["delay"]) for n in batch)
        if finished:
            try:
                self.message = self.job.result()["message"]
            except Exception as error:
                self.message = f"失败：{error}"
            self.job = None
            self.due = 0
        if not self.job and not self.refresh and time.monotonic() >= self.due:
            self.refresh = self.pool.submit(snapshot)

    def put(self, y, line, attr=0):
        if 0 <= y < self.h:
            try:
                self.screen.addstr(y, 0, clip(line, self.w - 1), attr)
            except curses.error:
                pass

    def draw(self):
        self.h, self.w = self.screen.getmaxyx()
        self.height = max(1, self.h - 7)
        self.screen.erase()
        s = self.status
        mode = MODES.get(s.get("run_mode"), "—")
        state = {"normal": "普通", "tun": "TUN"}.get(s["mode"], "运行中") if s["running"] else "未运行"
        self.put(0, f" Mihomo  {state} / {mode}   PID {s['pid'] or '—'}   混合端口 {s.get('port', panel.MIXED_PORT)}", self.accent)
        self.put(1, f" 策略组 {self.group or '—'}  →  {self.active.get('now') or '—'}")
        self.put(2, "  ".join(f"[{t}]" if t == self.tab else f" {t} " for t in TABS), self.accent)
        items = {"状态": ACTIONS, "订阅": SUBS, "节点": self.rows, "日志": self.logs}[self.tab]
        self.index, self.top = viewport(self.index, self.top, len(items), self.height)
        info = {"状态": "Enter 执行    ← → 切换运行模式",
                "订阅": "已保存链接" if s["subscription_saved"] else "尚未保存链接",
                "节点": f"[ ] 组  ← → {self.region}  / {self.query or '搜索'}  t 测速  f 最快",
                "日志": "r 刷新至末尾"}[self.tab]
        self.put(3, f" {self.index + bool(items)}/{len(items)}  {info}")
        if not items:
            self.put(4, " 暂无日志" if self.tab == "日志" else " 暂无节点，请检查内核、订阅或筛选条件")
        for i in range(self.top, min(len(items), self.top + self.height)):
            row = items[i]
            if self.tab == "节点":
                ms = self.delays.get(row["name"], row["delay"])
                mark = "*" if row["name"] == self.active.get("now") else " "
                row = f"{mark} {row['country']}  {str(ms)+' ms' if ms else '—'}  {row['name']}"
            elif self.tab == "状态" and i == 4:
                row += "  ‹ " + mode + " ›"
            self.put(4 + i - self.top, " " + row, curses.A_REVERSE if i == self.index else 0)
        if self.dialog == "帮助":
            self.screen.erase()
            for y, line in enumerate(HELP):
                self.put(y, line)
        self.put(self.h - 2, self.message or s.get("error", ""), self.accent)
        hint = "Tab/Shift-Tab 切页  ↑↓ j/k 移动  Enter 确认  ? 帮助  q 退出"
        if self.dialog == "确认":
            hint = "停止内核并删除配置、订阅、缓存和日志？ y 确认，其他键取消"
        elif self.dialog and self.dialog != "帮助":
            value = "*" * len(self.value) if self.dialog == "链接" else self.value
            hint = self.dialog + " > " + value[-max(1, (self.w - 10)//2):] + "_"
        self.put(self.h - 1, hint, curses.A_REVERSE)
        self.screen.refresh()

    def edit(self, raw, key):
        dialog = self.dialog
        if dialog == "确认":
            if raw == "y":
                self.submit(panel.clean_runtime)
        elif key == "enter":
            value = self.value.strip()
            if dialog == "搜索":
                self.query = value
                self.index = self.top = 0
                self.refilter()
            elif dialog == "链接":
                self.submit(panel.update_subscription, value)
            else:
                self.submit(import_file, value)
        elif key != "esc":
            if key == "erase":
                self.value = self.value[:-1]
            elif isinstance(raw, str) and raw.isprintable():
                self.value += raw
            return
        self.dialog = self.value = ""

    def action(self, key):
        i = self.index
        if self.tab == "状态":
            if i == 4:
                mode = cycle(tuple(MODES), self.status.get("run_mode"), -1 if key == "left" else 1)
                self.submit(panel.set_mode, mode)
            elif key == "enter":
                if i == 5:
                    self.dialog = "确认"
                elif i < 2:
                    self.submit(panel.start_core, ("normal", "tun")[i])
                else:
                    self.submit((panel.restart_core, panel.stop_core)[i - 2])
        elif self.tab == "订阅" and key == "enter":
            self.dialog = ("链接", "路径")[i]
        elif self.tab == "节点" and self.rows:
            if key == "enter":
                self.submit(panel.select_node, self.group, self.rows[i]["name"])
            elif key in ("t", "f"):
                self.submit(measure, self.group, [n["name"] for n in self.rows],
                            key == "f", self.events, self.cancel)
                self.message = f"测速 0/{len(self.rows)}"

    def handle(self, raw):
        key = KEYS.get(raw, raw)
        if raw == curses.KEY_RESIZE:
            return
        if self.dialog == "帮助":
            self.dialog = ""
            return key == "q"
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
        elif key == "r":
            self.due = 0
            self.delays.clear()
            if self.tab == "日志":
                self.read_log()
        elif key in ("up", "down", "next", "prev"):
            self.index += {"up": -1, "down": 1, "next": self.height, "prev": -self.height}[key]
        elif self.tab == "节点" and key == "/":
            self.dialog, self.value = "搜索", self.query
        elif self.tab == "节点" and key in ("[", "]", "left", "right"):
            if key in ("left", "right"):
                self.region = cycle(self.regions, self.region, 1 if key == "right" else -1)
            elif self.groups:
                self.group = cycle([g["name"] for g in self.groups], self.group, 1 if key == "]" else -1)
                self.region = "全部"
            self.index = self.top = 0
            self.refilter()
        elif not self.job:
            self.action(key)

    def read_log(self):
        self.logs = panel.tail_log().splitlines()
        self.index = len(self.logs) - 1

    def run(self):
        self.refilter()
        self.screen.timeout(120)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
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


def main(screen):
    with ThreadPoolExecutor(max_workers=1) as pool:
        App(screen, pool).run()


if __name__ == "__main__":
    curses.wrapper(main)
