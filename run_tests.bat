@echo off
cd /d "%~dp0"
call "%~dp0scripts\ensure_venv.bat"
if errorlevel 1 (
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m unittest discover -s tests
pause
