#!/usr/bin/env bash
# chainwatch-test.sh DAVE_ANVIL_STATE: runs sentinel/chainwatch.py against a local anvil and checks each alarm.
#   DAVE_ANVIL_STATE: state.json from Dave's release (cartesi-rollups-prt-<version>-anvil-<foundry>.tar.gz), with
#   the same contracts the image's artifacts come from (DaveAppFactory at 0x0575...898c).
# Needs anvil and cast (foundry), python3 and lua 5.4. The proxy (freeze-proxy.py) plays crisium's RPC; anvil
# itself is the second source.
#   1. quiet start: no alarm;
#   2. the signer drained, then refilled: signer_low_balance (with the tournament's bond), then chainwatch_ok;
#   3. the proxy stuck at one block: rpc_behind and rpc_stale ("the second source is at block N");
#   4. the proxy down: rpc_unreachable;
#   5. the chain itself stopped: rpc_stale ("the second source is at block N too").
set -euo pipefail
STATE=${1:?usage: chainwatch-test.sh DAVE_ANVIL_STATE}
H=$(cd "$(dirname "$0")/.." && pwd)
LUA=${LUA:-$(command -v lua5.4 || command -v lua)}
T=$(mktemp -d); A=48761; P=48762
RPC=http://127.0.0.1:$A
cleanup() { kill $(jobs -p) 2>/dev/null || true; rm -rf "$T"; }
trap cleanup EXIT
MN="test test test test test test test test test test test junk"
KEY=$(cast wallet private-key "$MN" 0)
SIGNER=$(cast wallet address --mnemonic "$MN" --mnemonic-index 3)

anvil --load-state "$STATE" --block-time 1 --port $A > "$T/anvil.log" 2>&1 &
until cast block-number -r $RPC >/dev/null 2>&1; do sleep 0.5; done
FACTORY=0x057564166894d1D0C6e3534A1d8b0a45C6B1898c
ARGS=("0x$(printf '11%.0s' {1..32})" 20 0x0000000000000000000000000000000000000000 "[]"
  "(0x0000000000000000000000000000000000000000,0,0,0,0x0000000000000000000000000000000000000000)" "0x$(openssl rand -hex 32)")
SIG="(bytes32,uint256,address,address[],(address,uint8,uint8,uint64,address),bytes32)"
APP=$(cast call -r $RPC $FACTORY "calculateDaveAppAddress$SIG(address)" "${ARGS[@]}")
cast send -r $RPC --private-key "$KEY" $FACTORY "newDaveApp$SIG" "${ARGS[@]}" > /dev/null
echo "app $APP, signer $SIGNER"

python3 "$H/test/freeze-proxy.py" $P $RPC &
until curl -s -o /dev/null http://127.0.0.1:$P/thaw; do sleep 0.2; done

export CHAIN_RPC=http://127.0.0.1:$P RPC_URL_2=$RPC APPLICATION=$APP SIGNER_ADDRESS=$SIGNER \
  WATCH_INTERVAL=1 RPC_MAX_HEAD_AGE=6 RPC_MAX_LAG=3 CHAINWATCH_REPEAT_SECONDS=0 \
  CHAINWATCH_EMIT="$LUA $H/sentinel/emit.lua" LUA_PATH="$H/handler/?.lua;$H/sentinel/?.lua;;" \
  CRISIUM_ALERTS_LOG="$T/alerts.jsonl" CRISIUM_ALERTS_DEDUPE_SECONDS=0
touch "$T/alerts.jsonl"
python3 "$H/sentinel/chainwatch.py" 2> "$T/chainwatch.log" &
WATCH=$!

kinds() { python3 -c "import json,sys;print(' '.join(json.loads(l)['kind'] for l in open(sys.argv[1])))" "$T/alerts.jsonl"; }
wait_for() {  # wait_for PATTERN SECONDS: until the alarm log's kinds match PATTERN
  for _ in $(seq 1 "$2"); do kinds | grep -Eq "$1" && return 0; sleep 1; done
  echo "FAIL: waited for /$1/, kinds: $(kinds)"; cat "$T/chainwatch.log"; exit 1
}
check() { echo "ok: $1"; }

sleep 8
[ -z "$(kinds)" ] || { echo "FAIL: alarms at a quiet start: $(kinds)"; exit 1; }
check "quiet start, no alarm"

cast rpc -r $RPC anvil_setBalance "$SIGNER" 0x1 > /dev/null
wait_for "signer_low_balance" 10
grep signer_low_balance "$T/alerts.jsonl" | grep -q "one bond" || { echo "FAIL: no bond in the limit"; exit 1; }
cast rpc -r $RPC anvil_setBalance "$SIGNER" 0x56bc75e2d63100000 > /dev/null   # 100 ETH
wait_for "signer_low_balance chainwatch_ok" 10
check "signer drained and refilled: $(grep -o 'below [^)]*)' "$T/alerts.jsonl" | head -1)"

: > "$T/alerts.jsonl"
curl -s http://127.0.0.1:$P/freeze > /dev/null
wait_for "rpc_behind" 15
wait_for "rpc_stale" 15
grep rpc_stale "$T/alerts.jsonl" | grep "the second source is at block" | grep -vq "too" \
  || { echo "FAIL: stale message"; exit 1; }
curl -s http://127.0.0.1:$P/thaw > /dev/null
wait_for "chainwatch_ok.*chainwatch_ok" 10
check "stuck provider: $(kinds)"

: > "$T/alerts.jsonl"
kill %2; wait %2 2>/dev/null || true
wait_for "rpc_unreachable" 10
python3 "$H/test/freeze-proxy.py" $P $RPC &
wait_for "rpc_unreachable chainwatch_ok" 10
check "provider down and back: $(kinds)"

: > "$T/alerts.jsonl"
cast rpc -r $RPC evm_setIntervalMining 0 > /dev/null
wait_for "rpc_stale" 15
grep rpc_stale "$T/alerts.jsonl" | grep -q "too" || { echo "FAIL: chain-stopped message"; exit 1; }
check "chain stopped: $(grep -o 'the second source[^"]*' "$T/alerts.jsonl" | head -1)"
kinds | grep -q rpc_behind && { echo "FAIL: rpc_behind while both sources agree"; exit 1; }
echo "all ok"
