#!/bin/bash
# Resolve the repo directory from this script's location, so it works
# no matter where the repo lives.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
URL="http://localhost:5173"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

fail() { echo ""; echo "Could not start: $1"; exit 1; }
port_busy() { lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }

# Already running? Just show it, instead of starting a competing copy.
if curl -s -m 3 http://127.0.0.1:8000/api/auth/status | grep -q auth_enabled && curl -s -m 3 -o /dev/null "$URL"; then
  echo "Personal CFO is already running. Opening it."
  open "$URL"
  exit 0
fi
port_busy 8000 && fail "something else is using port 8000. Close other Personal CFO windows and try again."
port_busy 5173 && fail "something else is using port 5173. Close other Personal CFO windows and try again."

# Python: requirements.txt needs 3.11 or newer.
cd "$SCRIPT_DIR/backend" || fail "backend folder not found."
new_enough() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; }
if [ -d venv ] && ! new_enough venv/bin/python3; then
  echo "Python environment is too old. Rebuilding it (one time)..."
  mv venv "venv_backup_$(date +%Y%m%d_%H%M%S)" || fail "could not move the old Python environment."
fi
if [ ! -d venv ]; then
  PY_BIN=""
  for p in python3.12 python3.13 python3.11 python3; do
    if command -v "$p" >/dev/null && new_enough "$p"; then PY_BIN="$p"; break; fi
  done
  [ -n "$PY_BIN" ] || fail "Python 3.11 or newer is required. Install it with: brew install python@3.12"
  echo "Setting up Python environment..."
  "$PY_BIN" -m venv venv || fail "could not create the Python environment."
fi
echo "Checking dependencies..."
if ! cmp -s requirements.txt venv/.installed-requirements; then
  venv/bin/python3 -m pip install -q --disable-pip-version-check -r requirements.txt || fail "Python packages did not install."
  cp requirements.txt venv/.installed-requirements
fi

cd "$SCRIPT_DIR/frontend" || fail "frontend folder not found."
command -v npm >/dev/null || fail "Node.js is required. Install it with: brew install node"
if ! cmp -s package-lock.json node_modules/.installed-lock; then
  echo "Installing frontend dependencies..."
  npm ci --silent --no-audit --no-fund || fail "frontend packages did not install."
  cp package-lock.json node_modules/.installed-lock
fi

cleanup() { trap - EXIT; kill $BACKEND_PID $FRONTEND_PID 2>/dev/null; exit "${1:-0}"; }
trap cleanup INT TERM HUP

echo "Starting backend..."
cd "$SCRIPT_DIR/backend"
venv/bin/python3 -m uvicorn main:app --host 127.0.0.1 --port 8000 &
BACKEND_PID=$!
echo "Starting frontend..."
cd "$SCRIPT_DIR/frontend"
node node_modules/vite/bin/vite.js --port 5173 --strictPort &
FRONTEND_PID=$!

for _ in $(seq 60); do
  if curl -s -m 2 http://127.0.0.1:8000/api/auth/status | grep -q auth_enabled && curl -s -m 2 -o /dev/null "$URL"; then READY=1; break; fi
  kill -0 $BACKEND_PID 2>/dev/null && kill -0 $FRONTEND_PID 2>/dev/null || break
  sleep 0.5
done
if [ -z "$READY" ]; then echo "Could not start: see the messages above."; cleanup 1; fi

open "$URL"
echo ""
echo "Personal CFO running at $URL"
echo "Close this window or press Ctrl+C to stop."
wait
