#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8005}"
SERVER_IP="${SERVER_IP:-192.168.5.99}"

echo "========================================================"
echo "  Radiotherapy Patient Scheduler — LAN Server Setup & Start"
echo "========================================================"

if [ ! -x ".venv/bin/python" ]; then
    echo "[1/4] Creating Python virtual environment..."
    python3 -m venv .venv
    echo "[2/4] Installing Python dependencies..."
    .venv/bin/python -m pip install --upgrade pip
    .venv/bin/python -m pip install -r requirements.txt
else
    echo "[1/4] Using existing .venv..."
fi

echo "[3/4] Running migrations, collecting static files, and checking config..."
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py collectstatic --noinput
.venv/bin/python manage.py check

echo "[4/4] Starting Waitress on http://0.0.0.0:$PORT (LAN: http://$SERVER_IP:$PORT)..."
exec .venv/bin/python -m waitress --host=0.0.0.0 --port="$PORT" --threads=16 --connection-limit=1000 config.wsgi:application
