@echo off
REM JobPilot OS - double-click to start everything.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
echo.
pause
