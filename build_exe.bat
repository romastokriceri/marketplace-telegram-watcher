@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PY_EXE="
if exist "%~dp0venv\Scripts\python.exe" set "PY_EXE=%~dp0venv\Scripts\python.exe"
if not defined PY_EXE if exist "C:\Users\Roma\AppData\Local\Programs\Python\Python311\python.exe" (
    set "PY_EXE=C:\Users\Roma\AppData\Local\Programs\Python\Python311\python.exe"
)
if not defined PY_EXE set "PY_EXE=python"

echo Using Python: %PY_EXE%
"%PY_EXE%" -m pip install --upgrade pyinstaller pystray pillow playwright python-dotenv fastapi uvicorn pydantic
if errorlevel 1 (
    echo [ERROR] Failed to install build dependencies.
    pause
    exit /b 1
)

echo Building VintedBuyer.exe ...
"%PY_EXE%" -m PyInstaller ^
    --noconfirm ^
    --onefile ^
    --noconsole ^
    --name VintedBuyer ^
    --collect-all checkout ^
    --collect-all pystray ^
    --collect-all playwright ^
    --hidden-import pystray._win32 ^
    --hidden-import PIL._tkinter_finder ^
    --hidden-import vinted_antibot ^
    --hidden-import vinted_checkout_selectors ^
    --hidden-import vinted_proxy_pool ^
    --hidden-import uvicorn.logging ^
    --hidden-import uvicorn.loops.auto ^
    --hidden-import uvicorn.protocols.http.auto ^
    tray_agent.py

if errorlevel 1 (
    echo [ERROR] PyInstaller build failed.
    pause
    exit /b 1
)

copy /Y vinted_buyer.json.example dist\vinted_buyer.json.example >nul
echo.
echo [OK] Build complete: dist\VintedBuyer.exe
echo Copy dist\VintedBuyer.exe + dist\vinted_buyer.json (renamed from .example) to buyer PC.
pause
