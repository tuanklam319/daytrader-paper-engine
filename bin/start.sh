#!/usr/bin/env bash
# Start the engine (SimBroker unless .env says otherwise) under a restart loop, in the background.
set -eo pipefail
cd "$(dirname "$0")/.."
mkdir -p run logs
PORT="$ENGINE_PORT"; [ -z "$PORT" ] && PORT=8787
# production instance always uses the default config/data paths (ignore test overrides inherited from the shell)
unset ENGINE_CONFIG ENGINE_DATA_DIR ENGINE_DB ENGINE_REPORTS_DIR ENGINE_KILL_FILE
if [ -f run/engine.pid ] && kill -0 "$(cat run/engine.pid)" 2>/dev/null; then echo "engine already running (pid $(cat run/engine.pid))"; exit 0; fi
PY=/workspace/trading/.venv/bin/python
nohup setsid bash -c "while true; do $PY -m uvicorn --factory tradeengine.server:create_app --host 127.0.0.1 --port $PORT --log-level info; echo \"engine exited, restarting in 3s: \$(date)\"; sleep 3; done" >> logs/engine.log 2>&1 &
echo $! > run/engine.pid
sleep 4
curl -s "http://127.0.0.1:$PORT/health" && echo
