@echo off
setlocal
title Seedance Studio

set PY=C:\Users\伍\.workbuddy\binaries\python\envs\default\Scripts\python.exe

if not exist "%PY%" (
  echo [ERROR] Python not found: %PY%
  echo Please edit start.bat and set PY to your python.exe path.
  pause
  exit /b 1
)

if not exist "%~dp0.env" (
  echo [WARN] .env not found. ARK_API_KEY is not configured yet.
  echo Copy .env.example to .env and fill ARK_API_KEY first.
  echo The server will still start, but rendering will fail until the key is set.
  echo.
)

cd /d "%~dp0"
echo Starting Seedance Studio at http://127.0.0.1:8000 ...
echo (Close this window to stop the server)
echo.

"%PY%" -m uvicorn server:app --host 127.0.0.1 --port 8000

echo.
echo [Server exited] If you see errors above, check:
echo   1. Port 8000 already in use?  2. deps: python -m pip install -r requirements.txt
pause
