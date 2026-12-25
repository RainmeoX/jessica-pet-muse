# -*- coding: utf-8 -*-
"""
jessica_pet_v4.py —— 杰西卡桌宠 v4（接上 muse-gateway）

v4 在 v3 上加了什么：
  7. 接上本机 muse-gateway：她说的每句话都真的由 Muse 生成，不花钱
  8. 启动时自动把网关拉起来，不需要你先开窗口
  9. 菜单多了「连上 Muse 网关」，随时查状态、重连

相比 v2 改了什么：
  1. 透明区边缘硬化，去掉洋红紫边
  2. 动画按需加载 + LRU，内存从 ~240MB 降到 ~50MB
  3. 加了状态机：外部状态（Muse 在干嘛）驱动动画，交互可打断，播完自己回落
  4. 音画台词、考试表、动画映射全部外置到 pet_config.json
  5. 新增本地 HTTP 接口，任何脚本 / AI 都能让她说话、做动作、报状态
  6. 位置记忆、单实例、开考提醒

运行：python jessica_pet_v4.py
接口：http://127.0.0.1:8765/status
"""
import json
import os
import queue
import random
import subprocess
import sys
import threading
import time
import datetime
import traceback
import urllib.request
import urllib.parse
from collections import OrderedDict

import tkinter as tk
from tkinter import simpledialog, filedialog, messagebox
from PIL import Image, ImageOps, ImageTk

try:
    from muse_watch import MuseWatcher
except Exception:                                  # 采集器缺失也要能跑
    class MuseWatcher:
        def __init__(self, interval=1.0):
            self.state = "unsupported"
        def poll(self, now=None):
            return "unsupported"
        def summary(self):
            return "采集器未加载"

try:
    import muse_bridge                            # 把话送进 Muse 的那一层
except Exception:
    muse_bridge = None

try:
    from muse_model import MuseModel              # 模型层（默认走 muse-gateway）
except Exception:
    MuseModel = None

try:
    import muse_gateway_ctl                       # 网关管家：探测/拉起 muse-gateway
except Exception:
    muse_gateway_ctl = None

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "pet_config.json")
STATE = os.path.join(BASE, "pet_state.json")
_inst = os.environ.get("JESSICA_INSTANCE")         # 多只同屏时各用各的存档
if _inst:
    STATE = os.path.join(BASE, "pet_state_%s.json" % _inst)
KEY = "#ff00ff"                                    # 色键（洋红）
IS_WIN = sys.platform == "win32"


# ---------------------------------------------------------------- 配置
def load_config():
    with open(CONFIG, "r", encoding="utf-8") as f:
        return json.load(f)


