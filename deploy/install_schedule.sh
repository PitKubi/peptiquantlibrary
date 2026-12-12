#!/bin/bash
# Installs the nightly library update in the crontab of the user running
# this script. The schedule lives here, in the repo, and every deploy
# re-applies it, so changing what runs at night is a commit, not a root
# session on the server. Only the line carrying the pql-sync marker is
# replaced: the same crontab holds other entries.
set -e
set -o pipefail

APP_DIR="$1"
ENV_FILE="${2:-/etc/peptiquantlibrary/env}"
if [ -z "$APP_DIR" ]; then
  echo "usage: install_schedule.sh APP_DIR [ENV_FILE]" >&2
  exit 2
fi

SCHEDULE_LINE="15 4 * * * cd $APP_DIR && set -a && . $ENV_FILE && set +a && .venv/bin/python manage.py refresh_library >> logs/sync.log 2>&1  # pql-sync"
( crontab -l 2>/dev/null | grep -v pql-sync || true; echo "$SCHEDULE_LINE" ) | crontab -
echo "schedule installed: $SCHEDULE_LINE"
