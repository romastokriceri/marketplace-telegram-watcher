@echo off
setlocal EnableExtensions
cd /d "%~dp0..\.."

rem Cloudflare Tunnel: oauth.z4r91.pp.ua -> http://127.0.0.1:8443
rem Chrome Incognito for login. No bare "timeout"/"powershell" (broken PATH).

set "PATH=%SystemRoot%\System32;%SystemRoot%;%SystemRoot%\System32\Wbem;%PATH%"

set "CF_DIR=%USERPROFILE%\.cloudflared"
set "BIN_DIR=%CD%\tools\cloudflared"
set "BIN=%BIN_DIR%\cloudflared.exe"
if not exist "%BIN%" if exist "C:\apps\tools\cloudflared\cloudflared.exe" (
    set "BIN=C:\apps\tools\cloudflared\cloudflared.exe"
    set "BIN_DIR=C:\apps\tools\cloudflared"
)
set "HOSTNAME=oauth.z4r91.pp.ua"
set "ORIGIN=http://127.0.0.1:8443"
set "TUNNEL_NAME=oauth-watcher"
set "LOGIN_URL=https://dash.cloudflare.com/login"

set "VENV_PY=%CD%\venv\Scripts\python.exe"
if not exist "%VENV_PY%" set "VENV_PY=python"

if not exist "%BIN_DIR%" mkdir "%BIN_DIR%"

echo.
echo === Cloudflare Tunnel setup ===
echo Hostname: %HOSTNAME%
echo Origin:   %ORIGIN%
echo Tunnel:   %TUNNEL_NAME%
echo.

rem 1) Chrome Incognito (anonymous)
echo [1/6] Opening Cloudflare login in Chrome Incognito...
call :open_chrome_incognito "%LOGIN_URL%"
"%SystemRoot%\System32\ping.exe" 127.0.0.1 -n 3 >nul 2>&1

rem 2) Download cloudflared via Python (no PowerShell required)
if not exist "%BIN%" (
    echo [2/6] Downloading cloudflared via Python...
    "%VENV_PY%" -c "import urllib.request; from pathlib import Path; u='https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe'; p=Path(r'%BIN%'); p.parent.mkdir(parents=True, exist_ok=True); urllib.request.urlretrieve(u, p); print('saved', p, p.stat().st_size)"
    if errorlevel 1 (
        echo [ERROR] Download failed.
        echo Manual: https://github.com/cloudflare/cloudflared/releases
        echo Save as: %BIN%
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
echo [3/6] cloudflared tunnel login — Authorize in the Incognito window.
echo       Domain: z4r91.pp.ua
echo       After success in browser, return here.
if exist "%CF_DIR%\cert.pem" (
    echo       cert.pem already exists — skip login ^(OK^).
) else (
    "%BIN%" tunnel login
    if errorlevel 1 (
        echo [ERROR] tunnel login failed
        pause
        exit /b 1
    )
)
echo Login OK. Press any key to create tunnel + DNS...
pause >nul

echo.
echo [4/6] Create tunnel (ignore if already exists^)...
"%BIN%" tunnel create %TUNNEL_NAME% 2>nul
"%BIN%" tunnel list

set "CRED="
for /f "delims=" %%F in ('dir /b /o-d "%CF_DIR%\*.json" 2^>nul') do (
    if not defined CRED set "CRED=%CF_DIR%\%%F"
)
if not defined CRED (
    echo [ERROR] No credentials JSON in %CF_DIR%
    pause
    exit /b 1
)

for %%F in ("%CRED%") do set "TUNNEL_ID=%%~nF"
echo Using credentials: %CRED%
echo Tunnel id: %TUNNEL_ID%

echo.
echo [5/6] Writing config.yml ...
(
echo protocol: http2
echo tunnel: %TUNNEL_ID%
echo credentials-file: %CRED:\=/%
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
    echo [WARN] DNS route failed — set CNAME manually in Dashboard.
    call :open_chrome_incognito "https://dash.cloudflare.com/"
)

echo.
echo [6/6] Keep oauth_server on :8443 running.
echo Press any key to RUN tunnel with http2 (leave this window open^)...
pause >nul

echo Starting tunnel (protocol=http2^)...
echo Check: https://%HOSTNAME%/
"%BIN%" tunnel --protocol http2 run %TUNNEL_NAME%

echo.
echo Tunnel stopped.
pause
exit /b %ERRORLEVEL%

:open_chrome_incognito
set "URL=%~1"
set "CHROME="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined CHROME if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not defined CHROME if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" set "CHROME=%LocalAppData%\Google\Chrome\Application\chrome.exe"
if defined CHROME (
    start "" "%CHROME%" --incognito "%URL%"
    goto :eof
)
rem fallback: default browser
start "" "%URL%"
echo [WARN] Chrome not found — opened default browser (not Incognito).
goto :eof
