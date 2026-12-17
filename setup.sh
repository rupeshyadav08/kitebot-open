#!/usr/bin/env bash
# One-time setup on macOS/Linux. Run from the kitebot folder.
set -e
PY=""
for p in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v $p >/dev/null && $p -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then PY=$p; break; fi
done
[ -n "$PY" ] || { echo "Python 3.10 or newer is needed: https://www.python.org/downloads/"; exit 1; }
$PY -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
[ -f .env ] || cp .env.example .env
python -m pytest -q
python -m kitebot universe --refresh || echo "Could not download the Nifty 100 list; the bundled list will be used"
echo "Setup done. Add ANTHROPIC_API_KEY to .env if you want claude_picks (never share it)."
