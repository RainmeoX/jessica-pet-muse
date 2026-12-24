# -*- coding: utf-8 -*-
"""
muse_model.py —— 桌宠的脑子

两种喂法，都在这里：
1) muse-gateway（默认，推荐）：你自己本机跑的网关，把你浏览器里已登录的
   muse.ai 会话转成 OpenAI 兼容接口。不花钱、不用买 API。
   基址 http://127.0.0.1:18081/v1，模型名 muse，key 自动读 gateway-api-key.txt
2) 各种在线/本地模型：meta / doubao / deepseek / siliconflow / ollama

key 只存在你本地，不进代码、不进日志。
"""
import json
import os
import urllib.error
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))

# 常见入口预设：改配置里「模型.预设」就能一键切换，其余字段留空即可
PRESETS = {
    "muse-gateway": {
        "base_url": "http://127.0.0.1:18081/v1",
        "模型": "muse",
        "key环境变量": "MUSE_GATEWAY_API_KEY",
        "key文件": "gateway/gateway-api-key.txt",
        "推理强度": "auto",
        "超时秒": 180,
        "说明": "你本机的 muse-gateway，用自己账号的会话，免费。先启动网关",
    },
    "meta": {
        "base_url": "https://api.meta.ai/v1",
        "模型": "muse-wonder-1.0",
        "key环境变量": "MODEL_API_KEY",
        "说明": "Meta 官方 Model API，按量付费，无免费额度",
    },
    "doubao": {
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "模型": "doubao-seed-1-6-250615",
        "key环境变量": "ARK_API_KEY",
        "说明": "火山方舟，有免费赠送额度",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "模型": "deepseek-chat",
        "key环境变量": "DEEPSEEK_API_KEY",
        "说明": "便宜，中文好",
    },
    "siliconflow": {
        "base_url": "https://api.siliconflow.cn/v1",
        "模型": "Qwen/Qwen2.5-7B-Instruct",
        "key环境变量": "SILICONFLOW_API_KEY",
        "说明": "有免费小模型额度",
    },
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "模型": "qwen2.5:7b",
        "key环境变量": "",
        "key默认": "ollama",
        "说明": "本地跑，完全免费，要装 Ollama 并 pull 一个模型",
    },
    "自定义": {},
}


