@echo off
rem Stop only the processes this application started (registered in data\runtime\*.json).
rem It never kills other Python processes.
rem ASCII-only on purpose: cmd.exe reads .cmd files in the OEM codepage.
setlocal EnableExtensions
set "ROOT=%~dp0.."
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

"%PY%" -c "import lowair" >nul 2>&1
if errorlevel 1 set "PYTHONPATH=%ROOT%\src;%PYTHONPATH%"

chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"

pushd "%ROOT%"
"%PY%" -m lowair.api.launcher stop
set "EXITCODE=%ERRORLEVEL%"
popd

endlocal & exit /b %EXITCODE%
