#!/bin/bash
# Run the test suite for the YouTube Downloader Web Service
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-.venv/bin/python}
[ -x "$PY" ] || PY=python3

echo "Installing test dependencies..."
"$PY" -m pip install -q -r requirements-dev.txt

echo "Running pytest..."
"$PY" -m pytest -v --cov=src --cov-report=term "$@"
