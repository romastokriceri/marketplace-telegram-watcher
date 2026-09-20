@echo off
:: Elevates and disables Radmin VPN adapter + service
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"%~dp0disable-radmin-vpn.ps1\"'"
