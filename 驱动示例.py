# -*- coding: utf-8 -*-
"""
驱动示例.py —— 任何程序都能这样遥控杰西卡，不用改她一行代码。

先让角色跑起来，再运行这个文件。
"""
import json
import urllib.request

BASE = "http://127.0.0.1:8765"


def post(path, payload):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.loads(r.read())


def status():
    with urllib.request.urlopen(BASE + "/status", timeout=3) as r:
        return json.loads(r.read())


class Jessica:
    """给别的程序用的最小客户端。"""

    @staticmethod
    def say(text, ms=4000):
        return post("/say", {"text": text, "ms": ms})

    @staticmethod
    def anim(name, ms=4000):
        return post("/anim", {"name": name, "ms": ms})

    @staticmethod
    def state(name, text=None):
        payload = {"state": name}
        if text:
            payload["text"] = text
        return post("/state", payload)

    @staticmethod
    def ask(text):
        """把一句话直接送进 Muse（会切换前台窗口，注意别在你打字时调）。"""
        return post("/ask", {"text": text})


if __name__ == "__main__":
    j = Jessica()

    print("现在状态：", status())

    j.say("主人，接口通了")
    j.anim("special")

    # 场景：外部程序干完一件事，让她报一声
    j.state("thinking", "我在等你那边的活")
    j.state("done", "搞定啦，来看一眼")

    # 场景：QQ / 邮件 / 下载完成，随便什么都能推
    j.state("awaiting", "有消息等你回")

    print("最后状态：", status())
