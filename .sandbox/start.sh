#!/usr/bin/env bash
# The sandbox runs this file when the server starts.
#
# It is a supervisor, not a launcher: the bot runs detached so a deploy can restart it
# without killing this script, and the loop here brings it back if it ever goes away.
# It starts the bot directly rather than going through scripts/aira.sh, so the startup
# path is this file and the process it guards — nothing else in between.
set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
export AIRA_LOG="${AIRA_LOG:-$HOME/aira-live.log}"
PATTERN='^\.venv/bin/python( -u)? main\.py$'
ENV_FILE="${AIRA_ENV_FILE:-$HOME/.aira.env}"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

trap 'exit 0' TERM INT

while true; do
  if ! pgrep -f "$PATTERN" >/dev/null 2>&1; then
    setsid nohup .venv/bin/python -u main.py >> "$AIRA_LOG" 2>&1 < /dev/null &
  fi
  sleep 30
done
