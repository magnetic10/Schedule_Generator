@echo off
if exist ".venv\Scripts\python.exe" exit /b 0

echo [INFO] Virtual environment not found. Creating .venv ...
where python >nul 2>&1
if not errorlevel 1 (
    python -m venv ".venv"
) else (
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 -m venv ".venv"
    ) else (
        echo [ERROR] Python is not installed or not in PATH.
        exit /b 1
    )
)

if errorlevel 1 (
    echo [ERROR] Failed to create virtual environment.
    exit /b 1
)

echo [INFO] Installing dependencies from requirements.txt ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies.
    exit /b 1
)

echo [INFO] Virtual environment is ready.
exit /b 0
