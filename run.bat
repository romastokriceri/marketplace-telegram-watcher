@echo off
setlocal
cd /d "%~dp0"

rem Prefer venv python (не залежить від PATH). Інакше py launcher / python.
set "PY="
if exist "venv\Scripts\python.exe" set "PY=venv\Scripts\python.exe"
if not defined PY (
    where py >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
    where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo [ERROR] Python не знайдено. Встанови Python з галочкою "Add to PATH"
    echo         або запусти: py -3 -m venv venv
    echo         Потім знову: run.bat
    pause
    exit /b 1
)

if not exist "venv\Scripts\python.exe" (
    echo Venv не знайдено, створюю...
    %PY% -m venv venv
    if errorlevel 1 (
        echo [ERROR] Не вдалося створити venv.
        pause
        exit /b 1
    )
    "venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] pip install failed.
        pause
        exit /b 1
    )
)

"venv\Scripts\python.exe" run.py
set "EC=%ERRORLEVEL%"
if not "%EC%"=="0" (
    echo [ERROR] run.py exit code %EC%
    pause
)
exit /b %EC%
