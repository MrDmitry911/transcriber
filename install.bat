@echo off
setlocal
cd /d "%~dp0"
title Transcriber - installation
echo ==========================================================
echo   Transcriber: one-time installation (needs internet)
echo   Takes 3-10 minutes. Do not close this window.
echo ==========================================================
echo.
set "UV_PYTHON_INSTALL_DIR=%~dp0runtime\python"
set "UV_CACHE_DIR=%~dp0runtime\cache"
set "UV_PYTHON_PREFERENCE=only-managed"
set "UV_LINK_MODE=copy"
if not exist runtime mkdir runtime

if exist runtime\uv.exe goto have_uv
echo [1/4] Downloading installer tool (uv)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -Uri 'https://github.com/astral-sh/uv/releases/download/0.13.5/uv-x86_64-pc-windows-msvc.zip' -OutFile 'runtime\uv.zip'; Expand-Archive -Path 'runtime\uv.zip' -DestinationPath 'runtime\uvtmp' -Force; Copy-Item 'runtime\uvtmp\uv.exe' 'runtime\uv.exe'; Remove-Item 'runtime\uv.zip','runtime\uvtmp' -Recurse -Force"
if errorlevel 1 goto fail
:have_uv

echo [2/4] Python 3.12 (inside this folder only)...
if exist runtime\venv\Scripts\python.exe goto have_venv
runtime\uv.exe venv runtime\venv --python 3.12
if errorlevel 1 goto fail
:have_venv

echo [3/4] Libraries...
runtime\uv.exe pip install --python runtime\venv\Scripts\python.exe -r requirements.txt
if errorlevel 1 goto fail
runtime\uv.exe cache clean >nul 2>&1

echo [4/4] Speech models (~250 MB) and desktop shortcut...
runtime\venv\Scripts\python.exe app\setup_app.py
if errorlevel 1 goto fail

echo.
echo ==========================================================
echo   DONE. Start the program with the desktop shortcut.
echo   Internet is no longer needed.
echo ==========================================================
pause
exit /b 0

:fail
echo.
echo ERROR. Make a screenshot of this window and send it.
pause
exit /b 1
