@echo off
chcp 936 >nul
cd /d "%~dp0"
title Íø¹Ø×´Ì¬
python muse_gateway_ctl.py status
echo.
pause
