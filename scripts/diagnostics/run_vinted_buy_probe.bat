@echo off
rem Live Vinted probes for one-click buy.
rem From repo root:
rem   scripts\diagnostics\run_vinted_buy_probe.bat
rem
rem Optional env (set before run):
rem   VINTED_LIVE_CHAT_ID=...
rem   VINTED_LIVE_ITEM_URL=https://www.vinted.de/items/...
rem   VINTED_LIVE_CLICK_PAY=0
rem   VINTED_LIVE_CHECKOUT=1
cd /d "%~dp0..\.."
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" "scripts\diagnostics\vinted_buy_probe.py" %*
) else (
    python "scripts\diagnostics\vinted_buy_probe.py" %*
)
echo.
pause
