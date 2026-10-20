@echo off
setlocal
for %%I in ("%~dp0..\..") do set "PROJECT_ROOT=%%~fI"
cd /d "%PROJECT_ROOT%"

echo Running OmniRouter diagnostics in:
echo %PROJECT_ROOT%
echo.

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" "scripts\diagnostics\omnirouter_diagnostic.py"
) else (
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 "scripts\diagnostics\omnirouter_diagnostic.py"
    ) else (
        python "scripts\diagnostics\omnirouter_diagnostic.py"
    )
)

set "RESULT=%ERRORLEVEL%"
echo.
if "%RESULT%"=="0" (
    echo OmniRouter check passed.
) else (
    echo OmniRouter check found a problem. Read the messages above.
)
pause
exit /b %RESULT%
