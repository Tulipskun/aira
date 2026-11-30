#!/usr/bin/env bash
# The sandbox runs this file when the server starts.
#
# It is a supervisor, not a launcher: the bot runs detached so a deploy can restart it
# without killing this script, and the loop here brings it back if it ever goes away.
set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
export AIRA_LOG="${AIRA_LOG:-$HOME/aira-live.log}"
PATTERN='^\.venv/bin/python( -u)? main\.py$'

trap 'exit 0' TERM INT

while true; do
  if ! pgrep -f "$PATTERN" >/dev/null 2>&1; then
    ./scripts/aira.sh start >> "${AIRA_LOG}.sandbox" 2>&1 || true
  fi
  sleep 30
done
