@echo off
setlocal DisableDelayedExpansion
if not exist "%~dp0.venv\Scripts\python.exe" (
    >&2 echo StreamDock: run install.bat first.
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -X utf8 -u "%~dp0scripts\streamdock_cli.py" %*
exit /b %ERRORLEVEL%
