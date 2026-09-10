@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0open-linux-dashboard.ps1" %*
set "pm_launcher_exit=%errorlevel%"
pause
exit /b %pm_launcher_exit%
