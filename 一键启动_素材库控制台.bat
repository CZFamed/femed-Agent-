@echo off
rem ASCII only: cmd mis-parses batch files that contain non-ASCII bytes.
rem All Chinese messages are printed by Python (pulse.console.launcher).
chcp 65001 >nul
cd /d "%~dp0"
title Pulse Media Console
if exist ".venv\Scripts\python.exe" goto run
echo.
echo [ERROR] Python runtime not found: .venv\Scripts\python.exe
echo Please copy the WHOLE folder including the .venv directory, then try again.
echo.
pause
exit /b 1

:run
rem The workspace may carry a low-integrity label (left by a sandboxed coding
rem tool). Windows then runs this launcher at low privilege, and Edge shows a
rem "existing instance is running elevated" warning when a page is opened.
rem Re-tagging the interpreter as high-integrity keeps the launcher at full
rem desktop privilege. The command is harmless when the label is already fine.
icacls ".venv\Scripts\python.exe" /setintegritylevel High >nul 2>&1
icacls ".venv\Scripts\pythonw.exe" /setintegritylevel High >nul 2>&1
".venv\Scripts\python.exe" -m pulse.console.launcher
if errorlevel 1 pause
