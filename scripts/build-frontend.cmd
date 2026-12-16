@echo off
rem Build the frontend with the portable Node shipped in this repo.
rem ASCII-only on purpose: cmd.exe reads .cmd files in the OEM codepage.
setlocal
set "ROOT=%~dp0.."
set "TOOLCHAIN=%ROOT%\.toolchain\node-v26.15.0-win-x64"
set "NODE=%TOOLCHAIN%\node.exe"
set "NPM=%TOOLCHAIN%\npm.cmd"
set "PATH=%TOOLCHAIN%;%PATH%"

if not exist "%NODE%" (
  echo [build-frontend] portable node not found: %NODE%
  exit /b 1
)

pushd "%ROOT%\frontend"
if not exist "node_modules" (
  echo [build-frontend] first run: installing dependencies, network required, may be slow...
  call "%NPM%" install --no-audit --no-fund
  if errorlevel 1 (
    popd
    echo [build-frontend] npm install failed
    exit /b 1
  )
)

echo [build-frontend] typecheck + build ...
call "%NPM%" run build
if errorlevel 1 (
  popd
  echo [build-frontend] build failed
  exit /b 1
)
popd

if exist "%ROOT%\frontend\dist\index.html" (
  echo [build-frontend] OK: %ROOT%\frontend\dist
  exit /b 0
)
echo [build-frontend] dist\index.html was not produced
exit /b 1
