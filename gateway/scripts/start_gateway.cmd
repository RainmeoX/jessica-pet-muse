@echo off
rem muse-gateway launcher for Task Scheduler / Windows startup.
rem
rem Runs the gateway with the venv one directory up (..\..\.venv relative
rem to this script is <repo-parent>\.venv). Override the interpreter by
rem setting MUSE_GW_PYTHON. Output goes to %LOCALAPPDATA%\muse-gateway\
rem gateway.log (rotated at ~10 MB) so a scheduled task loses no logs.
setlocal
set "PYTHONIOENCODING=utf-8"
rem resolve the interpreter relative to THIS script before changing dir
if not defined MUSE_GW_PYTHON set "MUSE_GW_PYTHON=%~dp0..\..\.venv\Scripts\python.exe"
cd /d "%~dp0.."

if not defined MUSE_GW_PYTHON set "MUSE_GW_PYTHON=..\..\.venv\Scripts\python.exe"
if not exist "%MUSE_GW_PYTHON%" (
  echo [start_gateway] interpreter not found: %MUSE_GW_PYTHON% 1>&2
  exit /b 1
)

set "LOGDIR=%LOCALAPPDATA%\muse-gateway"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
set "LOGFILE=%LOGDIR%\gateway.log"
if exist "%LOGFILE%" for %%F in ("%LOGFILE%") do if %%~zF GTR 10485760 move /y "%LOGFILE%" "%LOGFILE%.old" >nul

echo. >> "%LOGFILE%"
echo [start_gateway] starting %date% %time% >> "%LOGFILE%"
"%MUSE_GW_PYTHON%" server.py --port 18081 >> "%LOGFILE%" 2>&1
