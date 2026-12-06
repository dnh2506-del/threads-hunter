@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Threads Hunter Dashboard
echo Dang khoi dong Threads Hunter Dashboard tai http://localhost:8000 ...
start "" cmd /c "timeout /t 2 /nobreak >nul & start http://localhost:8000"
py -m uvicorn app:app --host 0.0.0.0 --port 8000
pause
