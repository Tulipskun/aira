#!/usr/bin/env bash
# The sandbox runs this file when the server starts.
#
# It is a supervisor, not a launcher: the bot runs detached so a deploy can restart it
# without killing this script, and the loop here brings it back if it ever goes away.
# It starts usque (the proxy the bot uses to reach Discord) and the bot directly.
set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
export AIRA_LOG="${AIRA_LOG:-$HOME/aira-live.log}"
PATTERN='^\.venv/bin/python( -u)? main\.py$'
ENV_FILE="${AIRA_ENV_FILE:-$HOME/.aira.env}"
USQUE_KEEPALIVE="/root/usque-keepalive.sh"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

trap "exit 0" TERM INT

while true; do
  # usque provides the local HTTP proxy (127.0.0.1:18081) that .aira.env points at.
  if [ -x "$USQUE_KEEPALIVE" ] && ! pgrep -f "$USQUE_KEEPALIVE" >/dev/null 2>&1; then
    setsid nohup "$USQUE_KEEPALIVE" >> /root/usque-keepalive.log 2>&1 < /dev/null &
  fi

  if ! pgrep -f "$PATTERN" >/dev/null 2>&1; then
    setsid nohup .venv/bin/python -u main.py >> "$AIRA_LOG" 2>&1 < /dev/null &
  fi
  sleep 30
done
