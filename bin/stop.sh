#!/usr/bin/env bash
# Stop engine and/or tunnel:  bin/stop.sh [engine|tunnel|all]
cd "$(dirname "$0")/.."
what="$1"; [ -z "$what" ] && what=all
for n in engine tunnel; do
  if [ "$what" = all ] || [ "$what" = "$n" ]; then
    if [ -f "run/$n.pid" ]; then pid=$(cat "run/$n.pid"); kill -- "-$pid" 2>/dev/null || kill "$pid" 2>/dev/null; rm -f "run/$n.pid"; echo "stopped $n ($pid)"; fi
  fi
done
