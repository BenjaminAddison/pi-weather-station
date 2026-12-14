@echo off
rem WeatherPi: put the update on the WeatherPi's SD card (D32). Double-click this file.
setlocal
title WeatherPi update
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0files\weatherpi-update-card.ps1"
echo.
pause
