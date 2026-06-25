#!/usr/bin/env sh
set -eu

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$ROOT"

if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi

. .venv/bin/activate
pip install -r requirements.txt -r ta-requirements.txt

if [ ! -d "frontend/node_modules" ]; then
  (cd frontend && npm install)
fi

export PYTHONPATH="$ROOT"
export LOG_LEVEL="${LOG_LEVEL:-INFO}"

python -m uvicorn backend.main:app --host 0.0.0.0 --port 8888 --reload &
BACKEND_PID=$!
trap 'kill "$BACKEND_PID" 2>/dev/null || true' EXIT INT TERM

cd frontend
npm run dev -- --host 0.0.0.0
