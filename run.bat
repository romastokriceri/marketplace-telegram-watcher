@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem ASCII-only messages: cmd often breaks UTF-8 Cyrillic (mojibake).

set "PYEXE="

rem Optional override:
rem   set PYTHON_EXE=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe
if defined PYTHON_EXE if exist "%PYTHON_EXE%" set "PYEXE=%PYTHON_EXE%"

rem Prefer existing venv (works even if system Python left PATH).
if not defined PYEXE if exist "%~dp0venv\Scripts\python.exe" (
    set "PYEXE=%~dp0venv\Scripts\python.exe"
)

rem This server's known install + common layouts.
if not defined PYEXE call :find_python_install

if not defined PYEXE (
    where py >nul 2>&1 && (
        for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set "PYEXE=%%I"
    )
)
if not defined PYEXE (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined PYEXE set "PYEXE=%%I"
    )
)

if not defined PYEXE (
    echo [ERROR] Python not found. Exit 103 usually means "py" launcher has no runtime.
    echo Expected:
    echo   C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe
    echo Fix:
    echo   set PYTHON_EXE=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe
    echo   run.bat
    pause
    exit /b 103
)

echo Using: %PYEXE%
"%PYEXE%" -c "import sys; print(sys.version)"
if errorlevel 1 (
    echo [ERROR] That python.exe failed to start.
    pause
    exit /b 1
)

rem If PYEXE is already the venv interpreter, skip recreate.
if /I "%PYEXE%"=="%~dp0venv\Scripts\python.exe" goto :run

if not exist "%~dp0venv\Scripts\python.exe" (
    echo Creating venv...
    "%PYEXE%" -m venv "%~dp0venv"
    if errorlevel 1 (
        echo [ERROR] venv create failed.
        pause
        exit /b 1
    )
    "%~dp0venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] pip install failed.
        pause
        exit /b 1
    )
)

:run
"%~dp0venv\Scripts\python.exe" run.py
set "EC=%ERRORLEVEL%"
if not "%EC%"=="0" (
    echo [ERROR] run.py exit code %EC%
    pause
)
exit /b %EC%

:find_python_install
rem Exact path from this deployment (Administrator + Python 3.13).
if exist "C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe" (
    set "PYEXE=C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe"
    goto :eof
)
if exist "%LocalAppData%\Programs\Python\Python313\python.exe" (
    set "PYEXE=%LocalAppData%\Programs\Python\Python313\python.exe"
    goto :eof
)
for %%V in (Python313 Python312 Python311 Python310 Python39) do (
    if exist "%LocalAppData%\Programs\Python\%%V\python.exe" (
        set "PYEXE=%LocalAppData%\Programs\Python\%%V\python.exe"
        goto :eof
    )
    if exist "%ProgramFiles%\Python\%%V\python.exe" (
        set "PYEXE=%ProgramFiles%\Python\%%V\python.exe"
        goto :eof
    )
    if exist "%ProgramFiles%\%%V\python.exe" (
        set "PYEXE=%ProgramFiles%\%%V\python.exe"
        goto :eof
    )
)
goto :eof
