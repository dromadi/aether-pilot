#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [[ ! -x ".venv/bin/python" ]]; then
  echo "[Aether Pilot] First-time setup: creating virtual environment..."
  python3 -m venv .venv
  echo "[Aether Pilot] Installing dependencies..."
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q .
fi

exec .venv/bin/python -m aether_pilot "$@"
