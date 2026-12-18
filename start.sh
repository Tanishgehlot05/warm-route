#!/usr/bin/env bash
# Rain Basera: run locally on Mac or Linux. First run installs what it needs (about 1 minute).
set -e
cd "$(dirname "$0")"
PY=$(command -v python3 || command -v python || true)
if [ -z "$PY" ]; then
  echo "Python 3.10 or newer is needed: https://www.python.org/downloads/"; exit 1
fi
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Python 3.10 or newer is needed (found $("$PY" --version))."; exit 1
fi
if [ ! -x .venv/bin/python ]; then
  echo "Creating a private Python environment in .venv ..."
  rm -rf .venv
  "$PY" -m venv .venv
fi
# Install (or repair) the packages whenever any of them is missing.
if ! .venv/bin/python -c "import moto, boto3, bs4, requests" 2>/dev/null; then
  echo "Installing packages, about a minute. Please wait..."
  .venv/bin/python -m pip install --disable-pip-version-check -r local/requirements.txt
fi
exec .venv/bin/python local/devserver.py --open "$@"
