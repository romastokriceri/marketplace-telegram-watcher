@echo off
setlocal EnableExtensions
cd /d "%~dp0..\.."

rem Cloudflare Tunnel setup for oauth.z4r91.pp.ua -> http://127.0.0.1:8443
rem Opens browser for Cloudflare login; you click Authorize.

set "CF_DIR=%USERPROFILE%\.cloudflared"
set "BIN_DIR=%~dp0..\..\tools\cloudflared"
set "BIN=%BIN_DIR%\cloudflared.exe"
set "HOSTNAME=oauth.z4r91.pp.ua"
set "ORIGIN=http://127.0.0.1:8443"
set "TUNNEL_NAME=oauth-watcher"

if not exist "%BIN_DIR%" mkdir "%BIN_DIR%"

echo.
echo === Cloudflare Tunnel setup ===
echo Hostname: %HOSTNAME%
echo Origin:   %ORIGIN%
echo Tunnel:   %TUNNEL_NAME%
echo.

rem 1) Open Cloudflare dashboard (register / login in browser)
echo [1/6] Opening Cloudflare dashboard in browser...
start "" "https://dash.cloudflare.com/login"
timeout /t 2 /nobreak >nul

rem 2) Ensure cloudflared.exe
if not exist "%BIN%" (
    echo [2/6] Downloading cloudflared...
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "$u='https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe';" ^
      "Invoke-WebRequest -Uri $u -OutFile '%BIN%' -UseBasicParsing"
    if errorlevel 1 (
        echo [ERROR] Download failed. Install manually:
        echo   https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/
        pause
        exit /b 1
    )
) else (
    echo [2/6] cloudflared already at %BIN%
)

"%BIN%" --version
if errorlevel 1 (
    echo [ERROR] cloudflared.exe broken
    pause
    exit /b 1
)

echo.
echo [3/6] Browser login for THIS machine (Authorize cloudflared^)...
echo       Choose domain z4r91.pp.ua when asked.
echo       After browser shows success, return here and press a key.
"%BIN%" tunnel login
if errorlevel 1 (
    echo [ERROR] tunnel login failed
    pause
    exit /b 1
)
echo Login OK. Press any key to create tunnel + DNS...
pause >nul

echo.
echo [4/6] Create tunnel (ignore error if already exists^)...
"%BIN%" tunnel create %TUNNEL_NAME% 2>nul
"%BIN%" tunnel list

rem Find credentials json (newest in .cloudflared)
set "CRED="
for /f "delims=" %%F in ('dir /b /o-d "%CF_DIR%\*.json" 2^>nul') do (
    if not defined CRED set "CRED=%CF_DIR%\%%F"
)
if not defined CRED (
    echo [ERROR] No credentials JSON in %CF_DIR%
    echo Re-run tunnel login / create.
    pause
    exit /b 1
)

rem Tunnel UUID = filename without .json
for %%F in ("%CRED%") do set "TUNNEL_ID=%%~nF"
echo Using credentials: %CRED%
echo Tunnel id: %TUNNEL_ID%

echo.
echo [5/6] Writing config.yml ...
(
echo tunnel: %TUNNEL_ID%
echo credentials-file: %CRED%
echo.
echo ingress:
echo   - hostname: %HOSTNAME%
echo     service: %ORIGIN%
echo   - service: http_status:404
) > "%CF_DIR%\config.yml"
type "%CF_DIR%\config.yml"

echo.
echo Routing DNS %HOSTNAME% -^> tunnel...
"%BIN%" tunnel route dns %TUNNEL_NAME% %HOSTNAME%
if errorlevel 1 (
    echo [WARN] DNS route failed — maybe record already exists.
    echo In Cloudflare DNS set CNAME %HOSTNAME% -^> %TUNNEL_ID%.cfargotunnel.com Proxied.
    start "" "https://dash.cloudflare.com/"
)

echo.
echo [6/6] Keep oauth_server on :8443 running, then start tunnel.
echo.
echo Press any key to RUN tunnel now (leave this window open^)...
pause >nul

echo Starting: "%BIN%" tunnel run %TUNNEL_NAME%
echo Check: https://%HOSTNAME%/
echo Health: venv\Scripts\python.exe scripts\diagnostics\server_healthcheck.py
echo.
"%BIN%" tunnel run %TUNNEL_NAME%

echo.
echo Tunnel stopped.
pause
exit /b %ERRORLEVEL%
