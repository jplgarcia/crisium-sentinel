-- emit.lua KIND MESSAGE: hands one alarm to the anomaly handler, as crisium would, for the checks that run
-- outside crisium (chainwatch.py). Same log, same webhook, same severity table.
local kind, message = arg[1], arg[2]
assert(kind and message, "usage: lua5.4 emit.lua KIND MESSAGE")
require("crisium_alerts")(kind, message)
