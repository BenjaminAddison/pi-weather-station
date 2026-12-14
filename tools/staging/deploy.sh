#!/bin/bash
# DEV ONLY (D27): copy the current dashboard code to the staging stack on the homelab and
# rebuild it. Run from the repo (Git Bash on the PC):
#
#   STAGING_HOST=main@homelab-1 tools/staging/deploy.sh
#
# Needs the stack to exist first (once, on homelab-1):  sudo new-stack weatherpi
# Copies only what the image needs: pi/weatherpi, tools/sample-dashboard.py, tools/staging/.
# The sample data in ./data is kept; reset it with ./reset-sample-data.sh on the host.
set -euo pipefail
HOST="${STAGING_HOST:-main@homelab-1}"
STACK=/opt/stacks/weatherpi
cd "$(dirname "$0")/../.."

ssh "$HOST" "test -d $STACK && test -w $STACK" || {
    echo "No writable $STACK on $HOST. Run 'sudo new-stack weatherpi' there first," >&2
    echo "then log in again so 'main' is in the new group." >&2
    exit 1
}

tar --exclude=__pycache__ -czf - pi/weatherpi tools/sample-dashboard.py tools/staging \
  | ssh "$HOST" "set -e; cd $STACK
      rm -rf src.new && mkdir src.new && tar -xzmf - -C src.new
      rm -rf src && mv src.new src
      cp src/tools/staging/docker-compose.yml docker-compose.yml
      install -m 775 src/tools/staging/reset-sample-data.sh reset-sample-data.sh
      install -d -m 2770 data   # the stack group writes here (setgid keeps the group)
      docker compose config >/dev/null
      docker compose up -d --build
      docker compose ps"
echo "Staging: http://weatherpi.home"
