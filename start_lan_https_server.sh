#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

export WAITRESS_PORT="${WAITRESS_PORT:-18005}"
export HTTPS_PORT="${HTTPS_PORT:-443}"
export SERVER_IP="${SERVER_IP:-192.168.5.99}"
export URL_PREFIX="${URL_PREFIX:-/scheduler}"
export USE_HTTPS=1
export DJANGO_DEBUG="${DJANGO_DEBUG:-0}"

echo "========================================================"
echo "  Radiotherapy Patient Scheduler — LAN HTTPS Server"
echo "========================================================"

if ! command -v caddy >/dev/null 2>&1; then
    echo "ERROR: Caddy is not installed."
    echo "Install it first (e.g. 'sudo apt install caddy' or from https://caddyserver.com/download)."
    exit 1
fi

PY_BIN=".venv/bin/python"
if [ ! -x "$PY_BIN" ] && [ -x "venv/bin/python" ]; then
    PY_BIN="venv/bin/python"
elif [ ! -x "$PY_BIN" ]; then
    echo "[1/4] Creating Python virtual environment..."
    python3 -m venv .venv
    "$PY_BIN" -m pip install --upgrade pip
    "$PY_BIN" -m pip install -r requirements.txt
fi

echo "[2/4] Running migrations, collecting static files, and checking config..."
"$PY_BIN" manage.py migrate --noinput
"$PY_BIN" manage.py collectstatic --noinput
"$PY_BIN" manage.py check

echo "[3/4] Starting Waitress backend on 127.0.0.1:$WAITRESS_PORT..."
"$PY_BIN" -m waitress --host=127.0.0.1 --port="$WAITRESS_PORT" --threads=16 --connection-limit=1000 config.wsgi:application &
WAITRESS_PID=$!
trap 'kill $WAITRESS_PID 2>/dev/null || true' EXIT INT TERM

echo "[4/4] Starting Caddy HTTPS proxy at https://$SERVER_IP$URL_PREFIX/ (port $HTTPS_PORT) ..."
caddy run --config Caddyfile
