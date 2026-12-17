#!/usr/bin/env bash
# Cloudflare QUICK tunnel (trycloudflare.com) -> local engine. The URL changes every time cloudflared restarts.
set -eo pipefail
cd "$(dirname "$0")/.."
mkdir -p run logs
PORT="$ENGINE_PORT"; [ -z "$PORT" ] && PORT=8787
PROTO="$TUNNEL_PROTOCOL"; [ -z "$PROTO" ] && PROTO=http2   # QUIC/UDP is blocked on this box
if [ -f run/tunnel.pid ] && kill -0 "$(cat run/tunnel.pid)" 2>/dev/null; then echo "tunnel already running"; cat run/public_url.txt 2>/dev/null; exit 0; fi
: > logs/tunnel.log
nohup setsid cloudflared tunnel --no-autoupdate --protocol "$PROTO" --url "http://127.0.0.1:$PORT" >> logs/tunnel.log 2>&1 &
echo $! > run/tunnel.pid
URL=""
for i in $(seq 1 40); do
  URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' logs/tunnel.log | head -1 || true)
  [ -n "$URL" ] && break; sleep 1
done
echo "$URL" > run/public_url.txt
echo "public webhook: $URL/webhook"
