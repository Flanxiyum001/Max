@echo off
rem Installs MAX as a Windows app: Start menu + desktop shortcut that opens MAX in its
rem own window (Microsoft Edge app mode, no tabs or address bar). Nothing else changes.
rem Set MAX_APP_URL to use a different MAX server. Run with --uninstall to remove.
setlocal EnableExtensions
if not defined MAX_APP_URL set "MAX_APP_URL=https://max-orb.onrender.com"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_max_app.ps1" -Url "%MAX_APP_URL%" %*
set "exitCode=%errorlevel%"
if not "%exitCode%"=="0" if not defined MAX_NO_PAUSE pause
exit /b %exitCode%
