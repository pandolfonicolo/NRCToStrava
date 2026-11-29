#!/bin/bash
set -eu
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then
  printf 'Install Python 3.9 or later, then open this launcher again.\n'
  exit 1
fi
exec python3 -B start.py
