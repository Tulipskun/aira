#!/usr/bin/env bash
# Single entry point for running and deploying Aira on this machine.
#
#   scripts/aira.sh status            show commit, process, health, recent errors
#   scripts/aira.sh start             start detached (no-op when already running)
#   scripts/aira.sh stop              graceful stop, force kill after the drain window
#   scripts/aira.sh restart           stop + start
#   scripts/aira.sh deploy [--force]  pull origin/main, run the tests, restart, verify
#   scripts/aira.sh keycheck          say whether the Gemini key comes from the
#                                     environment or from .aira/settings.json (no values)
#
# Deploy aborts before touching the running bot when the pull or the test suite fails.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The log lives beside the checkout, not in root's home: the bot runs as an unprivileged
# container user here, and a hardcoded /root path made stop/start unable to even read it.
LOG="${AIRA_LOG:-$APP_DIR/../aira-live.log}"
BRANCH="${AIRA_BRANCH:-main}"
HEALTH_URL="http://127.0.0.1:8091/health"
PATTERN='^\.venv/bin/python( -u)? main\.py$'
# Anything else that is still running main.py is a stray from an older start.
STRAY='main\.py$'
OFFSET_FILE="$LOG.offset"
DRAIN_SECONDS="${AIRA_DRAIN_SECONDS:-60}"
# Optional: a file outside the repository that exports the keys for this process only.
# Nothing is written there by this script; it only reads it when it exists.
ENV_FILE="${AIRA_ENV_FILE:-$HOME/.aira.env}"

cd "$APP_DIR"

app_pid() { pgrep -f "$PATTERN" | head -1 || true; }

running() { [ -n "$(app_pid)" ]; }

stray_pids() {
  local keep
  keep="$(app_pid)"
  pgrep -f "$STRAY" | while read -r pid; do
    [ "$pid" = "$keep" ] && continue
    echo "$pid"
  done
}

kill_strays() {
  local pids
  pids="$(stray_pids)"
  [ -z "$pids" ] && return 0
  echo "stopping stray bot processes: $(echo $pids)"
  # shellcheck disable=SC2086
  kill -TERM $pids 2>/dev/null || true
  sleep 3
  pids="$(stray_pids)"
  if [ -n "$pids" ]; then
    # shellcheck disable=SC2086
    kill -9 $pids 2>/dev/null || true
    sleep 1
  fi
  pids="$(stray_pids)"
  if [ -n "$pids" ]; then
    echo "REFUSING to start while stray processes remain: $(echo $pids)" >&2
    return 1
  fi
}

load_env_file() {
  [ -f "$ENV_FILE" ] || return 0
  local mode
  mode="$(stat -c '%a' "$ENV_FILE" 2>/dev/null || echo '')"
  case "$mode" in
    600|400) ;;
    *) echo "warning: $ENV_FILE is $mode; secrets should be 600" >&2 ;;
  esac
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
}

start() {
  local pid
  kill_strays || return 1
  load_env_file
  pid="$(app_pid)"
  if [ -n "$pid" ]; then
    echo "already running (pid $pid)"
    return 0
  fi
  wc -l < "$LOG" > "$OFFSET_FILE" 2>/dev/null || echo 0 > "$OFFSET_FILE"
  setsid nohup .venv/bin/python -u main.py >> "$LOG" 2>&1 < /dev/null &
  sleep 2
  pid="$(app_pid)"
  if [ -z "$pid" ]; then
    echo "FAILED to start; last log lines:" >&2
    tail -15 "$LOG" >&2
    return 1
  fi
  echo "started (pid $pid) log=$LOG"
}

stop() {
  local pid waited=0 pids
  pids="$(pgrep -f "$PATTERN" || true)"
  if [ -z "$pids" ]; then
    echo "not running"
    return 0
  fi
  # shellcheck disable=SC2086
  kill -TERM $pids 2>/dev/null || true
  while pgrep -f "$PATTERN" > /dev/null; do
    if [ "$waited" -ge "$DRAIN_SECONDS" ]; then
      echo "drain exceeded ${DRAIN_SECONDS}s, forcing kill of $(echo $pids)"
      # shellcheck disable=SC2086
      kill -9 $(pgrep -f "$PATTERN") 2>/dev/null || true
      sleep 1
      break
    fi
    sleep 1
    waited=$((waited + 1))
  done
  echo "stopped (waited ${waited}s)"
}

