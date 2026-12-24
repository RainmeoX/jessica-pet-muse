# -*- coding: utf-8 -*-
"""
muse_gateway_ctl.py —— 桌宠这边的「网关管家」

干三件事：
  status  看看网关活着没、连着 muse.ai 没
  start   没活着就拉起来，等它就绪
  stop    按 pid 文件关掉

桌宠主程序启动时会自动调一次 ensure_started()，所以平时你不用管。
也可以单独跑：python muse_gateway_ctl.py status
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 18081
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def gateway_dir():
    """网关本体在哪：包内 gateway/ 或 muse-gateway/ 都认。"""
    for name in ("gateway", "muse-gateway"):
        p = os.path.join(HERE, name)
        if os.path.isfile(os.path.join(p, "server.py")):
            return p
    return ""


def key_path():
    d = gateway_dir()
    return os.path.join(d, "gateway-api-key.txt") if d else ""


def read_key():
    try:
        with open(key_path(), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def base_url(port=DEFAULT_PORT):
    return "http://127.0.0.1:%d" % int(port)


def probe(port=DEFAULT_PORT, timeout=3.0):
    """
    返回 (活着?, info)
      info['ok'] True   → 网关后端已连上 muse.ai，可以说话
      info['ok'] False  → 网关活着但后端没连上（多半是 Cookie 没有/过期）
    HTTP 401 也算活着：服务在跑，只是 key 对不上。
    """
    req = urllib.request.Request(
        base_url(port) + "/healthz",
        headers={"Authorization": "Bearer " + read_key()},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return (e.code == 401), {"http": e.code}
    except Exception as e:
        return False, {"error": repr(e)}


def _pid_file():
    d = gateway_dir()
    return os.path.join(d, "gateway-run.pid") if d else ""


def _write_pid(pid):
    try:
        with open(_pid_file(), "w", encoding="utf-8") as f:
            f.write(str(pid))
    except Exception:
        pass


def _read_pid():
    try:
        with open(_pid_file(), "r", encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except Exception:
        return 0


def _log_tail(n=12):
    d = gateway_dir()
    try:
        with open(os.path.join(d, "gateway-run.log"), "rb") as f:
            data = f.read()[-4000:].decode("utf-8", "replace")
        return "\n".join(data.splitlines()[-n:])
    except Exception:
        return ""


def _python_exe():
    """桌宠跑在 pythonw 下，但网关用 python.exe 更稳（有 stderr，日志完整）。"""
    exe = sys.executable
    if os.name == "nt" and exe.lower().endswith("pythonw.exe"):
        cand = exe[:-len("pythonw.exe")] + "python.exe"
        if os.path.isfile(cand):
            return cand
    return exe


def spawn(port=DEFAULT_PORT):
    d = gateway_dir()
    if not d:
        return False, "包里找不到 gateway/server.py"
    log = open(os.path.join(d, "gateway-run.log"), "ab")
    try:
        p = subprocess.Popen(
            [_python_exe(), "server.py", "--port", str(port)],
            cwd=d, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        _write_pid(p.pid)
        return True, ""
    except Exception as e:
        return False, repr(e)
    finally:
        try:
            log.close()
        except Exception:
            pass


def ensure_started(port=DEFAULT_PORT, wait=45.0, auto_start=True):
    """
    返回 (可用?, 说明)
    可用 指的是「服务在跑」，不代表后端已连上 muse.ai —— 那要看 info['ok']。
    """
    alive, info = probe(port)
    if alive:
        return True, "网关已在运行"
    if not auto_start:
        return False, "网关没在运行"
    ok, err = spawn(port)
    if not ok:
        return False, "启动失败：" + err
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(1.2)
        alive, info = probe(port)
        if alive:
            return True, "网关已启动"
    tail = _log_tail()
    return False, "网关启动超时。日志尾巴：\n" + (tail or "（没有日志）")


def stop(port=DEFAULT_PORT):
    pid = _read_pid()
    if pid:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                               capture_output=True, creationflags=CREATE_NO_WINDOW)
            else:
                os.kill(pid, 15)
            time.sleep(1.0)
        except Exception:
            pass
    alive, _ = probe(port, timeout=1.5)
    return not alive


def status_text(port=DEFAULT_PORT):
    alive, info = probe(port)
    if not alive:
        return "网关：没在运行"
    if info.get("http") == 401:
        return "网关：在运行，但 key 对不上（重启一次让它重写 key）"
    if info.get("ok"):
        return "网关：在运行，已连上 muse.ai（可以说话了）"
    err = info.get("error", "")
    if "cookies-muse.txt" in str(err):
        return "网关：在运行，但缺 cookies-muse.txt —— 先跑一次「登录抓 Cookie」"
    return "网关：在运行，后端未就绪 %s" % (str(err)[:120] if err else "")


if __name__ == "__main__":
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    if cmd == "start":
        ok, msg = ensure_started()
        print(msg)
        print(status_text())
    elif cmd == "stop":
        print("已停止" if stop() else "停不掉，可能已经没在跑")
    else:
        print(status_text())
        alive, info = probe()
        if alive:
            print("明细：", json.dumps(info, ensure_ascii=False)[:400])
