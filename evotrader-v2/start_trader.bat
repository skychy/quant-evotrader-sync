@echo off
setlocal EnableExtensions
rem ---------------------------------------------------------------
rem  EvoTrader - Windows launcher
rem  ASCII only on purpose: avoids GBK mojibake in cmd.exe.
rem  Works from any folder, never writes outside this project.
rem  Usage: start_trader.bat [--check] [--no-browser] [--help]
rem ---------------------------------------------------------------

chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
title EvoTrader

cd /d "%~dp0"
set "PROJECT=%CD%"
set "URL=http://127.0.0.1:8777/"
set "OPEN_BROWSER=1"
set "CHECK_ONLY="
set "NO_PAUSE="

:parse_args
if "%~1"=="" goto :args_done
if /i "%~1"=="--check" (
  set "CHECK_ONLY=1"
  shift
  goto :parse_args
)
if /i "%~1"=="--no-browser" (
  set "OPEN_BROWSER="
  shift
  goto :parse_args
)
if /i "%~1"=="--no-pause" (
  set "NO_PAUSE=1"
  shift
  goto :parse_args
)
if /i "%~1"=="--help" goto :usage
if /i "%~1"=="/?" goto :usage
echo [WARN] Unknown option: %~1
shift
goto :parse_args

:args_done
echo ============================================================
echo  EvoTrader
echo  Project : %PROJECT%
echo ============================================================
echo.

call :sanity_check
if errorlevel 1 goto :fail

call :find_python
if not defined PY goto :no_python

echo [OK] Python found: %PY%
%PY% -c "import sys;print('     version:',sys.version.split()[0])"
%PY% -c "import sys;raise SystemExit(0 if sys.version_info[:2]>=(3,10) else 1)" >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python 3.10 or newer is required.
  goto :fail
)

rem Prefer compatible local wheels. --check never installs anything.
if not defined CHECK_ONLY if exist "wheels\metatrader5-*.whl" (
  %PY% -c "import importlib.util as u;raise SystemExit(u.find_spec('MetaTrader5') is None)" >nul 2>&1 || %PY% -m pip install --disable-pip-version-check --no-index --find-links="wheels" MetaTrader5
)
call :check_packages
if errorlevel 1 if not defined CHECK_ONLY if exist "wheels\*.whl" (
  echo [INFO] Checking local wheels for missing dependencies...
  %PY% -m pip install --disable-pip-version-check --no-index --find-links="wheels" fastapi uvicorn pandas numpy pyarrow httpx websocket-client
  call :check_packages
)
if errorlevel 1 (
  if defined CHECK_ONLY goto :fail
  echo.
  choice /c YN /m "Install the missing packages now with pip"
  if errorlevel 2 (
    echo [ERROR] Required packages are missing. Nothing started.
    goto :fail
  )
  echo.
  echo Installing packages, please wait...
  %PY% -m pip install --disable-pip-version-check fastapi "uvicorn[standard]" pandas numpy pyarrow httpx websocket-client
  call :check_packages
  if errorlevel 1 (
    echo [ERROR] Installation did not complete. Nothing started.
    goto :fail
  )
)

if defined CHECK_ONLY (
  echo.
  echo [OK] Environment check passed. Run without --check to start.
  set "CODE=0"
  goto :finish
)

call :release_port
if errorlevel 1 goto :fail

echo.
echo [OK] Starting server at %URL%
echo      Press Ctrl+C or close this window to stop.
echo.
if defined OPEN_BROWSER (
  start "" /b powershell -NoProfile -Command "Start-Sleep -Seconds 5; Start-Process '%URL%'"
)

%PY% -m web.server
set "CODE=%ERRORLEVEL%"

echo.
echo Server stopped, exit code %CODE%.
if not "%CODE%"=="0" echo [ERROR] The server exited with an error. Read the log above.
goto :finish

:finish
echo.
if defined NO_PAUSE goto :finish_done
echo Press any key to close this window...
pause >nul
:finish_done
exit /b %CODE%

rem ---------------------------------------------------------------

:usage
echo Usage: start_trader.bat [--check] [--no-browser] [--no-pause] [--help]
echo.
echo   --check       only test Python and packages, do not start
echo   --no-browser  start the server without opening a browser
echo   --no-pause    do not wait for a key when this script ends
echo   --help        show this message
exit /b 0

