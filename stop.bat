@echo off
REM JobPilot OS - stop all services. Your data is kept.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop.ps1"
echo.
pause
