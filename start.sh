#!/usr/bin/env bash
# Deeply free AI API - one-shot setup and launch.
# Creates .env (from .env.example), data/, and .venv, installs requirements.txt
# when a dependency is missing, then runs the proxy with `python -m src.main`.
set -euo pipefail

cd "$(dirname "$0")"

echo "==> Deeply free AI API"

# --- Pick a working Python 3.11+ interpreter (a PATH stub is not enough) ------
PYTHON_BIN=""
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    PYTHON_BIN="$candidate"
    break
  fi
done
if [ -z "$PYTHON_BIN" ]; then
  echo "[ERROR] Python 3.11+ was not found on PATH. Install it and rerun this script."
  exit 1
fi
echo "[OK] Using $("$PYTHON_BIN" -V 2>&1) ($(command -v "$PYTHON_BIN"))"

# --- Local configuration ------------------------------------------------------
if [ ! -f ".env" ]; then
  if [ -f ".env.example" ]; then
    cp ".env.example" ".env"
    echo "[OK] Created .env from .env.example"
  else
    : > ".env"
    echo "[WARN] .env.example not found; created an empty .env (built-in defaults apply)."
  fi
else
  echo "[OK] .env exists"
fi

if [ ! -d "data" ]; then
  mkdir -p "data"
  echo "[OK] Created data/ directory"
else
  echo "[OK] data/ exists"
fi

# --- Virtual environment ------------------------------------------------------
venv_python() {
  if [ -x ".venv/bin/python" ]; then
    printf '%s' ".venv/bin/python"
  elif [ -x ".venv/Scripts/python.exe" ]; then
    printf '%s' ".venv/Scripts/python.exe"
  fi
}

VIRTUAL_PY="$(venv_python)"
if [ -z "$VIRTUAL_PY" ]; then
  if [ -d ".venv" ]; then
    echo "[WARN] .venv is incomplete; recreating it"
    rm -rf ".venv"
  fi
  echo "[..] Creating virtual environment in .venv"
  "$PYTHON_BIN" -m venv .venv
  VIRTUAL_PY="$(venv_python)"
  if [ -z "$VIRTUAL_PY" ]; then
    echo "[ERROR] Failed to create .venv (on Debian/Ubuntu install python3-venv)."
    exit 1
  fi
  echo "[OK] Created .venv"
else
  echo "[OK] .venv exists"
fi

if ! "$VIRTUAL_PY" -m pip --version >/dev/null 2>&1; then
  echo "[..] Bootstrapping pip"
  "$VIRTUAL_PY" -m ensurepip --upgrade
fi

# --- Dependencies -------------------------------------------------------------
# Install when the venv has no record of this requirements.txt, or the file changed.
# The old `import flask, httpx, dotenv, waitress` probe could not see a dependency
# added later, and it hardcoded the import names (python-dotenv imports as `dotenv`).
if [ ! -f "requirements.txt" ]; then
  echo "[ERROR] requirements.txt is missing; re-download the project."
  exit 1
fi
DEPS_STAMP=".venv/.requirements.stamp"
REQ_STAMP="$(cksum < requirements.txt | awk '{print $1 "-" $2}')"
if [ ! -f "$DEPS_STAMP" ] || [ "$(cat "$DEPS_STAMP")" != "$REQ_STAMP" ]; then
  echo "[..] Installing dependencies"
  "$VIRTUAL_PY" -m pip install --upgrade pip
  "$VIRTUAL_PY" -m pip install -r requirements.txt
  printf '%s\n' "$REQ_STAMP" > "$DEPS_STAMP"
  echo "[OK] Dependencies installed"
else
  echo "[OK] Dependencies present"
fi

# --- Run ----------------------------------------------------------------------
echo "==> Starting proxy"
exec "$VIRTUAL_PY" -m src.main
