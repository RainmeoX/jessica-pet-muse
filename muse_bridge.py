# -*- coding: utf-8 -*-
"""
muse_bridge.py —— 从桌宠这一侧把话送进 Muse

做的事：找到它的窗口 → 切到前台 → 写入剪贴板 → 模拟 Ctrl+V → 回车。
和你手动切过去粘一下再敲回车完全等价：
  · 不注入它的进程
  · 不碰它的网络请求
  · 不伪造任何身份
唯一用到的是 Windows 公开的窗口和输入 API。

重点安全设计：粘贴前会再确认一次前台窗口确实属于 Muse 进程，
不是就中止，防止文字被粘到别的窗口里。
"""
import sys
import time
import ctypes
from ctypes import wintypes as w

IS_WIN = sys.platform == "win32"

if IS_WIN:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    SW_RESTORE = 9
    VK_CONTROL = 0x11
    VK_V = 0x56
    VK_RETURN = 0x0D
    KEYEVENTF_KEYUP = 0x0002
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    kernel32.GlobalAlloc.restype = w.HGLOBAL
    kernel32.GlobalAlloc.argtypes = [w.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = w.LPVOID
    kernel32.GlobalLock.argtypes = [w.HGLOBAL]
    kernel32.GlobalUnlock.argtypes = [w.HGLOBAL]
    user32.SetClipboardData.restype = w.HANDLE
    user32.SetClipboardData.argtypes = [w.UINT, w.HANDLE]


# ---------------------------------------------------------------- 内部工具
def _proc_of(hwnd):
    from muse_watch import _proc_name
    pid = w.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return _proc_name(pid.value)


def _is_muse(proc_name):
    from muse_watch import TARGET_HINTS
    return any(h in proc_name for h in TARGET_HINTS)


def _set_clipboard(text):
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        data = text.encode("utf-16-le") + b"\x00\x00"
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            return False
        p = kernel32.GlobalLock(h)
        if not p:
            return False
        ctypes.memmove(p, data, len(data))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            return False
        return True
    finally:
        user32.CloseClipboard()


def _tap(vk, ctrl=False):
    if ctrl:
        user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.02)
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    if ctrl:
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


# ---------------------------------------------------------------- 对外
def foreground_is_muse():
    """当前最前面那个窗口是不是 Muse 的。"""
    if not IS_WIN:
        return False
    fg = user32.GetForegroundWindow()
    return bool(fg) and _is_muse(_proc_of(fg))


def focus_muse():
    """把 Muse 主窗口切到前台并返回 hwnd；找不到返回 None。"""
    if not IS_WIN:
        return None
    from muse_watch import find_muse_windows

    wins = find_muse_windows()
    if not wins:
        return None
    hwnd = max(wins, key=lambda x: x[3] * x[4])[0]

    try:
        user32.ShowWindow(hwnd, SW_RESTORE)
        fg = user32.GetForegroundWindow()
        tid_fg = user32.GetWindowThreadProcessId(fg, None)
        tid_me = kernel32.GetCurrentThreadId()
        user32.AttachThreadInput(tid_me, tid_fg, True)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.AttachThreadInput(tid_me, tid_fg, False)
        time.sleep(0.25)
        return hwnd
    except Exception:
        return None


def send_text(text, submit=True, paste_delay=0.35):
    """
    把一句话送进 Muse。
    返回 (成功, 给人看的说明)。
    """
    if not IS_WIN:
        return False, "这个功能只在 Windows 上有效"
    text = (text or "").strip()
    if not text:
        return False, "内容是空的"

    if not focus_muse():
        return False, "没找到 Muse 窗口，先把它打开"

    # 关键一步：确认前台真的是它，否则宁可放弃也不乱粘
    if not foreground_is_muse():
        return False, "没能把 Muse 切到前台，已中止（防止粘到别的窗口）"

    if not _set_clipboard(text):
        return False, "写剪贴板失败，试试用调试启动看报错"

    time.sleep(0.12)
    _tap(VK_V, ctrl=True)
    time.sleep(paste_delay)
    if submit:
        _tap(VK_RETURN)
        time.sleep(0.08)
        _tap(VK_RETURN)
    return True, "已送过去"


def open_muse():
    """用它在系统里注册的 hatch:// 协议唤起。"""
    import os
    if not IS_WIN:
        return False
    try:
        os.startfile("hatch://")
        return True
    except Exception:
        return False


if __name__ == "__main__":
    import sys as _s

    msg = " ".join(_s.argv[1:]) or "你好，这是桌宠发来的测试"
    print("当前前台是 Muse 吗：", foreground_is_muse())
    ok, info = send_text(msg)
    print(("成功：" if ok else "失败：") + info)
