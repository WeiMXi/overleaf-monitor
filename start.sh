#!/bin/sh
set -eu
cd "$(dirname "$0")"
mkdir -p "${OVERLEAF_DATA_DIR:-data}"
export DASHBOARD_UID="${DASHBOARD_UID:-$(id -u)}"
export DASHBOARD_GID="${DASHBOARD_GID:-$(id -g)}"
if [ -f overleaf-monitor-linux-amd64.tar.gz ]; then
    docker load -i overleaf-monitor-linux-amd64.tar.gz
else
    docker compose build dashboard
fi
docker compose up -d --no-build --wait
echo "http://127.0.0.1:${DASHBOARD_PORT:-8766}/setup"
