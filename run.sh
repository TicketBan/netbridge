#!/bin/sh
# Runs NetBridge from source on Linux or macOS.
cd "$(dirname "$0")" || exit 1
if [ ! -x .venv/bin/python ]; then
  echo "NetBridge: preparing the environment (first run only)..."
  python3 -m venv --system-site-packages .venv && .venv/bin/pip install -q -r requirements.txt || exit 1
fi
exec .venv/bin/python app.py "$@"
