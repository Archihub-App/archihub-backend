#!/bin/bash

set -u

cd /app

child_pid=""
restart_requested=0
stop_requested=0

restart_child() {
  restart_requested=1
  if [[ -n "$child_pid" ]]; then
    kill -TERM "$child_pid" 2>/dev/null || true
  fi
}

stop_child() {
  stop_requested=1
  if [[ -n "$child_pid" ]]; then
    kill -TERM "$child_pid" 2>/dev/null || true
  fi
}

# `wait` returns as soon as a trapped signal arrives, with the child still
# shutting down. It is waited for until it has really ended: a replacement
# started earlier finds the port taken, and a container whose first process
# exits kills the requests still being answered.
wait_for_child() {
  wait "$child_pid"
  exit_code=$?
  while kill -0 "$child_pid" 2>/dev/null; do
    wait "$child_pid"
    exit_code=$?
  done
}

trap restart_child HUP
trap stop_child TERM INT

# -------- WAIT FOR ELASTICSEARCH --------
# Bounded: an instance with indexing switched off, or a cluster that is slow to
# come up, must still start. The application reports an unreachable cluster on
# /health/ready rather than refusing to run.
ELASTIC_WAIT_SECONDS="${ELASTIC_WAIT_SECONDS:-300}"

wait_for_elasticsearch() {
  if [ -z "${ELASTIC_DOMAIN:-}" ]; then
    echo "ELASTIC_DOMAIN is not set; not waiting for Elasticsearch"
    return
  fi

  local url="${ELASTIC_DOMAIN}:${ELASTIC_PORT:-9200}/_cluster/health?wait_for_status=yellow&timeout=1s"
  local auth=(-u "${ELASTIC_USER:-}:${ELASTIC_PASSWORD:-}")
  local cert=()
  if [ -n "${ELASTIC_CERT:-}" ]; then
    echo "Using certificate authentication for Elasticsearch"
    cert=(--cacert "${ELASTIC_CERT}")
  fi

  echo "Waiting up to ${ELASTIC_WAIT_SECONDS}s for Elasticsearch to be healthy..."
  local waited=0
  until curl -s -f --max-time 10 "${auth[@]}" "${cert[@]}" "$url" >/dev/null; do
    if [ "$waited" -ge "$ELASTIC_WAIT_SECONDS" ]; then
      >&2 echo "Elasticsearch is still unavailable; starting without it"
      return
    fi
    >&2 echo "Elasticsearch is unavailable - sleeping"
    # In the background, so a signal is attended to at once.
    sleep 5 &
    wait $!
    if [[ "$stop_requested" -eq 1 ]]; then
      exit 143
    fi
    waited=$((waited + 5))
  done
}

wait_for_elasticsearch

# -------- START BACKEND --------
# `main:app` is the ASGI entrypoint; `archihub/` is the application package.
#
# uvicorn runs its own worker processes.
FASTAPI_ENV="${FASTAPI_ENV:-PROD}"
FASTAPI_RUN_PORT="${FASTAPI_RUN_PORT:-${BACKEND_PORT:-5000}}"
UVICORN_WORKERS="${UVICORN_WORKERS:-4}"

echo "Elasticsearch is up!"
echo "Starting backend in ${FASTAPI_ENV} mode on port ${FASTAPI_RUN_PORT}"

# A restart asked for before anything was running has nothing to restart.
restart_requested=0

while true; do
  if [ "$FASTAPI_ENV" = "DEV" ]; then
      uvicorn main:app --host 0.0.0.0 --port "${FASTAPI_RUN_PORT}" --reload &
  elif [ "$FASTAPI_ENV" = "PROD" ]; then
      # --no-access-log: the per-request line is emitted by the application's
      # own middleware instead, which is what carries the correlation id tying
      # a request to the log lines it produced. uvicorn's is written by the
      # server, outside that scope.
      uvicorn main:app --host 0.0.0.0 --port "${FASTAPI_RUN_PORT}" \
             --workers "${UVICORN_WORKERS}" --no-access-log &
  else
      echo "Unknown FASTAPI_ENV: ${FASTAPI_ENV} (expected 'DEV' or 'PROD')"
      exit 1
  fi

  child_pid=$!
  wait_for_child
  child_pid=""

  if [[ "$restart_requested" -eq 1 && "$stop_requested" -eq 0 ]]; then
    echo "Restart request received, starting backend again"
    restart_requested=0
    continue
  fi

  if [[ "$stop_requested" -eq 1 ]]; then
    exit "$exit_code"
  fi

  exit "$exit_code"
done
