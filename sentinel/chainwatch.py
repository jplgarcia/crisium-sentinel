"""chainwatch: checks crisium cannot make itself, run next to it in the same container.

crisium reads one RPC and trusts it: if that RPC stops advancing but still answers, every crisium alarm
goes silent and the healthcheck stays green. crisium also never sees the defenders' wallets: in sentinel
mode it sends no transactions, and a defender (the sling) that runs out of ETH is noticed only when its
move is already late. This process polls, every WATCH_INTERVAL seconds:

  rpc_unreachable     crisium's RPC did not answer two polls in a row
  rpc_stale           the latest block crisium's RPC serves is older than RPC_MAX_HEAD_AGE seconds
  rpc_behind          crisium's RPC is more than RPC_MAX_LAG blocks behind RPC_URL_2 (only with RPC_URL_2)
  signer_low_balance  a SIGNER_ADDRESS holds less than one bond of the current tournament plus gas for
                      SIGNER_GAS_RESERVE gas at the current gas price (or less than SIGNER_MIN_BALANCE)
  chainwatch_ok       a condition above cleared (severity self: log only by default)

Alarms go through the same handler as crisium's (crisium_alerts.lua, through emit.lua): the same log, the
same webhook. A condition is reported when it starts and again every CHAINWATCH_REPEAT_SECONDS while it
lasts. RPC URLs often carry an API key: they are never logged; messages name the host only.

Environment: CHAIN_RPC (the URL crisium uses; set by the entrypoint), APPLICATION, RPC_URL_2,
WATCH_INTERVAL (30), RPC_MAX_HEAD_AGE (120; 0 disables), RPC_MAX_LAG (5), SIGNER_ADDRESS (comma
separated), SIGNER_GAS_RESERVE (20000000), SIGNER_MIN_BALANCE (ETH; replaces the bond-based limit),
CHAINWATCH_REPEAT_SECONDS (CRISIUM_ALERTS_DEDUPE_SECONDS, else 600), CHAINWATCH_EMIT (emit command),
CHAINWATCH_STATUS (a file touched after every poll, for the healthcheck).
`chainwatch.py --check` only validates the configuration.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

SEL_VALIDATOR = "0xa94dfc5a"  # getOutputsMerkleRootValidator()
SEL_SEALED = "0x1239acd9"  # getCurrentSealedEpoch()
SEL_BOND = "0xd2d5862c"  # bondValue()
WEI = Decimal(10) ** 18


def env_int(name, default):
    v = os.environ.get(name, "").strip()
    return int(v) if v else default


def host(url):
    return urllib.parse.urlsplit(url).hostname or "?"


def log(msg):
    print(f"chainwatch: {msg}", file=sys.stderr, flush=True)


class RPCError(Exception):
    pass


def rpc(url, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            out = json.load(r)
    except urllib.error.HTTPError as e:
        raise RPCError(f"HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise RPCError(str(e.reason)) from None
    except (OSError, ValueError) as e:
        raise RPCError(type(e).__name__) from None
    if "error" in out:
        raise RPCError(str(out["error"].get("message", "error"))[:200])
    return out["result"]


def head(url):
    b = rpc(url, "eth_getBlockByNumber", ["latest", False])
    return int(b["number"], 16), int(b["timestamp"], 16)


def word(data, i):
    return data[2 + 64 * i: 2 + 64 * (i + 1)]


def eth(wei):
    q = (Decimal(wei) / WEI).quantize(Decimal("0.000001"))
    return f"{q.normalize():f} ETH"


def gwei(wei):
    return f"{(Decimal(wei) / Decimal(10**9)).quantize(Decimal('0.01')).normalize():f} gwei"


class Watch:
    def __init__(self):
        self.rpc = os.environ["CHAIN_RPC"]
        self.rpc2 = os.environ.get("RPC_URL_2", "").strip() or None
        self.app = os.environ.get("APPLICATION", "").strip()
        self.interval = env_int("WATCH_INTERVAL", 30)
        self.max_age = env_int("RPC_MAX_HEAD_AGE", 120)
        self.max_lag = env_int("RPC_MAX_LAG", 5)
        self.signers = [a.strip().lower() for a in os.environ.get("SIGNER_ADDRESS", "").split(",") if a.strip()]
        for a in self.signers:
            if not re.fullmatch(r"0x[0-9a-f]{40}", a):
                sys.exit(f"chainwatch: SIGNER_ADDRESS has an invalid address: {a}")
        self.reserve = env_int("SIGNER_GAS_RESERVE", 20_000_000)
        mb = os.environ.get("SIGNER_MIN_BALANCE", "").strip()
        self.min_balance = int(Decimal(mb) * WEI) if mb else None
        self.repeat = env_int("CHAINWATCH_REPEAT_SECONDS", env_int("CRISIUM_ALERTS_DEDUPE_SECONDS", 600))
        self.emit_cmd = os.environ.get("CHAINWATCH_EMIT", "lua5.4 /opt/crisium/sentinel/emit.lua").split()
        self.active = {}  # condition key -> time last reported
        self.failures = 0
        self.consensus = None
        self.status = os.environ.get("CHAINWATCH_STATUS", "").strip() or None

    def emit(self, kind, message):
        log(f"{kind}: {message}")
        try:
            subprocess.run(self.emit_cmd + [kind, message], timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as e:
            log(f"cannot run the handler: {type(e).__name__}")

    def condition(self, key, kind, bad, message, cleared=""):
        """Report key when it turns bad and every self.repeat seconds while it stays bad."""
        now = time.time()
        if bad:
            last = self.active.get(key)
            if last is None or (self.repeat > 0 and now - last >= self.repeat):
                self.emit(kind, message)
                self.active[key] = now
        elif key in self.active:
            del self.active[key]
            self.emit("chainwatch_ok", f"{kind} cleared: {cleared}")

    def check_rpc(self):
        try:
            n, ts = head(self.rpc)
        except RPCError as e:
            self.failures += 1
            self.condition("unreachable", "rpc_unreachable", self.failures >= 2,
                           f"crisium's RPC ({host(self.rpc)}) gave no answer to {self.failures} polls in a row: {e}",
                           "it answers again")
            return
        self.failures = 0
        self.condition("unreachable", "rpc_unreachable", False, "", f"at block {n}")
        second = None
        if self.rpc2:
            try:
                second = head(self.rpc2)
            except RPCError as e:
                log(f"RPC_URL_2 ({host(self.rpc2)}) did not answer: {e}")
        age = int(time.time()) - ts
        if self.max_age > 0:
            note = ""
            if second:
                n2, ts2 = second
                if n2 > n:
                    note = f"; the second source is at block {n2}"
                else:
                    note = (f"; the second source is at block {n2} too: the chain itself is not producing blocks, "
                            "or this host's clock is off")
            self.condition("stale", "rpc_stale", age > self.max_age,
                           f"at block {n}: crisium's RPC ({host(self.rpc)}) serves a head {age} s old "
                           f"(limit {self.max_age} s){note}",
                           f"at block {n}, head {age} s old")
        if second and self.max_lag >= 0:
            n2 = second[0]
            self.condition("behind", "rpc_behind", n2 - n > self.max_lag,
                           f"at block {n}: crisium's RPC ({host(self.rpc)}) is {n2 - n} blocks behind the second "
                           f"source ({host(self.rpc2)}, block {n2}; limit {self.max_lag})",
                           f"at block {n}, second source at block {n2}")

    def bond(self):
        """bondValue() of the current sealed epoch's tournament, or None."""
        if not self.app:
            return None
        if self.consensus is None:
            r = rpc(self.rpc, "eth_call", [{"to": self.app, "data": SEL_VALIDATOR}, "latest"])
            self.consensus = "0x" + word(r, 0)[24:]
        r = rpc(self.rpc, "eth_call", [{"to": self.consensus, "data": SEL_SEALED}, "latest"])
        tournament = "0x" + word(r, 3)[24:]
        if int(tournament, 16) == 0:
            return None
        return int(rpc(self.rpc, "eth_call", [{"to": tournament, "data": SEL_BOND}, "latest"]), 16)

    def check_signers(self):
        if not self.signers:
            return
        try:
            if self.min_balance is not None:
                limit, why = self.min_balance, "SIGNER_MIN_BALANCE"
            else:
                price = int(rpc(self.rpc, "eth_gasPrice", []), 16)
                gas = self.reserve * price
                try:
                    bond = self.bond()
                except RPCError as e:
                    log(f"cannot read the tournament's bond: {e}")
                    bond = None
                limit = gas + (bond or 0)
                why = (f"one bond {eth(bond)} + " if bond is not None else "no bond read + ") + \
                      f"{self.reserve} gas at {gwei(price)}"
            for a in self.signers:
                bal = int(rpc(self.rpc, "eth_getBalance", [a, "latest"]), 16)
                self.condition("signer:" + a, "signer_low_balance", bal < limit,
                               f"signer {a} holds {eth(bal)}, below {eth(limit)} ({why})",
                               f"signer {a} holds {eth(bal)}")
        except RPCError as e:
            log(f"signer check skipped: {e}")

    def run(self):
        parts = [f"RPC {host(self.rpc)}", f"head age limit {self.max_age} s" if self.max_age else "head age off"]
        if self.rpc2:
            parts.append(f"second source {host(self.rpc2)}, lag limit {self.max_lag}")
        if self.signers:
            parts.append(f"{len(self.signers)} signer(s)")
        log("watching: " + ", ".join(parts) + f", every {self.interval} s")
        while True:
            for check in (self.check_rpc, self.check_signers):
                try:
                    check()
                except Exception as e:  # keep watching whatever one poll does
                    log(f"{check.__name__} failed: {type(e).__name__}: {e}")
            if self.status:
                with open(self.status, "w") as f:
                    f.write(f"{int(time.time())}\n")
            time.sleep(self.interval)


if __name__ == "__main__":
    w = Watch()
    if sys.argv[1:] != ["--check"]:
        w.run()
