@echo off
setlocal EnableExtensions
rem Daily Cloudflare Tunnel for oauth.z4r91.pp.ua
rem (same as: cloudflared tunnel --protocol http2 run oauth-watcher)
rem First-time DNS/login: scripts\cloudflare_tunnel_setup.bat
rem Bot/oauth_server: run.bat (port 8443 must be up)

set "PATH=%SystemRoot%\System32;%SystemRoot%;%SystemRoot%\System32\Wbem;%PATH%"
cd /d "%~dp0.."

set "TUNNEL_NAME=oauth-watcher"
set "PROTOCOL=http2"
set "BIN="

if exist "tools\cloudflared\cloudflared.exe" set "BIN=%CD%\tools\cloudflared\cloudflared.exe"
if not defined BIN if exist "C:\apps\tools\cloudflared\cloudflared.exe" set "BIN=C:\apps\tools\cloudflared\cloudflared.exe"
if not defined BIN if exist "C:\apps\VintedParsWinDoc\tools\cloudflared\cloudflared.exe" set "BIN=C:\apps\VintedParsWinDoc\tools\cloudflared\cloudflared.exe"
if not defined BIN if exist "%LOCALAPPDATA%\cloudflared\cloudflared.exe" set "BIN=%LOCALAPPDATA%\cloudflared\cloudflared.exe"
if not defined BIN if exist "C:\cloudflared\cloudflared.exe" set "BIN=C:\cloudflared\cloudflared.exe"

if not defined BIN (
    where cloudflared.exe >nul 2>&1 && for /f "delims=" %%I in ('where cloudflared.exe') do (
        if not defined BIN set "BIN=%%I"
    )
)

if not defined BIN (
    echo [ERROR] cloudflared.exe not found.
    echo Put it in tools\cloudflared\ or run scripts\cloudflare_tunnel_setup.bat once.
    pause
    exit /b 1
)

echo.
echo === OAuth Cloudflare Tunnel ===
echo BIN:    %BIN%
echo Tunnel: %TUNNEL_NAME%
echo Proto:  %PROTOCOL%
echo Check:  https://oauth.z4r91.pp.ua/
echo.
echo Make sure run.bat / oauth_server is already on :8443
echo Leave this window OPEN. Wait for: Registered tunnel connection
echo.

"%BIN%" tunnel --protocol %PROTOCOL% run %TUNNEL_NAME%

echo.
echo Tunnel stopped.
pause
