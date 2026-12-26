@echo off
REM JobPilot OS - double-click to start everything.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1" %*
echo.
pause