head_commit() { git rev-parse --short HEAD; }

health() {
  curl -sS -m 5 "$HEALTH_URL" 2>/dev/null || true
}

wait_health() {
  local timeout="${1:-30}" deadline=$((SECONDS + ${1:-30}))
  while [ "$SECONDS" -lt "$deadline" ]; do
    case "$(health)" in
      *'"ok": true'*) echo "health ok (${SECONDS}s)"; return 0 ;;
    esac
    sleep 1
  done
  echo "WARNING: health endpoint not ok within ${timeout}s" >&2
  return 1
}

keycheck() {
  local source="file"
  if [ -n "${AIRA_GEMINI_KEYS:-}${AIRA_GEMINI1_KEYS:-}${GEMINI_API_KEY:-}" ]; then
    source="env"
  elif [ -f "$ENV_FILE" ] && grep -qE 'AIRA_GEMINI_KEYS|AIRA_GEMINI1_KEYS|GEMINI_API_KEY' "$ENV_FILE" 2>/dev/null; then
    source="env ($ENV_FILE)"
  fi
  if [ "$source" = "file" ] && ! grep -q "ApiKeys" .aira/settings.json 2>/dev/null; then
    source="missing"
  fi
  echo "gemini key source: $source"
}

status() {
  echo "dir        $APP_DIR"
  printf 'commit     %s (origin/%s %s)\n' "$(head_commit)" "$BRANCH" "$(git rev-parse --short "origin/$BRANCH" 2>/dev/null || echo '?')"
  echo "tree       $(git status --porcelain | wc -l) changed file(s)"
  if running; then
    echo "process    pid $(app_pid) up $(ps -o etime= -p "$(app_pid)" | tr -d ' ')"
  else
    echo "process    not running"
  fi
  if [ -r "$LOG" ]; then
    echo "log        $LOG ($(wc -l < "$LOG") lines)"
  else
    echo "log        $LOG (not created yet)"
  fi
  echo "$(keycheck)"
  local payload
  payload="$(health)"
  if [ -n "$payload" ]; then
    echo "health     $(printf '%s' "$payload" | sed -E 's/.*"ok": ?([a-z]+).*"gatewayReady": ?([a-z]+).*/ok=\1 gateway=\2/')"
  else
    echo "health     no response from $HEALTH_URL"
  fi
  local offset errors
  offset="$(cat "$OFFSET_FILE" 2>/dev/null || echo 0)"
  errors="$(tail -n +$((offset + 1)) "$LOG" 2>/dev/null | grep -c ERROR || true)"
  echo "errors     $errors since this run started"
}

deploy() {
  local force="${1:-}"
  echo "== pull =="
  git fetch --quiet origin "$BRANCH"
  local before after
  before="$(head_commit)"
  if ! git pull --ff-only --quiet origin "$BRANCH"; then
    echo "pull failed; nothing was restarted" >&2
    return 1
  fi
  after="$(head_commit)"
  echo "$before -> $after"

  echo "== tests =="
  load_env_file
  if ! .venv/bin/python -m unittest discover -s tests 2>&1 | tail -3; then
    echo "tests failed; the running bot is untouched" >&2
    return 1
  fi

  if [ "$before" = "$after" ] && running && [ "$force" != "--force" ]; then
    echo "== nothing new to deploy; bot left running (use --force to restart) =="
    status
    return 0
  fi

  echo "== restart =="
  stop
  start

  echo "== verify =="
  if ! running; then
    echo "FAILED: process is not running after deploy" >&2
    tail -20 "$LOG" >&2
    return 1
  fi
  wait_health 30 || true
  status
}

case "${1:-status}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start; wait_health 30 || true; status ;;
  deploy) deploy "${2:-}" ;;
  status) status ;;
  keycheck) keycheck ;;
  *)
    echo "usage: $0 {status|start|stop|restart|deploy [--force]|keycheck}" >&2
    exit 2
    ;;
esac
