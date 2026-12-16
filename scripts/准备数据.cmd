@echo off
rem Prepare (or refresh) a case bundle. The normal path works offline:
rem it only reads the frozen bundle / local cache, no network access.
rem Optional refresh:  scripts\prepare-data.cmd --refresh [--proxy http://127.0.0.1:7897]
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
"%PY%" -m lowair.api.launcher prepare %*
set "EXITCODE=%ERRORLEVEL%"
popd

if not "%EXITCODE%"=="0" (
    echo.
    echo [prepare] finished with exit code %EXITCODE%.
    echo [prepare] the normal path needs no network; use --refresh only when you really want to re-download.
    pause
)
endlocal & exit /b %EXITCODE%
