#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$PROJECT_DIR"
export PATH="$HOME/.local/bin:$PATH"
if [[ ! -f keys.txt ]]; then
  echo 'Place the recovered keys.txt in this project folder.' >&2
  exit 1
fi
if ! command -v uv >/dev/null 2>&1; then
  echo 'Installing the uv Python manager from its official distribution.'
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
uv sync --frozen --no-dev
chmod 600 keys.txt
mkdir -p data
chmod 700 data
.venv/bin/python -c 'from pathlib import Path; from engine.app import dashboard_token; dashboard_token(Path("data"))'
echo 'Dashboard: http://127.0.0.1:8787'
echo 'Your dashboard access token is in data/dashboard.token. Entries are paused on first launch.'
exec .venv/bin/python -m engine.app "$@"
