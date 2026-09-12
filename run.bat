@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem 1) Already-created venv (best — no PATH / py needed)
set "PYEXE="
if exist "%~dp0venv\Scripts\python.exe" set "PYEXE=%~dp0venv\Scripts\python.exe"

rem 2) Common install locations (Python313 / 312 / 311 …)
if not defined PYEXE call :find_python_install

rem 3) py launcher / PATH
if not defined PYEXE (
    where py >nul 2>&1 && (
        for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set "PYEXE=%%I"
    )
)
if not defined PYEXE (
    where python >nul 2>&1 && (
        for /f "delims=" %%I in ('where python') do (
            if not defined PYEXE set "PYEXE=%%I"
        )
    )
)

if not defined PYEXE (
    echo [ERROR] Python не знайдено ^(exit 103 = py без runtime^).
    echo         Очікуваний шлях типу:
    echo           %%LocalAppData%%\Programs\Python\Python313\python.exe
    echo         Або вкажи вручну:
    echo           set PYTHON_EXE=C:\Users\...\Python313\python.exe
    echo           run.bat
    pause
    exit /b 103
)

rem Optional override: set PYTHON_EXE=C:\full\path\python.exe
if defined PYTHON_EXE if exist "%PYTHON_EXE%" set "PYEXE=%PYTHON_EXE%"

echo Using: %PYEXE%
"%PYEXE%" -c "import sys; print(sys.version)"
if errorlevel 1 (
    echo [ERROR] Цей python.exe не запускається.
    pause
    exit /b 1
)

if not exist "%~dp0venv\Scripts\python.exe" (
    echo Venv не знайдено, створюю...
    "%PYEXE%" -m venv "%~dp0venv"
    if errorlevel 1 (
        echo [ERROR] Не вдалося створити venv.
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

"%~dp0venv\Scripts\python.exe" run.py
set "EC=%ERRORLEVEL%"
if not "%EC%"=="0" (
    echo [ERROR] run.py exit code %EC%
    pause
)
exit /b %EC%

:find_python_install
if defined PYTHON_EXE if exist "%PYTHON_EXE%" (
    set "PYEXE=%PYTHON_EXE%"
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
    if exist "C:\Python\%%V\python.exe" (
        set "PYEXE=C:\Python\%%V\python.exe"
        goto :eof
    )
    if exist "C:\%%V\python.exe" (
        set "PYEXE=C:\%%V\python.exe"
        goto :eof
    )
)
goto :eof
