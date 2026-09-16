@echo off
:: Elevates and applies PEAK Wi-Fi timeout fixes
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"%~dp0fix-peak-wifi.ps1\"'"
