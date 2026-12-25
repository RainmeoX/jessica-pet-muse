@echo off
chcp 936 >nul
cd /d "%~dp0"
title 杰西卡 V7 - Muse 网关版
echo ==========================================
echo    杰西卡 V7 - 接上 Muse 网关
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [!] 没找到 python。先装 Python 3.10 以上，装的时候勾上 Add to PATH
  pause
  exit /b 1
)

echo [1/3] 检查依赖，第一次会慢一点...
python -m pip install -q pillow fastapi "uvicorn>=0.30" "cryptography>=43" "websockets>=13" "requests>=2.31"
if errorlevel 1 (
  echo [!] 依赖没装上，看上面报错
  pause
  exit /b 1
)

if not exist "gateway\cookies-muse.txt" (
  echo [2/3] 还没登录过 Muse，先抓一次 Cookie
  python -m pip install -q playwright
  python gateway\fetch_cookies.py --output "gateway\cookies-muse.txt"
  if not exist "gateway\cookies-muse.txt" (
    echo [!] Cookie 没抓到。桌宠会起来，但还不会说话
  )
) else (
  echo [2/3] Cookie 已有
)

echo [3/3] 启动桌宠
start "" pythonw "jessica_pet_v7.py"
echo.
echo 桌宠应该在右下角了。网关状态看「查看网关状态.bat」。
timeout /t 3 >nul
exit /b 0
