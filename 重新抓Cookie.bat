@echo off
chcp 936 >nul
cd /d "%~dp0"
title 重新登录 muse.ai 抓 Cookie
echo 会弹出一个 Edge 窗口，在里面登录你自己的 muse.ai 账号。
echo 登录成功后窗口会自己关掉，Cookie 自动写进 gateway 目录。
echo.
pause
python -m pip install -q playwright
python gateway\fetch_cookies.py --output "gateway\cookies-muse.txt"
echo.
echo 完成。重启桌宠生效。
pause
