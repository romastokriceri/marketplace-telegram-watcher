@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem ASCII-only: cmd mojibakes UTF-8 Cyrillic.

set "BASE_PY="
set "VENV_PY=%~dp0venv\Scripts\python.exe"

rem Optional: set PYTHON_EXE=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe
if defined PYTHON_EXE if exist "%PYTHON_EXE%" set "BASE_PY=%PYTHON_EXE%"
if not defined BASE_PY call :find_python_install
if not defined BASE_PY (
    where python >nul 2>&1 && (
        for /f "delims=" %%I in ('where python') do (
            if not defined BASE_PY set "BASE_PY=%%I"
        )
    )
)
if not defined BASE_PY (
    where py >nul 2>&1 && (
        for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set "BASE_PY=%%I"
    )
)

rem Drop broken venv (copied from another PC / missing home Python).
if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import sys" >nul 2>&1
    if errorlevel 1 (
        echo [WARN] venv is broken ^(points to missing Python, e.g. another PC^). Recreating...
        rmdir /s /q "%~dp0venv"
    )
)

if not exist "%VENV_PY%" (
    if not defined BASE_PY (
        echo [ERROR] No working Python to create venv.
        echo Install Python 3.13 or set PYTHON_EXE to full path of python.exe
        pause
        exit /b 103
    )
    echo Using base: %BASE_PY%
    "%BASE_PY%" -c "import sys; print(sys.version)"
    if errorlevel 1 (
        echo [ERROR] Base python.exe failed to start.
        pause
        exit /b 1
    )
    echo Creating venv...
    "%BASE_PY%" -m venv "%~dp0venv"
    if errorlevel 1 (
        echo [ERROR] venv create failed.
        pause
        exit /b 1
    )
    "%VENV_PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] pip install failed.
        pause
        exit /b 1
    )
)

echo Using: %VENV_PY%
"%VENV_PY%" -c "import sys; print(sys.version)"
if errorlevel 1 (
    echo [ERROR] venv python still broken.
    pause
    exit /b 1
)

rem Show deployed revision so Better Stack / console mismatches are obvious
where git >nul 2>&1 && (
    for /f "delims=" %%H in ('git rev-parse --short HEAD 2^>nul') do echo Git HEAD: %%H
)

rem Fail early when server checkout is enabled but Playwright/Chromium is unavailable.
echo Checking Playwright Chromium runtime ...
"%VENV_PY%" scripts\diagnostics\check_playwright_server.py
if errorlevel 1 (
    echo [ERROR] Playwright checkout runtime is not ready.
    echo Run: "%VENV_PY%" -m playwright install chromium
    pause
    exit /b 104
)

rem eBay OAuth + Vinted Connect (separate window; /k keeps window open on crash)
echo Starting oauth_server.py ...
start "oauth_server" cmd /k ""%VENV_PY%" oauth_server.py"

rem Local Windows Vinted agent (binds 127.0.0.1:43128; routes traffic via 2nd proxy)
if not "%DISABLE_WIN_AGENT%"=="1" (
    echo Starting checkout.mac_agent ...
    start "vinted_agent" cmd /k ""%VENV_PY%" -m checkout.mac_agent"
)

echo Starting run.py ...
"%VENV_PY%" run.py
set "EC=%ERRORLEVEL%"
if not "%EC%"=="0" (
    echo [ERROR] run.py exit code %EC%
    pause
)
exit /b %EC%

:find_python_install
if exist "C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe" (
    set "BASE_PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe"
    goto :eof
)
if exist "%LocalAppData%\Programs\Python\Python313\python.exe" (
    set "BASE_PY=%LocalAppData%\Programs\Python\Python313\python.exe"
    goto :eof
)
for %%V in (Python313 Python312 Python311 Python310) do (
    if exist "%LocalAppData%\Programs\Python\%%V\python.exe" (
        set "BASE_PY=%LocalAppData%\Programs\Python\%%V\python.exe"
        goto :eof
    )
)
goto :eof
