#!/usr/bin/env bash
# Open Bot server control. Runs the server in the background so your shell stays free.
#   ./run.sh start | stop | restart | status | logs
set -euo pipefail
trap 'echo "run.sh: unexpected error on line $LINENO" >&2' ERR

cd "$(dirname "$0")"
PORT="${OPENBOT_PORT:-8765}"
TLS_PORT="${OPENBOT_TLS_PORT:-8743}"
# 127.0.0.1 = this Mac only (default). 0.0.0.0 = reachable from your Wi-Fi (the iPhone app); remote
# clients then need the access token in data/access_token.
HOST="${OPENBOT_HOST:-127.0.0.1}"
DATA="${OPENBOT_DATA:-data}"
PIDFILE="$DATA/server.pid"
LOG="$DATA/server.log"
URL="http://127.0.0.1:$PORT"

mkdir -p "$DATA"

pid_alive() { [[ -n "${1:-}" ]] && kill -0 "$1" 2>/dev/null; }

# The PID of an Open Bot server listening on our port, from the pidfile or (if that's stale or
# missing, e.g. it was started by hand) by asking who owns the port.
server_pid() {
  local pid=""
  [[ -f "$PIDFILE" ]] && pid="$(cat "$PIDFILE")"
  if pid_alive "$pid"; then echo "$pid"; return; fi
  for p in $(lsof -ti "TCP:$PORT" -sTCP:LISTEN 2>/dev/null || true); do
    if ps -o command= -p "$p" | grep -qE "openbot\.serve|shadowbot\.server"; then echo "$p"; return; fi
  done
}

# lsof exits non-zero when nothing listens; that's the normal case, not an error.
port_owner() { lsof -ti "TCP:$PORT" -sTCP:LISTEN 2>/dev/null | head -1 || true; }

health() { curl -s --max-time 2 "$URL/api/health" 2>/dev/null || true; }

start() {
  local pid; pid="$(server_pid)"
  if [[ -n "$pid" ]]; then
    echo "Already running (pid $pid) at $URL"; return 0
  fi
  local other; other="$(port_owner)"
  if [[ -n "$other" ]]; then
    echo "Port $PORT is used by another program (pid $other: $(ps -o command= -p "$other"))." >&2
    echo "Stop it, or start Open Bot on another port: OPENBOT_PORT=8770 ./run.sh start" >&2
    return 1
  fi
  echo "--- $(date '+%Y-%m-%d %H:%M:%S') starting ---" >> "$LOG"
  # HTTP on 127.0.0.1:$PORT; with a LAN host, also HTTPS on $HOST:$TLS_PORT (see openbot/serve.py).
  OPENBOT_HOST="$HOST" OPENBOT_PORT="$PORT" OPENBOT_TLS_PORT="$TLS_PORT" nohup .venv/bin/python -m openbot.serve >> "$LOG" 2>&1 &
  echo $! > "$PIDFILE"
  for _ in $(seq 1 40); do
    if [[ -n "$(health)" ]]; then
      echo "Open Bot running (pid $(cat "$PIDFILE")) at $URL"
      if [[ "$HOST" != "127.0.0.1" ]]; then echo "Reachable on your network over HTTPS at port $TLS_PORT (host $HOST). Remote apps need the access token."; fi
      echo "Logs: ./run.sh logs"
      return 0
    fi
    if ! pid_alive "$(cat "$PIDFILE")"; then break; fi
    sleep 0.25
  done
  echo "Server didn't come up. Last log lines:" >&2
  tail -n 20 "$LOG" >&2
  rm -f "$PIDFILE"
  return 1
}

stop() {
  local pid; pid="$(server_pid)"
  if [[ -z "$pid" ]]; then
    echo "Not running."; rm -f "$PIDFILE"; return 0
  fi
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 40); do
    pid_alive "$pid" || break
    sleep 0.25
  done
  if pid_alive "$pid"; then kill -9 "$pid" 2>/dev/null || true; fi
  rm -f "$PIDFILE"
  echo "Stopped (pid $pid)."
}

status() {
  local pid; pid="$(server_pid)"
  if [[ -n "$pid" ]]; then
    echo "Running (pid $pid) at $URL"
    local h; h="$(health)"
    [[ -n "$h" ]] && echo "Health: $h" || echo "Health: not responding yet"
  else
    echo "Not running. Start it with: ./run.sh start"
  fi
}

# `|| exit` marks these failures as expected (already explained), so the ERR trap stays quiet.
case "${1:-status}" in
  start) start || exit 1 ;;
  stop) stop || exit 1 ;;
  restart) { stop && start; } || exit 1 ;;
  status) status ;;
  logs) tail -n "${2:-60}" "$LOG" 2>/dev/null || echo "No log yet." ;;
  *) echo "Usage: ./run.sh start | stop | restart | status | logs [lines]" >&2; exit 2 ;;
esac
