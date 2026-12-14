@echo off
rem WeatherPi: undo a prepared update, so the card starts normally (D32).
rem Only needed if the person who sent you the update asks for it.
setlocal
title WeatherPi update - undo
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0files\weatherpi-update-card.ps1" -Undo
echo.
pause
