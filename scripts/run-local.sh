#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ ! -x .venv/bin/uvicorn ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
fi
python3 scripts/setup.py
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765 --no-access-log
