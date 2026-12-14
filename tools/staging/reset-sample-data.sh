#!/bin/bash
# DEV ONLY (D27): throw away the staging sample data and start again with fresh history.
# Run on homelab-1:  cd /opt/stacks/weatherpi && ./reset-sample-data.sh
set -euo pipefail
cd "$(dirname "$0")"
docker compose down
rm -rf ./data/var ./data/run
docker compose up -d
echo "Sample data reset. New history is seeded on start: http://weatherpi.home"
