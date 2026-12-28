@echo off
setlocal
cd /d "%~dp0"

set WAITRESS_PORT=18005
set HTTPS_PORT=443
set SERVER_IP=192.168.5.99
set URL_PREFIX=/scheduler
set USE_HTTPS=1
set DJANGO_DEBUG=0

title Radiotherapy Patient Scheduler LAN HTTPS Server (%SERVER_IP%:%HTTPS_PORT%)

echo ========================================================
echo   Radiotherapy Patient Scheduler - LAN HTTPS Server
echo ========================================================

set CADDY_BIN=
if exist ".\caddy.exe" set CADDY_BIN=.\caddy.exe
if "%CADDY_BIN%"=="" (
    where caddy >nul 2>&1
    if not errorlevel 1 set CADDY_BIN=caddy
)

if "%CADDY_BIN%"=="" (
    echo.
    echo ERROR: Caddy web server was not found on this computer.
    echo Install Caddy once using Windows Package Manager:
    echo     winget install CaddyServer.Caddy
    echo OR download caddy.exe into this folder from https://caddyserver.com/download
    echo.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    if exist "venv\Scripts\python.exe" (
        set PY_BIN=venv\Scripts\python.exe
    ) else (
        echo [1/4] Creating Python virtual environment...
        py -m venv .venv
        if errorlevel 1 (
            echo ERROR: Failed to create .venv.
            pause
            exit /b 1
        )
        set PY_BIN=.venv\Scripts\python.exe
        "%PY_BIN%" -m pip install --upgrade pip
        "%PY_BIN%" -m pip install -r requirements.txt
    )
) else (
    set PY_BIN=.venv\Scripts\python.exe
)

echo [2/4] Running migrations, collecting static files, and checking config...
"%PY_BIN%" manage.py migrate --noinput
"%PY_BIN%" manage.py collectstatic --noinput
"%PY_BIN%" manage.py check
if errorlevel 1 (
    echo ERROR: Django system check failed.
    pause
    exit /b 1
)

echo [3/4] Stopping any old Waitress/Caddy processes and starting fresh Waitress backend on 127.0.0.1:%WAITRESS_PORT%...
powershell -NoProfile -Command "foreach ($p in @(%WAITRESS_PORT%, %HTTPS_PORT%)) { Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue } }"
timeout /t 1 /nobreak >nul
start "EBRT Scheduler Waitress Backend" /MIN "%PY_BIN%" -m waitress --host=127.0.0.1 --port=%WAITRESS_PORT% --threads=16 --connection-limit=1000 config.wsgi:application

echo [4/4] Starting Caddy HTTPS proxy at https://%SERVER_IP%%URL_PREFIX%/ (port %HTTPS_PORT%) ...
echo Ensure TCP port %HTTPS_PORT% is allowed in Windows Firewall.
echo Press Ctrl+C to stop Caddy (also close the Waitress backend window when stopping).
echo.
"%CADDY_BIN%" run --config Caddyfile
pause
