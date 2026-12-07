#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT"
git pull --ff-only
cd "$HERE"
docker compose --env-file .env -f docker-compose.yml up -d
if command -v powershell.exe >/dev/null 2>&1; then
  powershell.exe -NoProfile -Command "Restart-Service -Name 'HamzzyFX-MT5Bridge' -ErrorAction Stop"
elif command -v systemctl >/dev/null 2>&1; then
  sudo systemctl restart hamzzyfx-vps-bridge.service
else
  echo "Restart the native Python MT5 bridge service manually."
fi
