@echo off
setlocal
cd /d "%~dp0"
set PORT=8005
set SERVER_IP=192.168.5.99

title Radiotherapy Patient Scheduler LAN Server (Waitress - %SERVER_IP%:%PORT%)

echo ========================================================
echo   Radiotherapy Patient Scheduler — LAN Server Setup ^& Start
echo ========================================================

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creating Python virtual environment...
    py -m venv .venv
    if errorlevel 1 (
        echo ERROR: Failed to create .venv. Ensure Python 3.10+ is installed and in PATH.
        pause
        exit /b 1
    )
    echo [2/4] Installing Python dependencies...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo ERROR: Failed to install requirements.
        pause
        exit /b 1
    )
) else (
    echo [1/4] Using existing .venv...
)

".venv\Scripts\python.exe" -c "import waitress, openpyxl, reportlab" >nul 2>&1
if errorlevel 1 (
    echo [2/4] Installing missing waitress / openpyxl / reportlab packages...
    ".venv\Scripts\python.exe" -m pip install waitress openpyxl reportlab
    if errorlevel 1 (
        echo ERROR: Failed to install required packages.
        pause
        exit /b 1
    )
)

echo [3/4] Running migrations, collecting static files, and checking config...
".venv\Scripts\python.exe" manage.py migrate --noinput
".venv\Scripts\python.exe" manage.py collectstatic --noinput
".venv\Scripts\python.exe" manage.py check

echo [4/4] Starting Waitress on http://0.0.0.0:%PORT% (LAN: http://%SERVER_IP%:%PORT%)...
".venv\Scripts\python.exe" -m waitress --host=0.0.0.0 --port=%PORT% --threads=16 --connection-limit=1000 config.wsgi:application
pause
