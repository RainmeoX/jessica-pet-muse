@echo off
chcp 936 >nul
cd /d "%~dp0"
title 杰西卡 V4 调试
echo 这个窗口会显示所有报错。关窗就等于退出桌宠。
echo.
python "jessica_pet_v4.py"
echo.
echo 已退出。上面有报错的话截图发我。
pause
