#!/usr/bin/env python3
"""自动登录 muse.ai 并抓取 Cookie，写入 cookies-muse.txt。

使用者只需要在弹出的浏览器窗口里登录一次自己的 Muse 账号，脚本会自动：
  1. 打开 https://muse.ai
  2. 等待登录完成（检测到 hatch_sess / hatch_vml 会话 cookie）
  3. 导出所有 muse.ai / meta.ai 相关 cookie 为 Netscape 格式
  4. 写入 cookies-muse.txt（网关直接可读）

依赖（一次性安装）：
  pip install playwright
  不需要下载浏览器：默认驱动你系统里已安装的 Edge（channel=msedge）。

用法：
  python tools\\fetch_cookies.py

可选参数：
  --output  输出文件路径（默认：当前目录下的 cookies-muse.txt）
  --url     登录页（默认：https://muse.ai）
  --timeout 最长等待秒数（默认 600，0 表示不限时）
"""
import argparse
import sys
import time
from pathlib import Path

# 登录完成后才会出现的会话 Cookie（出现即视为已登录）
AUTH_MARKERS = ("hatch_sess", "hatch_vml")
DEFAULT_URL = "https://muse.ai"


def keep_domain(domain: str) -> bool:
    d = domain.lstrip(".")
    return d.endswith("muse.ai") or d.endswith("meta.com") or "hatch" in d


def to_netscape(cookies) -> str:
    lines = ["# Netscape HTTP Cookie File"]
    kept = 0
    for c in cookies:
        domain = c.get("domain", "")
        if not keep_domain(domain):
            continue
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = int(c.get("expires", 0) or 0)
        if exp < 0:
            exp = 0
        path = c.get("path") or "/"
        name = c.get("name", "")
        value = c.get("value", "")
        lines.append(f"{domain}\t{include_subdomains}\t{path}\t{secure}\t{exp}\t{name}\t{value}")
        kept += 1
    return "\n".join(lines) + "\n", kept


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--output", default="cookies-muse.txt")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--timeout", type=int, default=600,
                    help="最长等待登录的秒数，0 表示不限时（默认 600）")
    args = ap.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("缺少 playwright，请先执行：", file=sys.stderr)
        print("  pip install playwright", file=sys.stderr)
        print("（无需下载浏览器，脚本会驱动系统里已安装的 Edge）", file=sys.stderr)
        return 1

    out = Path(args.output)
    start = time.time()

    print(f"正在打开 {args.url} ...")
    print("请在浏览器窗口里登录你的 Muse 账号（Google / Apple / 邮箱均可）。")
    print("登录成功后脚本会自动检测并抓取 Cookie。\n")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, channel="msedge")
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(args.url, wait_until="domcontentloaded")

        logged_in = False
        while True:
            if args.timeout > 0 and time.time() - start > args.timeout:
                print(f"\n[超时] 等待登录超过 {args.timeout} 秒，已放弃。", file=sys.stderr)
                browser.close()
                return 1
            cookies = ctx.cookies()
            names = {c.get("name") for c in cookies}
            if all(m in names for m in AUTH_MARKERS):
                logged_in = True
                break
            time.sleep(2)

        # 登录态已出现，稍等片刻确保会话稳定
        time.sleep(1)
        cookies = ctx.cookies()
        text, kept = to_netscape(cookies)
        out.write_text(text, encoding="utf-8", newline="\n")
        print(f"\n已登录，写入 {out}，共 {kept} 条 Cookie。")
        for c in cookies:
            if keep_domain(c.get("domain", "")):
                print(f"  {c.get('domain'):28s} {c.get('name'):32s}")
        browser.close()

    print("\n下一步：启动网关即可使用。")
    print("  Windows: powershell -File tools\\start_gateway.ps1")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
