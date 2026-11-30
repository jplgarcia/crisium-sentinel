#!/bin/sh
# Healthy while crisium keeps finishing passes: it rewrites DATA_DIR/status.json after every pass.
# A stuck process, or one that cannot reach its RPC, stops rewriting it. STATUS_MAX_AGE is in seconds.
# The image's start period covers the first catch-up replay, which can take long on an old application.
status="${DATA_DIR:-/data}/status.json"
max_age="${STATUS_MAX_AGE:-300}"
[ -f "$status" ] || { echo "no status file yet"; exit 1; }
age=$(( $(date +%s) - $(stat -c %Y "$status") ))
if [ "$age" -gt "$max_age" ]; then
    echo "status.json is ${age}s old (limit ${max_age}s)"
    exit 1
fi
# chainwatch.py touches its own file after every poll; a dead chainwatch is unhealthy too.
if [ "${CHAIN_WATCH:-1}" != 0 ]; then
    cw="${DATA_DIR:-/data}/chainwatch.status"
    [ -f "$cw" ] || { echo "no chainwatch status yet"; exit 1; }
    cw_age=$(( $(date +%s) - $(stat -c %Y "$cw") ))
    [ "$cw_age" -le "$max_age" ] || { echo "chainwatch.status is ${cw_age}s old (limit ${max_age}s)"; exit 1; }
fi
echo "ok: status.json ${age}s old"