def load_state():
    try:
        with open(STATE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(d):
    """合并写：只更新传进来的键，不清掉好感度、陪伴天数等其他字段。"""
    try:
        cur = load_state()
        cur.update(d)
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------- 动画面板
class AnimBank:
    """按需解码 + LRU。PhotoImage 必须在主线程创建，所以只允许主线程调用。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.size = int(cfg["窗口"]["缩放像素"])
        self.cache = OrderedDict()

    def get(self, name, transform="none"):
        spec = self.cfg["动画"].get(name)
        if not spec:
            spec = self.cfg["动画"]["idle"]
            name = "idle"

        key = (name, transform)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]

        frames = self._load(spec, transform)
        if not frames:                              # 解码失败就退回 idle
            if name != "idle":
                return self.get("idle", "none")
            return []
        self.cache[key] = frames
        while len(self.cache) > 5:                  # 多方向也缓存，够用且省内存
            self.cache.popitem(last=False)
        return frames

    def _load(self, spec, transform="none"):
        """两种素材都支持：目录里的 PNG 序列（带 alpha，推荐），或单个 GIF。"""
        out = []
        d = spec.get("目录")
        if d:
            folder = os.path.join(BASE, d)
            if not os.path.isdir(folder):
                return []
            for fn in sorted(os.listdir(folder)):
                if fn.lower().endswith((".png", ".webp")):
                    out.append(self._to_photo(Image.open(os.path.join(folder, fn)), transform))
            return out

        path = os.path.join(BASE, spec.get("文件", ""))
        if not os.path.exists(path):
            return []
        im = Image.open(path)
        try:
            while True:
                out.append(self._to_photo(im, transform))
                im.seek(im.tell() + 1)
        except EOFError:
            pass
        except Exception:
            traceback.print_exc()
        return out

    def _to_photo(self, im, transform="none"):
        f = im.convert("RGBA")
        if f.size != (self.size, self.size):
            f = f.resize((self.size, self.size), Image.LANCZOS)
        # alpha 硬化：半透明边缘切成全透/全不透，避免和色键混出色边
        a = f.split()[3].point(lambda v: 255 if v >= 110 else 0)
        f.putalpha(a)
        # 朝向变换：mirror 水平翻转，rot90 顺时针 90 度（爬墙），rot180 倒挂（天花板）
        if transform == "flip":
            f = ImageOps.mirror(f)
        elif transform == "rot90":
            f = f.rotate(-90, expand=False)
        elif transform == "rot180":
            f = f.rotate(180, expand=False)
        elif transform == "rot270":
            f = f.rotate(90, expand=False)
        bg = Image.new("RGBA", f.size, (255, 0, 255, 255))
        bg.alpha_composite(f)
        return ImageTk.PhotoImage(bg.convert("RGB"))


# ---------------------------------------------------------------- 本地接口
class IpcServer:
    """只绑 127.0.0.1，给本机脚本和 Agent 用。"""

    def __init__(self, port, sink, chat_fn=None):
        self.port = int(port)
        self.sink = sink                            # 往里塞命令的队列
        self.chat_fn = chat_fn                      # 同步调模型，返回 (ok, text)
        self.httpd = None

    def start(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        sink = self.sink
        chat_fn = self.chat_fn

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj, code=200):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/status"):
                    self._send({"ok": True, "status": sink.status})
                else:
                    self._send({
                        "ok": True,
                        "用法": {
                            "POST /say":   '{"text":"你好","ms":4000}',
                            "POST /anim":  '{"name":"special"}',
                            "POST /state": '{"state":"thinking"}  可选 offline/idle/thinking/acting/awaiting/done',
                            "POST /ask":   '{"text":"帮我查下明天天气"}  直接把这句话送进 Muse',
                            "POST /chat":  '{"text":"你今天想干嘛"}  她自己用 muse-wonder 想，返回回复',
                            "GET  /status": "当前状态",
                        },
                    })

            def do_POST(self):
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    data = json.loads(self.rfile.read(n) or b"{}")
                except Exception:
                    return self._send({"ok": False, "err": "bad json"}, 400)

                if self.path.startswith("/say"):
                    sink.put(("say", data))
                elif self.path.startswith("/anim"):
                    sink.put(("anim", data))
                elif self.path.startswith("/state"):
                    sink.put(("state", data))
                elif self.path.startswith("/ask"):
                    sink.put(("ask", data))
                elif self.path.startswith("/chat"):
                    if chat_fn is None:
                        return self._send({"ok": False, "err": "模型层没接上"}, 500)
                    ok, reply = chat_fn(str(data.get("text", "")))
                    word = reply if len(reply) <= 180 else reply[:178] + "…"
                    sink.put(("say", {"text": ("…" if ok else "出错了：") + word, "ms": 9000}))
                    if ok:
                        sink.put(("anim", {"name": "interact", "ms": 3000}))
                    return self._send({"ok": ok, "reply": reply})
                else:
                    return self._send({"ok": False, "err": "unknown path"}, 404)
                self._send({"ok": True})

        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
            return True
        except Exception as e:
            print("接口启动失败：", e)
            return False

    def stop(self):
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:
                pass


class CmdQueue(queue.Queue):
    """队列 + 顺带存一份最新状态，供 /status 读。"""

    def __init__(self):
        super().__init__()
        self.status = {"state": "idle", "anim": "idle"}


# ---------------------------------------------------------------- 主程序
class PetApp:
    def __init__(self):
        self.cfg = load_config()
        self.saved = load_state()
        self.bank = AnimBank(self.cfg)
        self.watcher = MuseWatcher()
        self.cmds = CmdQueue()
        self.model = MuseModel(self.cfg) if MuseModel else None
        self.pomodoro_end = 0.0
        self.clip_last = ""
        self.plugins = []
        self.lang = str(self.cfg.get("语言", "zh"))
        gw = self.cfg.get("网关", {}) or {}
        self.gateway_port = int(gw.get("端口", 18081))
        self.gateway_auto = bool(gw.get("自动启动", True))

        self.env_state = "idle"          # 采集来的环境状态
        self.prev_env = "idle"
        self.override = None             # 交互临时覆盖的动画名
        self.override_until = 0.0
        self.anim = "idle"
        self.frame_idx = 0
        self.next_frame_at = 0.0
        self.dragging = False
        self.drag_off = (0, 0)
        self.exam_alerted = set()
        self.force_state = None          # /state 强制状态

        self._build_window()
        self._init_engine()
        self._start_ipc()
        self._load_plugins()
        self.root.after(40, self._tick)
        self.root.after(100, self._drain)
        self.root.after(60_000, self._exam_check)
        self.root.after(60_000, self._health_check)
        if self.cfg.get("剪贴板翻译", {}).get("开启"):
            self.root.after(3000, self._clip_watch)
        if self.gateway_auto:
            self.root.after(900, self._ensure_gateway)

    # ---------------- 窗口
    def _build_window(self):
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)

        self.transparent_ok = True
        if IS_WIN:
            try:
                self.root.attributes("-transparentcolor", KEY)
            except Exception:
                self.transparent_ok = False
        else:
            self.transparent_ok = False

        self.root.configure(bg=KEY if self.transparent_ok else "black")

        self.label = tk.Label(self.root, bg=self.root["bg"], bd=0)
        self.label.pack()

        self.bubble = tk.Label(
            self.root, text="", bg="white", fg="#333",
            font=("Microsoft YaHei", 10),
            padx=8, pady=4,
            wraplength=int(self.cfg["气泡"]["最大宽度"]),
            justify="left",
        )

        self.label.bind("<Button-1>", self._on_press)
        self.label.bind("<B1-Motion>", self._on_drag)
        self.label.bind("<ButtonRelease-1>", self._on_release)
        self.label.bind("<Double-Button-1>", lambda e: self._play_override("special", 4000))
        self.label.bind("<Button-3>", self._menu)

        self._place_initial()

    def _place_initial(self):
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        size = self.bank.size
        if self.cfg["窗口"].get("记住位置") and self.saved.get("x") is not None:
            x, y = self.saved["x"], self.saved["y"]
            if not (-50 < x < sw - 50 and -50 < y < sh - 50):   # 换了显示器就自动纠正
                x, y = sw - size - 40, sh - size - 80
        else:
            x, y = sw - size - 40, sh - size - 80
        self.root.geometry("+%d+%d" % (x, y))

    # ---------------- 交互
    def _init_engine(self):
        """Shimeji 式行为引擎：让桌宠真的会走、会爬墙、会被抛出去。"""
        self.engine = None
        self.engine_allow_move = True
        self._last_engine_t = time.time()
        self._engine_transform = "none"
        self._last_geo = None
        spec = self.cfg.get("行为引擎", {}) or {}
        if not spec.get("开启", True):
            return
        try:
            from pet_engine import PetEngine
        except Exception:
            traceback.print_exc()
            return
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        bar = int(spec.get("任务栏高度", 48))
        eng = PetEngine((0, 0, sw, sh - bar), self.bank.size)
        try:                                   # 从上次的位置起步，别一启动就跳走
            x0, y0 = self.saved.get("x"), self.saved.get("y")
            if x0 is not None and y0 is not None:
                eng.x = min(max(float(x0), eng.left), eng.right)
                eng.y = min(max(float(y0), eng.top), eng.bottom)
        except Exception:
            pass
        self.engine = eng
        self.engine_allow_move = bool(spec.get("允许移动窗口", True))
        if spec.get("入场从天而降", True):        # Shimeji 的 summon：从屏幕顶上掉下来
            eng.state = "fall"
            eng.transform = "none"
            eng.y = eng.top
            eng.x = eng.rng.uniform(eng.left + 40, max(eng.left + 41, eng.right - 40))
            eng.vy = 260.0
            eng.timer = 999.0

    def _spawn_second(self):
        """再叫一只：独立进程 + 独立存档，两只不会抢同一个 pet_state.json。"""
        try:
            script = os.path.join(BASE, "jessica_pet_v7.py")
            env = dict(os.environ)
            env["JESSICA_INSTANCE"] = str(int(time.time()) % 100000)
            subprocess.Popen(
                [sys.executable, script], cwd=BASE, env=env,
                creationflags=(0x00000008 if IS_WIN else 0),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.say("又喊了一只来陪我")
        except Exception:
            traceback.print_exc()
            self.say("没喊动，第二只起不来")

    def _engine_step(self, now):
        dt = now - self._last_engine_t
        self._last_engine_t = now
        try:
            mouse = (self.root.winfo_pointerx(), self.root.winfo_pointery())
        except Exception:
            mouse = None
        self.engine.update(dt, mouse=mouse, allow_move=self.engine_allow_move)
        x, y = self.engine.bounds()
        if (x, y) != self._last_geo:
            self.root.geometry("+%d+%d" % (x, y))
            self._last_geo = (x, y)
        self._engine_transform = self.engine.transform

    def _on_press(self, e):
        self.drag_off = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())
        self.dragging = False
        if self.engine:
            self.engine.begin_drag()

    def _on_drag(self, e):
        self.dragging = True
        x = e.x_root - self.drag_off[0]
        y = e.y_root - self.drag_off[1]
        self.root.geometry("+%d+%d" % (x, y))
        self._last_geo = (x, y)
        if self.engine:
            self.engine.drag_to(x, y)

    def _on_release(self, e):
        if self.dragging:
            if self.engine:
                self.engine.end_drag()
            else:
                save_state({"x": self.root.winfo_x(), "y": self.root.winfo_y()})
            if random.random() < 0.3:
                self.say(random.choice(self.cfg["台词"]["拖拽完"]))
        else:
            if self.engine:
                self.engine.cancel_drag()
                self.engine.pause(3.5)
            self._play_override("interact", 3500)
            words = (self.cfg.get("多语言台词", {}) or {}).get(self.lang) or self.cfg["台词"]["点一下"]
            if words:
                self.say(random.choice(words))
            self._add_affection(1)

    # ---------------- 陪伴感：好感度 / 成就
    def _affection(self):
        try:
            return int(self.saved.get("好感度", 0))
        except Exception:
            return 0

    def _add_affection(self, n=1):
        s = load_state()
        try:
            s["好感度"] = int(s.get("好感度", 0)) + n
        except Exception:
            s["好感度"] = n
        if not s.get("首次启动"):
            s["首次启动"] = datetime.date.today().isoformat()
        save_state(s)
        self.saved = load_state()
        lv = s["好感度"]
        for th, line in (self.cfg.get("好感度", {}).get("解锁台词", {}) or {}).items():
            try:
                if int(th) == lv:
                    self.say(line, 7000)
            except Exception:
                pass

    def _achievements_text(self):
        first = self.saved.get("首次启动")
        if not first:
            first = datetime.date.today().isoformat()
            save_state({"首次启动": first})
        try:
            days = (datetime.date.today() - datetime.date.fromisoformat(first)).days + 1
        except Exception:
            days = 1
        return "陪伴第 %d 天，好感度 %d" % (days, self._affection())

    # ---------------- 天气
    def _weather(self):
        city = str((self.cfg.get("天气", {}) or {}).get("城市", "Zhuhai"))

        def work():
            try:
                url = "https://wttr.in/%s?format=%%l:+%%c+%%t+%%h" % urllib.parse.quote(city)
                req = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
                with urllib.request.urlopen(req, timeout=12) as r:
                    txt = r.read().decode("utf-8", "replace").strip()
                self.cmds.put(("say", {"text": txt[:120] or "天气没数据", "ms": 9000}))
            except Exception:
                self.cmds.put(("say", {"text": "天气查不到，网络不通呢", "ms": 6000}))

        threading.Thread(target=work, daemon=True).start()

    # ---------------- 番茄钟
    def _pomodoro_start(self):
        mins = int((self.cfg.get("番茄钟", {}) or {}).get("专注分钟", 25))
        self.pomodoro_end = time.time() + mins * 60
        self.say("专注 %d 分钟，我陪你" % mins, 6000)
        self._play_override("sit", 4000)
        self.root.after(mins * 60_000, self._pomodoro_done)

    def _pomodoro_done(self):
        rest = int((self.cfg.get("番茄钟", {}) or {}).get("休息分钟", 5))
        self.say("专注完成，休息 %d 分钟" % rest, 9000)
        self._play_override("special", 5000)
        self._add_affection(5)

    # ---------------- 猜拳
    def _rps(self):
        choice = simpledialog.askstring("猜拳", "出什么？石头 / 剪刀 / 布", parent=self.root)
        if not choice:
            return
        choice = choice.strip()
        mine = random.choice(["石头", "剪刀", "布"])
        beat = {"石头": "剪刀", "剪刀": "布", "布": "石头"}
        if choice == mine:
            res = "平局"
        elif beat.get(choice) == mine:
            res = "你赢啦"
        else:
            res = "我赢啦，嘿嘿"
        self.say("我出 %s，%s" % (mine, res), 7000)
        self._play_override("special", 4000)
        self._add_affection(3)

    # ---------------- 相册
    def _photo_memory(self):
        folder = os.path.join(BASE, (self.cfg.get("相册", {}) or {}).get("文件夹", "photos"))
        try:
            imgs = [f for f in os.listdir(folder)
                    if f.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))]
        except Exception:
            imgs = []
        if not imgs:
            self.say("把照片放进 photos 文件夹，我随机翻给你看", 7000)
            return
        path = os.path.join(folder, random.choice(imgs))
        try:
            im = Image.open(path)
            edge = int((self.cfg.get("相册", {}) or {}).get("最大边", 600))
            im.thumbnail((edge, edge))
            photo = ImageTk.PhotoImage(im)
            win = tk.Toplevel(self.root)
            win.title("回忆")
            win.attributes("-topmost", True)
            lbl = tk.Label(win, image=photo)
            lbl.image = photo
            lbl.pack()
            self.say("还记得这张吗", 5000)
        except Exception:
            self.say("这张图打不开呢", 4000)

    # ---------------- 音乐 / ASMR
    def _play_music(self):
        folder = os.path.join(BASE, (self.cfg.get("音乐", {}) or {}).get("文件夹", "music"))
        try:
            files = [f for f in os.listdir(folder)
                     if f.lower().endswith((".mp3", ".wav", ".flac", ".m4a", ".ogg"))]
        except Exception:
            files = []
        if not files:
            self.say("把音乐或 ASMR 放进 music 文件夹，我放给你听", 7000)
            return
        path = os.path.join(folder, random.choice(files))

        def work():
            try:
                import pygame
                pygame.mixer.init()
                pygame.mixer.music.load(path)
                pygame.mixer.music.play()
                self.cmds.put(("say", {"text": "播放 " + os.path.basename(path), "ms": 5000}))
                return
            except Exception:
                pass
            try:
                if IS_WIN:
                    os.startfile(path)
                else:
                    subprocess.Popen(["xdg-open", path])
                self.cmds.put(("say", {"text": "用系统播放器打开啦", "ms": 5000}))
            except Exception:
                self.cmds.put(("say", {"text": "打不开，装 pygame 我就能直接播", "ms": 6000}))

        threading.Thread(target=work, daemon=True).start()

    # ---------------- 换装
    def _switch_outfit(self, name):
        outfits = (self.cfg.get("换装", {}) or {}).get("服装", {}) or {}
        folder = outfits.get(name)
        if not folder:
            self.say("没有这套服装", 4000)
            return
        p = os.path.join(BASE, folder)
        if not os.path.isdir(p):
            self.say("目录 %s 不存在，把素材放进去再选" % folder, 7000)
            return
        for _, v in (self.cfg.get("动画", {}) or {}).items():
            if isinstance(v, dict) and "目录" in v:
                sub = os.path.basename(str(v["目录"]).rstrip("/"))
                v["目录"] = (folder + "/" + sub).replace("\\", "/")
        try:
            self.bank = AnimBank(self.cfg)
        except Exception:
            traceback.print_exc()
            return
        self.cfg.setdefault("换装", {})["当前"] = name
        self.say("换上 %s 啦" % name, 5000)
        self._play_override("special", 4000)

    # ---------------- 多语言
    def _set_lang(self, code):
        self.lang = code
        lines = (self.cfg.get("多语言台词", {}) or {}).get(code)
        if lines:
            self.say(random.choice(lines), 4000)

    # ---------------- 弹幕
    def _danmaku(self, text="主人加油！"):
        try:
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.attributes("-transparentcolor", KEY)
            except Exception:
                pass
            win.configure(bg=KEY)
            tk.Label(win, text=text, bg=KEY, fg="#ffffff",
                     font=("Microsoft YaHei", 16, "bold")).pack()
            sw = win.winfo_screenwidth()
            y = random.randint(60, 320)
            state = {"x": sw}

            def move():
                state["x"] -= 5
                win.geometry("+%d+%d" % (state["x"], y))
                if state["x"] > -400:
                    win.after(16, move)
                else:
                    win.destroy()

            move()
        except Exception:
            traceback.print_exc()

    # ---------------- 快捷指令
    def _launch(self, cmd):
        def work():
            try:
                subprocess.Popen(cmd, shell=True)
                self.cmds.put(("say", {"text": "打开啦", "ms": 3000}))
            except Exception:
                self.cmds.put(("say", {"text": "打不开呢", "ms": 3000}))

        threading.Thread(target=work, daemon=True).start()

    # ---------------- 插件
    def _load_plugins(self):
        c = self.cfg.get("插件", {}) or {}
        if not c.get("开启", True):
            return
        folder = os.path.join(BASE, c.get("文件夹", "plugins"))
        if not os.path.isdir(folder):
            return
        import importlib.util
        for fn in sorted(os.listdir(folder)):
            if not fn.endswith(".py") or fn.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(fn[:-3], os.path.join(folder, fn))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                self.plugins.append(mod)
            except Exception:
                traceback.print_exc()

    def _run_plugin(self, mod):
        try:
            r = mod.run(self)
            if r:
                self.say(str(r)[:200], 6000)
        except Exception:
            self.say("插件出错了", 4000)

    # ---------------- 健康提醒
    def _health_check(self):
        try:
            h = self.cfg.get("健康提醒", {}) or {}
            if h.get("开启") and datetime.datetime.now().minute == 0:
                self.say("起来活动一下，喝口水", 6000)
        except Exception:
            pass
        self.root.after(60_000, self._health_check)

    # ---------------- 剪贴板翻译（默认关）
    def _clip_watch(self):
        try:
            t = self.root.clipboard_get()
            if t and t != self.clip_last and len(t) < 500:
                self.clip_last = t
                has_en = any("a" <= ch.lower() <= "z" for ch in t)
                has_cn = any("\u4e00" <= ch <= "\u9fff" for ch in t)
                if has_en and not has_cn:
                    threading.Thread(target=self._translate_clip, args=(t,), daemon=True).start()
        except Exception:
            pass
        self.root.after(3000, self._clip_watch)

    def _translate_clip(self, text):
        if self.model is None or not self.model.available():
            return
        try:
            ok, reply, _ = self.model.chat("把这段英文翻译成中文，只给译文：" + text)
            if ok and reply:
                self.cmds.put(("say", {"text": reply[:200], "ms": 9000}))
        except Exception:
            pass

    # ---------------- 文件夹整理（会真动文件，必须二次确认）
    def _organize(self):
        folder = filedialog.askdirectory(title="选要整理的文件夹", parent=self.root)
        if not folder:
            return
        if not messagebox.askyesno("确认", "会按扩展名把文件移到「%s」子文件夹里，确定？"
                                   % (self.cfg.get("文件整理", {}) or {}).get("目标文件夹", "整理结果"),
                                   parent=self.root):
            return
        c = self.cfg.get("文件整理", {}) or {}
        target = c.get("目标文件夹", "整理结果")
        moved = 0
        try:
            for fn in os.listdir(folder):
                src = os.path.join(folder, fn)
                if not os.path.isfile(src):
                    continue
                ext = os.path.splitext(fn)[1].lower()
                for cat, exts in (c.get("分类", {}) or {}).items():
                    if ext in [str(e).lower() for e in exts]:
                        dest = os.path.join(folder, target, cat)
                        os.makedirs(dest, exist_ok=True)
                        dst = os.path.join(dest, fn)
                        if os.path.exists(dst):
                            continue
                        os.replace(src, dst)
                        moved += 1
                        break
        except Exception:
            traceback.print_exc()
        self.say("整理好 %d 个文件" % moved, 7000)
        self._play_override("special", 4000)

    def _toggle_engine(self):
        if not self.engine:
            self.say("活动引擎没启动，去看 pet_config.json 里 行为引擎.开启")
            return
        self.engine.enabled = not self.engine.enabled
        self.say("那我自己去转转" if self.engine.enabled else "好，我先待着不动")

    def _engine_do(self, what):
        eng = self.engine
        if not eng:
            self.say("活动引擎没启动，去看 pet_config.json 里 行为引擎.开启")
            return
        eng.enabled = True
        eng._pause_until = 0.0
        if what == "walk":
            eng.state = "walk"
            eng.vx = eng.rng.choice((-1, 1)) * 60.0
            eng.facing = 1 if eng.vx > 0 else -1
            eng.timer = 6.0
        elif what == "climb":
            eng.start_climb()
        elif what == "chase":
            eng.state = "chase"
            eng.timer = 6.0
        elif what == "drop":
            eng._drop()
        elif what == "ground":
            eng._to_ground()

    def _menu(self, e):
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="下一场考试/日程", command=lambda: self.say(self._next_exam_text(), 9000))
        m.add_command(label="天气", command=self._weather)
        m.add_separator()
        m.add_command(label="跟她聊天…",      command=self._chat_dialog)
        m.add_command(label="跟 Muse 说句话…", command=self._ask_dialog)
        m.add_command(label="连上 Muse 网关", command=self._gateway_click)
        m.add_separator()
        m.add_command(label="番茄钟开始", command=self._pomodoro_start)
        m.add_command(label="猜拳",       command=self._rps)
        m.add_command(label="相册回忆",   command=self._photo_memory)
        m.add_command(label="播放音乐/ASMR", command=self._play_music)
        m.add_separator()
        m.add_command(label="好感度/成就", command=lambda: self.say(self._achievements_text(), 7000))

        outfit_menu = tk.Menu(m, tearoff=0)
        for name in ((self.cfg.get("换装", {}) or {}).get("服装", {}) or {}):
            outfit_menu.add_command(label=name, command=lambda n=name: self._switch_outfit(n))
        m.add_cascade(label="换装", menu=outfit_menu)

        lang_menu = tk.Menu(m, tearoff=0)
        for code, label in [("zh", "中文"), ("en", "English"), ("ja", "日本語")]:
            lang_menu.add_command(label=label, command=lambda c=code: self._set_lang(c))
        m.add_cascade(label="语言", menu=lang_menu)

        sc = self.cfg.get("快捷指令", {}) or {}
        if sc:
            sc_menu = tk.Menu(m, tearoff=0)
            for name, cmd in sc.items():
                sc_menu.add_command(label=name, command=lambda c=cmd: self._launch(c))
            m.add_cascade(label="快捷指令", menu=sc_menu)

        if self.plugins:
            p_menu = tk.Menu(m, tearoff=0)
            for p in self.plugins:
                p_menu.add_command(label=getattr(p, "NAME", p.__name__),
                                   command=lambda mod=p: self._run_plugin(mod))
            m.add_cascade(label="插件", menu=p_menu)

        eng_menu = tk.Menu(m, tearoff=0)
        eng_menu.add_command(label="开启 / 暂停活动", command=self._toggle_engine)
        eng_menu.add_command(label="走两步", command=lambda: self._engine_do("walk"))
        eng_menu.add_command(label="去爬墙", command=lambda: self._engine_do("climb"))
        eng_menu.add_command(label="追鼠标", command=lambda: self._engine_do("chase"))
        eng_menu.add_command(label="扔一下", command=lambda: self._engine_do("drop"))
        eng_menu.add_command(label="回地面", command=lambda: self._engine_do("ground"))
        eng_menu.add_command(label="再叫一只来", command=self._spawn_second)
        m.add_cascade(label="活动", menu=eng_menu)

        m.add_command(label="弹幕测试", command=lambda: self._danmaku("主人加油！"))
        m.add_command(label="整理文件夹…", command=self._organize)
        m.add_separator()
        m.add_command(label="看动作",     command=lambda: self._play_override("special", 4000))
        m.add_command(label="让她睡觉",   command=lambda: self._sleep())
        m.add_command(label="醒来",       command=lambda: self._wake())
        m.add_separator()
        m.add_command(label="现在什么状态", command=lambda: self.say(self._status_text(), 6000))
        m.add_command(label="Muse 在干嘛",  command=lambda: self.say(self.watcher.summary(), 6000))
        m.add_command(label="打开 Muse",    command=self._open_muse)
        m.add_separator()
        m.add_command(label="退出",         command=self._quit)
        m.tk_popup(e.x_root, e.y_root)

    def _open_muse(self):
        try:
            if IS_WIN:
                os.startfile("hatch://")            # 它自己注册的协议，公开通道
            else:
                raise RuntimeError
        except Exception:
            import webbrowser
            webbrowser.open("https://muse.ai")

    # ---------------- 把话送进 Muse
    def _ask_dialog(self):
        """桌宠这一侧的小输入框，打完直接送进 Muse。"""
        self._input_dialog("跟 Muse 说句话", "打完按回车，直接送进 Muse（Esc 取消）",
                           self._send_to_muse)

    def _chat_dialog(self):
        """直接跟她自己聊，走 Meta 官方 Model API。"""
        if self.model is None:
            self.say("模型模块没加载", 6000)
            return
        if not self.model.available():
            self.say(self.model.why_not(), 9000)
            return
        self._input_dialog("跟杰西卡聊天", "打完按回车，她自己想（Esc 取消）",
                           self._chat_local)

    def _input_dialog(self, title, hint, callback):
        win = tk.Toplevel(self.root)
        win.title(title)
        win.attributes("-topmost", True)
        win.configure(bg="#1e1e22")
        win.resizable(False, False)
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        win.geometry("460x120+%d+%d" % (sw // 2 - 230, sh // 2 - 60))

        tk.Label(win, text=hint, bg="#1e1e22", fg="#bbbbbb",
                 font=("Microsoft YaHei", 9)).pack(pady=(12, 6))

        entry = tk.Entry(win, font=("Microsoft YaHei", 11),
                         bg="#111114", fg="#ffffff", insertbackground="#ffffff",
                         relief="flat")
        entry.pack(fill="x", padx=14, ipady=5)
        entry.focus_set()

        def submit(_=None):
            text = entry.get().strip()
            win.destroy()
            if text:
                callback(text)

        entry.bind("<Return>", submit)
        win.bind("<Escape>", lambda e: win.destroy())

    def _ensure_gateway(self):
        """启动时在后台把网关拉起来，不卡 UI。"""
        if muse_gateway_ctl is None:
            return

        def work():
            try:
                muse_gateway_ctl.ensure_started(self.gateway_port)
                alive, info = muse_gateway_ctl.probe(self.gateway_port)
                if alive and info.get("ok"):
                    self.cmds.put(("say", {"text": "连上 Muse 了，可以直接跟我说话", "ms": 5000}))
                elif alive:
                    self.cmds.put(("say", {"text": "网关起来了，但还没连上 Muse：要抓一次 Cookie 或重新登录", "ms": 8000}))
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _gateway_click(self):
        """菜单「连上 Muse 网关」：先报状态，再在后台补拉。"""
        if muse_gateway_ctl is None:
            self.say("网关管家没加载（缺 muse_gateway_ctl.py）", 6000)
            return
        self.say(muse_gateway_ctl.status_text(self.gateway_port), 8000)

        def work():
            try:
                muse_gateway_ctl.ensure_started(self.gateway_port)
                # 网关可能刚生成 key，让模型层重读一次
                if self.model is not None:
                    self.model.reload_key()
                self.cmds.put(("say", {"text": muse_gateway_ctl.status_text(self.gateway_port), "ms": 9000}))
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _chat_local(self, text):
        """UI 侧发起：先回一句占位，模型结果回来后再说。"""
        self._play_override("interact", 1500)
        self.say("让我想想…", 1500)

        def worker():
            ok, reply = self._chat_blocking(text)
            self.cmds.put(("say", {"text": ("…" if ok else "出错了：") + reply[:160], "ms": 9000}))
            if ok:
                self.cmds.put(("anim", {"name": "special", "ms": 3000}))

        threading.Thread(target=worker, daemon=True).start()


    def _send_to_muse(self, text):
        if muse_bridge is None:
            self.say("桥接模块没加载，看看目录里有没有 muse_bridge.py", 6000)
            return
        opt = self.cfg.get("Muse联动", {})
        ok, info = muse_bridge.send_text(text, submit=opt.get("发送后回车", True))
        if ok:
            self.say("送过去了：" + text[:24], 4000)
            self._play_override("interact", 2000)
            self.force_state = "thinking"
            self._apply_env("thinking", speak=False)
            hold = int(opt.get("发送后思考秒数", 6)) * 1000
            self.root.after(hold, self._release_force)
        else:
            self.say(info, 7000)

        # /ask 走接口来时，顺手把结果写回状态
        self.cmds.status["last_ask"] = {"text": text[:60], "ok": ok, "info": info}

    def _release_force(self):
        if self.force_state == "thinking":
            self.force_state = None

    def _sleep(self):
        self.force_state = "sleep"
        self._apply_env("sleep")

    def _wake(self):
        self.force_state = None
        self._apply_env("idle")

    def _quit(self):
        save_state({"x": self.root.winfo_x(), "y": self.root.winfo_y()})
        try:
            self.ipc.stop()
        except Exception:
            pass
        self.root.destroy()

    # ---------------- 说话
    def say(self, text, ms=None):
        if not text:
            return
        ms = ms or int(self.cfg["气泡"]["显示毫秒"])
        self.bubble.config(text=text)
        self.bubble.place(x=6, y=0)
        self.bubble.lift()
        self.root.after(ms, self._hide_bubble)

    def _hide_bubble(self):
        try:
            self.bubble.place_forget()
        except Exception:
            pass

    # ---------------- 状态机
    def _play_override(self, name, ms):
        self.override = name
        self.override_until = time.time() + ms / 1000.0
        self._set_anim(name, reset=True)

    def _apply_env(self, state, speak=True):
        self.env_state = state
        mapping = self.cfg["状态映射"].get(state, {})
        anim = mapping.get("动画", "idle")
        line = mapping.get("台词", "")
        self._set_anim(anim, reset=True)
        if line and speak:
            self.say(line)
        self.cmds.status["state"] = state

    def _set_anim(self, name, reset=False):
        if name != self.anim or reset:
            self.anim = name
            self.frame_idx = 0
            self.next_frame_at = 0.0
            self.cmds.status["anim"] = name

    def _anim_spec(self, name):
        return self.cfg["动画"].get(name, self.cfg["动画"]["idle"])

    # ---------------- 主循环
    def _tick(self):
        try:
            now = time.time()

            # 1) 交互覆盖到期就还回去
            if self.override and now >= self.override_until:
                self.override = None
                self._apply_env(self.force_state or self.env_state)

            # 2) 采集环境（采集器内部限频，这里可以频繁调）
            if not self.override and not self.force_state:
                st = self.watcher.poll(now)
                if st != self.env_state:
                    if self.env_state in ("thinking", "awaiting") and st == "idle":
                        self._play_override("special", 3000)      # 干完了，伸个懒腰
                        self.say(self.cfg["状态映射"].get("done", {}).get("台词", ""))
                    else:
                        self._apply_env(st)

            # 2.5) 行为引擎：会走、会爬墙、会被扔出去
            if self.engine and not self.override and not self.dragging:
                self._engine_step(now)

            # 3) 推进帧
            if now >= self.next_frame_at:
                if self.override:
                    aname, atf = self.override, "none"
                elif self.engine and self.env_state not in ("thinking", "awaiting", "error"):
                    aname, atf = self.engine.anim_hint, self.engine.transform
                else:
                    aname, atf = self.anim, "none"
                frames = self.bank.get(aname, atf)
                if frames:
                    self.label.config(image=frames[self.frame_idx % len(frames)])
                    spec = self._anim_spec(aname)
                    self.next_frame_at = now + spec.get("帧间隔毫秒", 80) / 1000.0
                    self.frame_idx += 1
                    if not spec.get("循环", True) and self.frame_idx >= len(frames):
                        # 一次性动画播完，回落到环境状态对应的动画
                        if self.override:
                            self.override = None
                        self._apply_env(self.force_state or self.env_state, speak=False)
        except Exception:
            traceback.print_exc()
        finally:
            self.root.after(40, self._tick)

    # ---------------- 命令队列
    def _drain(self):
        try:
            while True:
                kind, data = self.cmds.get_nowait()
                if kind == "say":
                    self.say(str(data.get("text", ""))[:200], data.get("ms"))
                elif kind == "anim":
                    self._play_override(str(data.get("name", "special")), int(data.get("ms", 4000)))
                elif kind == "state":
                    st = str(data.get("state", ""))
                    if st in self.cfg["状态映射"]:
                        self.force_state = None if st == "idle" else st
                        self._apply_env(st)
                        if data.get("text"):
                            self.say(data["text"])
                elif kind == "ask":
                    self._send_to_muse(str(data.get("text", ""))[:500])
        except queue.Empty:
            pass
        except Exception:
            traceback.print_exc()
        finally:
            self.root.after(100, self._drain)

    # ---------------- 考试
    def _next_exam(self):
        """考试和日程一起算，取时间最近的那条（不依赖配置里的书写顺序）。"""
        now = datetime.datetime.now()
        best = (None, None)
        for ex in list(self.cfg.get("考试", []) or []) + list(self.cfg.get("日程", []) or []):
            if not isinstance(ex, dict):
                continue
            raw = ex.get("时刻") or ex.get("时间")
            if not raw:
                continue
            try:
                dt = datetime.datetime.strptime(str(raw), "%Y-%m-%d %H:%M")
            except Exception:
                continue
            if dt <= now:
                continue
            if best[1] is None or dt < best[1]:
                best = (str(ex.get("名称", "安排")), dt)
        return best

    def _next_exam_text(self):
        name, dt = self._next_exam()
        if not name:
            return "主人，考试都考完啦"
        d = dt - datetime.datetime.now()
        return "下一场 %s，%s，还有 %d 天 %d 小时" % (
            name, dt.strftime("%m-%d %H:%M"), d.days, d.seconds // 3600)

    def _exam_check(self):
        try:
            name, dt = self._next_exam()
            if name:
                mins = (dt - datetime.datetime.now()).total_seconds() / 60
                key = name + dt.isoformat()
                if 0 < mins <= 60 and key not in self.exam_alerted:
                    self.exam_alerted.add(key)
                    self.say(self.cfg["台词"]["开考前一小时"].format(
                        名称=name, 时刻=dt.strftime("%H:%M"), 分钟=int(mins)))
                    self._play_override("special", 6000)
        except Exception:
            traceback.print_exc()
        finally:
            self.root.after(60_000, self._exam_check)

    def _status_text(self):
        return "环境 %s ｜ %s" % (self.env_state, self.watcher.summary())

    # ---------------- 接口
    def _start_ipc(self):
        opts = self.cfg.get("外部接口", {})
        self.ipc = IpcServer(opts.get("端口", 8765), self.cmds, chat_fn=self._chat_blocking)
        if opts.get("开启", True):
            self.ipc.start()

    def _chat_blocking(self, text):
        """给 /chat 用：在请求线程里同步等模型，返回 (成功, 文本)。"""
        if self.model is None:
            return False, "模型模块没加载（缺 muse_model.py）"
        if not self.model.available():
            return False, self.model.why_not()
        ok, reply, _ = self.model.chat(text)
        return ok, reply

    def run(self):
        self._apply_env("idle")
        self.root.mainloop()


def main():
    try:
        PetApp().run()
    except Exception:
        traceback.print_exc()
        input("按回车退出…")


if __name__ == "__main__":
    main()
