@echo off
rem SPDX-License-Identifier: MIT
setlocal
where powershell.exe >nul 2>nul
if errorlevel 1 (
    echo Windows PowerShell 5.1 or later is required.
    exit /b 1
)
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\windows-start.ps1" %*
exit /b %errorlevel%
