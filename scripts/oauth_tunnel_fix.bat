@echo off
setlocal EnableExtensions
set "PATH=%SystemRoot%\System32;%SystemRoot%;%SystemRoot%\System32\Wbem;%PATH%"
cd /d "%~dp0.."
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" "scripts\diagnostics\oauth_tunnel_fix.py"
) else (
    python "scripts\diagnostics\oauth_tunnel_fix.py"
)
echo.
pause
