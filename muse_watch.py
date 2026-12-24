# -*- coding: utf-8 -*-
"""
muse_watch.py —— Muse 状态采集器（只观察，不接触对方任何进程/网络/文件）

原理：用 Win32 的窗口枚举读取公开可见信息：
  · 目标进程有没有在跑
  · 它的顶层窗口有几个（多出来一个小的，通常是审批/确认弹窗）
  · 它是不是当前前台窗口
  · 主窗口标题有没有在变（粗略反映"正在干活"）

这些都是任何截图工具、任务管理器都能看到的信息，不涉及注入、不做身份伪造。

输出四个状态：
  offline   没在跑
  awaiting  有弹窗（大概率在等你点确认）
  thinking  它在前台，正在被用
  idle      在后台待着

独立调试：python muse_watch.py
"""
import sys
import time

IS_WIN = sys.platform == "win32"

if IS_WIN:
    import ctypes
    from ctypes import wintypes as w

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WNDENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    # 进程名里出现这些，就认为是我们关心的 Muse
    TARGET_HINTS = ("muse", "hatch")

    def _proc_name(pid):
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = w.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value.rsplit("\\", 1)[-1].lower()
            return ""
        finally:
            kernel32.CloseHandle(h)

    def _text(hwnd):
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value

    def _class(hwnd):
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def _rect(hwnd):
        r = w.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        return (r.right - r.left), (r.bottom - r.top)

    def _scan():
        """返回 [(hwnd, pid, title, cls, w, h)]，只要可见的顶层窗口。"""
        out = []

        def cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                pid = w.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                ww, hh = _rect(hwnd)
                if ww > 0 and hh > 0:
                    out.append((hwnd, pid.value, _text(hwnd), _class(hwnd), ww, hh))
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        return out


def find_muse_windows():
    """返回 [(hwnd, title, cls, w, h)]，属于 Muse 的可见顶层窗口。"""
    if not IS_WIN:
        return []
    out = []
    for hwnd, pid, title, cls, ww, hh in _scan():
        if any(h in _proc_name(pid) for h in TARGET_HINTS):
            out.append((hwnd, title, cls, ww, hh))
    return out


class MuseWatcher:
    """主线程按需 poll()，内部自己控频，不需要额外线程。"""

    def __init__(self, interval=1.0):
        self.interval = interval
        self._last = 0.0
        self._state = "offline" if IS_WIN else "unsupported"
        self._detail = {}
        self._last_title = ""
        self._title_moves = 0
        self._last_seen = 0.0

    # ---------- 对外 ----------
    def poll(self, now=None):
        """返回当前状态字符串；按 interval 限频，调用可以很频繁。"""
        now = now or time.time()
        if not IS_WIN:
            return self._state
        if now - self._last < self.interval:
            return self._state
        self._last = now
        try:
            self._update(now)
        except Exception as e:                      # 采集失败不能把桌宠带崩
            self._detail["错误"] = repr(e)
        return self._state

    @property
    def state(self):
        return self._state

    @property
    def detail(self):
        return dict(self._detail)

    def summary(self):
        d = self._detail
        if self._state == "offline":
            return "Muse 未运行"
        if self._state == "unsupported":
            return "当前系统不支持窗口采集"
        return "窗口 %s 个 / 前台 %s" % (d.get("窗口数", 0), "是" if d.get("前台") else "否")

    # ---------- 内部 ----------
    def _update(self, now):
        wins = _scan()
        mine, fg = [], user32.GetForegroundWindow()

        for item in wins:
            hwnd, pid, title, cls, ww, hh = item
            pname = _proc_name(pid)
            if any(h in pname for h in TARGET_HINTS):
                mine.append((hwnd, title, cls, ww, hh))

        self._detail["窗口数"] = len(mine)
        if not mine:
            self._state = "offline"
            self._detail["前台"] = False
            self._last_title = ""
            return

        self._last_seen = now

        # 面积最大的那个当主窗口，其余的当弹窗
        main_idx = max(range(len(mine)), key=lambda i: mine[i][3] * mine[i][4])
        main = mine[main_idx]
        popups = [m for i, m in enumerate(mine) if i != main_idx]

        # 弹窗判定：对话框类，或者明显比主窗口小的独立窗口
        real_popups = [
            p for p in popups
            if p[2] == "#32770"
            or (p[3] * p[4]) < 0.55 * (main[3] * main[4])
        ]

        self._detail["前台"] = any(hwnd == fg for hwnd, *_ in mine)
        self._detail["主窗口标题"] = main[1]
        self._detail["弹窗数"] = len(real_popups)

        if real_popups:
            self._state = "awaiting"
            return

        if self._detail["前台"]:
            self._state = "thinking"
            return

        self._state = "idle"


if __name__ == "__main__":
    w = MuseWatcher(interval=0.5)
    print("观察中，Ctrl+C 退出。需要 Muse 正在运行。\n")
    try:
        while True:
            s = w.poll()
            print("\r状态: %-11s %-40s" % (s, w.summary()), end="", flush=True)
            time.sleep(0.3)
    except KeyboardInterrupt:
        print("\n退出。")
