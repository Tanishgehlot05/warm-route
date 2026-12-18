#!/usr/bin/env bash
# WarmRoute: run locally on Mac or Linux. Needs only Python 3.10 or newer.
set -e
cd "$(dirname "$0")"
PY=$(command -v python3 || command -v python || true)
if [ -z "$PY" ] || ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Python 3.10 or newer is needed: https://www.python.org/downloads/"; exit 1
fi
exec "$PY" run.py --open "$@"