class MuseModel:
    def __init__(self, cfg):
        c = cfg.get("模型", {})
        self.enabled = bool(c.get("开启", False))

        preset_name = str(c.get("预设", "自定义"))
        preset = PRESETS.get(preset_name, {})
        self.preset_name = preset_name
        self.preset_hint = preset.get("说明", "")

        self.base = str(c.get("base_url") or preset.get("base_url", "")).rstrip("/")
        self.model = str(c.get("模型") or preset.get("模型", ""))

        key_env = str(c.get("key环境变量") or preset.get("key环境变量", ""))
        self.key_env = key_env
        self.key = (os.environ.get(key_env, "") if key_env else "").strip()
        if not self.key:
            self.key = str(c.get("key", "")).strip()
        if not self.key:
            self.key = str(preset.get("key默认", "")).strip()

        # key 文件（网关启动后才会生成，所以不在这里硬读，见 _ensure_key）
        self.key_file = str(c.get("key文件") or preset.get("key文件", "")).strip()
        self._key_tried = False

        self.effort = str(c.get("推理强度") or preset.get("推理强度", "low"))
        self.max_tokens = int(c.get("最大输出token", 400))
        self.persona = str(c.get("人设", "")).strip()
        self.max_turns = int(c.get("历史轮数", 8))
        self.timeout = int(c.get("超时秒") or preset.get("超时秒", 60))
        self.history = []
        self.last_error = ""

    # ---------------- key
    def _ensure_key(self):
        """懒加载：网关首次启动才写 key，所以每次用之前再看一眼文件。"""
        if self.key or not self.key_file or self._key_tried:
            return
        self._key_tried = True
        p = self.key_file if os.path.isabs(self.key_file) else os.path.join(_HERE, self.key_file)
        try:
            with open(p, "r", encoding="utf-8") as f:
                self.key = f.read().strip()
        except Exception:
            pass

    def reload_key(self):
        """网关重启后 key 可能变，强制重读一次。"""
        self.key = ""
        self._key_tried = False
        self._ensure_key()

    # ---------------- 状态
    def available(self):
        self._ensure_key()
        return bool(self.enabled and self.key)

    def why_not(self):
        self._ensure_key()
        if not self.enabled:
            return "模型没开。配置里把「模型.开启」改成 true 就能用"
        if not self.base:
            return "没填 base_url。把「模型.预设」选一个：muse-gateway / meta / doubao / deepseek / siliconflow / ollama"
        if not self.model:
            return "没填模型名"
        if not self.key:
            if self.preset_name == "muse-gateway":
                return ("网关还没跑起来或没生成 key。先双击「1_启动网关.bat」，"
                        "或用菜单里的「连上 Muse 网关」")
            if self.preset_name == "ollama":
                return "连不上本地 Ollama。先装好并启动 ollama serve，再 ollama pull qwen2.5:7b"
            tip = ("，比如 " + self.key_env) if self.key_env else ""
            return "没有 key，去对应的控制台建一个%s，或直接写进配置「模型.key」" % tip
        return ""

    def reset(self):
        self.history = []

    # ---------------- 说话
    def chat(self, text, timeout=None):
        """
        返回 (成功, 回复或错误说明, usage 字典)
        """
        if not self.available():
            return False, self.why_not(), {}

        text = (text or "").strip()
        if not text:
            return False, "内容是空的", {}

        msgs = []
        if self.persona:
            msgs.append({"role": "system", "content": self.persona})
        msgs.extend(self.history)
        msgs.append({"role": "user", "content": text})

        body = {
            "model": self.model,
            "messages": msgs,
            "max_tokens": self.max_tokens,
        }
        # Chat Completions 的推理强度是顶层字段；auto 就不传，让模型自己选
        if self.effort and self.effort != "auto":
            body["reasoning_effort"] = self.effort

        req = urllib.request.Request(
            self.base + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + self.key,
                "Content-Type": "application/json",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8")[:300]
            except Exception:
                pass
            self.last_error = "HTTP %s %s" % (e.code, detail)
            if self.preset_name == "muse-gateway" and e.code in (401, 403):
                # 网关重启会换 key，重读一次再给出判断
                self.reload_key()
                hint = "网关换了 key 或 Cookie 过期（重新抓一次 Cookie）"
            else:
                hint = {
                    401: "key 不对或过期了",
                    403: "这个 key 没权限用这个模型",
                    404: "网关地址不对，检查 base_url 和端口",
                    429: "被限流了（每模型每分钟 3000 次 / 400 万 token）",
                    502: "网关连不上 muse.ai，看网关窗口的报错",
                    503: "网关后端还没就绪，等几秒再试",
                }.get(e.code, "")
            return False, (hint + " " + self.last_error).strip(), {}
        except Exception as e:
            self.last_error = repr(e)
            if self.preset_name == "muse-gateway":
                return False, "网关没在跑？先启动它。%r" % (e,), {}
            return False, "请求失败：" + repr(e), {}

        try:
            reply = data["choices"][0]["message"]["content"]
        except Exception:
            self.last_error = "返回结构看不懂"
            return False, "返回结构看不懂：%s" % str(data)[:200], {}

        usage = data.get("usage", {}) or {}
        self.history.append({"role": "user", "content": text})
        self.history.append({"role": "assistant", "content": reply})
        if len(self.history) > self.max_turns * 2:
            self.history = self.history[-self.max_turns * 2:]

        return True, reply, usage


if __name__ == "__main__":
    # 单独测试：python muse_model.py "你叫什么"
    import sys

    with open(os.path.join(_HERE, "pet_config.json"), "r", encoding="utf-8") as f:
        cfg = json.load(f)
    m = MuseModel(cfg)
    print("预设：", m.preset_name, "| 可用：", m.available(), m.why_not())
    print("地址：", m.base, "| 模型：", m.model)
    if m.available():
        ok, out, usage = m.chat(" ".join(sys.argv[1:]) or "你好，用一句话介绍你自己")
        print("成功" if ok else "失败", out)
        print("用量", usage)
