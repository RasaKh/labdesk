#!/bin/sh
# Smoke check for labdesk.
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

if [ -n "${LABDESK_PYTHON:-}" ] && [ -x "${LABDESK_PYTHON}" ]; then
    PYTHON_BIN="${LABDESK_PYTHON}"
elif [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
elif [ -x "/home/ubuntu/Portfolio/labforge/.venv/bin/python" ]; then
    PYTHON_BIN="/home/ubuntu/Portfolio/labforge/.venv/bin/python"
else
    PYTHON_BIN="$(command -v python3)"
fi

TMP_XDG="$(mktemp -d)"
trap 'rm -rf "$TMP_XDG"' EXIT

XDG_CONFIG_HOME="$TMP_XDG" "$PYTHON_BIN" -m unittest discover -s tests
