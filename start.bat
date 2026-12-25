@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"
echo.
echo Antigravity Studio stopped (exit code %EXIT_CODE%).
pause
exit /b %EXIT_CODE%
