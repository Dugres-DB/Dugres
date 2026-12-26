@echo off
rem SPDX-License-Identifier: MIT
setlocal
cd /d "%~dp0"
docker compose down
exit /b %errorlevel%
