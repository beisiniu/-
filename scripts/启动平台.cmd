@echo off
rem Start the local backend on 127.0.0.1 and open the local URL.
rem ASCII-only on purpose: cmd.exe reads .cmd files in the OEM codepage.
setlocal EnableExtensions
set "ROOT=%~dp0.."
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

rem Make `lowair` importable: installed package first, otherwise the src layout.
"%PY%" -c "import lowair" >nul 2>&1
if errorlevel 1 set "PYTHONPATH=%ROOT%\src;%PYTHONPATH%"

chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"

pushd "%ROOT%"
"%PY%" -m lowair.api.launcher start
set "EXITCODE=%ERRORLEVEL%"
popd

if not "%EXITCODE%"=="0" (
    echo.
    echo [start] failed with exit code %EXITCODE%.
    echo [start] see data\runtime\server.log for details.
    pause
)
endlocal & exit /b %EXITCODE%
