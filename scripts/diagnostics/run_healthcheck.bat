@echo off
rem Run from repo root or VintedParsWinDoc:
rem   scripts\diagnostics\run_healthcheck.bat
cd /d "%~dp0..\.."
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" "scripts\diagnostics\server_healthcheck.py"
) else (
    python "scripts\diagnostics\server_healthcheck.py"
)
echo.
pause
