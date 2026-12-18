@echo off
cd /d "%~dp0"
call "%~dp0scripts\ensure_venv.bat"
if errorlevel 1 (
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8007 --reload
if errorlevel 1 pause
