#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$PROJECT_DIR"
export PATH="$HOME/.local/bin:$PATH"
if [[ "$PROJECT_DIR" == *' '* || "$PROJECT_DIR" == *'%'* ]]; then
  echo 'Use a project path without spaces or percent signs for the system service.' >&2
  exit 1
fi
if [[ ! -f keys.txt ]]; then echo 'Missing keys.txt' >&2; exit 1; fi
if ! command -v uv >/dev/null 2>&1; then curl -LsSf https://astral.sh/uv/install.sh | sh; fi
uv sync --frozen
.venv/bin/python -m pytest -q
mkdir -p data
chmod 700 data
chmod 600 keys.txt
RUN_USER="$(id -un)"
.venv/bin/python scripts/install_service.py "$PROJECT_DIR" "$RUN_USER"
if [[ "$EUID" -eq 0 ]]; then
  install -m 644 data/eth-hourly.service /etc/systemd/system/eth-hourly.service
  systemctl daemon-reload
  systemctl enable --now eth-hourly
  systemctl --no-pager --full status eth-hourly
else
  sudo install -m 644 data/eth-hourly.service /etc/systemd/system/eth-hourly.service
  sudo systemctl daemon-reload
  sudo systemctl enable --now eth-hourly
  sudo systemctl --no-pager --full status eth-hourly
fi
echo 'Paper engine installed. Dashboard token: data/dashboard.token'