:sanity_check
if not exist "web\server.py" (
  echo [ERROR] web\server.py not found in %PROJECT%
  echo         Run this file from the project folder.
  exit /b 1
)
if not exist "sim\config.py" (
  echo [ERROR] sim\config.py not found in %PROJECT%
  exit /b 1
)
exit /b 0

:find_python
set "PY="
call :probe_command "py -3"
call :probe_command "python"
call :probe_command "python3"
for %%D in (313 312 311 310) do call :probe_path "%LOCALAPPDATA%\Programs\Python\Python%%D\python.exe"
for %%D in (313 312 311 310) do call :probe_path "C:\Program Files\Python%%D\python.exe"
for %%D in (313 312 311 310) do call :probe_path "C:\Python%%D\python.exe"
call :probe_path "%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe"
call :probe_path "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe"
exit /b 0

:probe_command
if defined PY exit /b 0
%~1 -c "import sys" >nul 2>&1
if errorlevel 1 exit /b 0
set "PY=%~1"
exit /b 0

:probe_path
if defined PY exit /b 0
if not exist "%~1" exit /b 0
"%~1" -c "import sys" >nul 2>&1
if errorlevel 1 exit /b 0
set "PY="%~1""
exit /b 0

:check_packages
set "MISSING="
%PY% -c "import fastapi" >nul 2>&1 || set "MISSING=fastapi"
%PY% -c "import uvicorn" >nul 2>&1 || set "MISSING=%MISSING% uvicorn"
%PY% -c "import pandas" >nul 2>&1 || set "MISSING=%MISSING% pandas"
%PY% -c "import numpy" >nul 2>&1 || set "MISSING=%MISSING% numpy"
%PY% -c "import pyarrow" >nul 2>&1 || set "MISSING=%MISSING% pyarrow"
%PY% -c "import httpx" >nul 2>&1 || set "MISSING=%MISSING% httpx"
%PY% -c "from websocket import create_connection" >nul 2>&1 || set "MISSING=%MISSING% websocket-client"
if defined MISSING (
  echo [WARN] Missing packages:%MISSING%
  exit /b 1
)
echo [OK] Required packages are installed.
%PY% -c "import importlib.util as u;print('     MetaTrader5:', 'yes' if u.find_spec('MetaTrader5') else 'optional (pip install MetaTrader5)')"
exit /b 0

:release_port
rem Only replace the local Python service launched with -m web.server.
powershell.exe -NoProfile -NonInteractive -Command ^
  "$ErrorActionPreference='Stop';" ^
  "function Listeners { Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -eq 8777 -and $_.LocalAddress -in @('127.0.0.1','0.0.0.0','::') } };" ^
  "try { foreach ($id in (Listeners | Select-Object -ExpandProperty OwningProcess -Unique)) {" ^
  "$proc=Get-Process -Id $id; $info=Get-CimInstance Win32_Process -Filter ('ProcessId='+$id);" ^
  "if ($info.Name -notmatch '^python(?:3(?:\.\d+)?)?\.exe$' -or $info.CommandLine -notmatch '\s-m\s+web\.server\s*$') { throw ('Port 8777 belongs to another application. PID: '+$id) };" ^
  "Write-Host ('[INFO] Stopping previous Trader server, PID '+$id); Stop-Process -InputObject $proc -Force;" ^
  "if (-not $proc.WaitForExit(10000)) { throw 'Server did not stop in time.' } };" ^
  "if (Listeners) { throw 'Port 8777 is still busy.' }; Write-Host '[OK] Port 8777 is free.'; exit 0" ^
  "} catch { Write-Host ('[ERROR] '+$_.Exception.Message); exit 1 }"
exit /b %ERRORLEVEL%

:no_python
echo [ERROR] Python 3.10+ was not found.
echo.
echo   Fix one of these and run this file again:
echo     1. Install Python from https://www.python.org/downloads/
echo        and tick "Add python.exe to PATH" during setup.
echo     2. Or install the py launcher: py -3 --version
echo     3. Or set PYTHON_HOME and add its folder to PATH.
echo.
echo   Direct paths already tried:
echo     %%LOCALAPPDATA%%\Programs\Python\Python313\python.exe
echo     C:\Program Files\Python313\python.exe
echo     C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe
goto :fail

:fail
echo.
set "CODE=1"
goto :finish
