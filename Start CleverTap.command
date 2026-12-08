#!/bin/bash
cd -- "$(dirname -- "$0")" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "Install Python 3.10 or newer from https://www.python.org/downloads/ then reopen this file."
  read -r -p "Press Enter to close..."
  exit 1
fi
exec python3 run_local.py
