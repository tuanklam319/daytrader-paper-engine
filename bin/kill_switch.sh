#!/usr/bin/env bash
# Emergency kill switch that works even if the HTTP API is unreachable: the engine flattens and blocks entries
# within ~1 s of this file appearing. Remove the file and call /admin/unkill to resume.
cd "$(dirname "$0")/.."
mkdir -p run; date > run/KILL; echo "KILL file created: $(pwd)/run/KILL"
