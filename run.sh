#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Prefer the project venv: Pillow/pillow-heif (requirements.txt) are installed
# there, not in the system Python (which made every thumbnail/HEIC task fail).
if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    PYTHON="$SCRIPT_DIR/.venv/bin/python"
else
    PYTHON=/usr/bin/python3
fi

exec "$PYTHON" "$SCRIPT_DIR/backend.py" "$@"
