"""freeze-proxy.py PORT UPSTREAM [BIND]: a JSON-RPC proxy that can pretend to be a stuck provider, for chainwatch-test.sh.

It forwards every request. After GET /freeze it keeps answering, but as of the block that was latest at that
moment: eth_blockNumber returns that block and a "latest" block tag becomes that block's number, like a
provider whose node stopped syncing. GET /thaw resumes forwarding as is. BIND defaults to 127.0.0.1
(0.0.0.0 inside a container other containers reach).
"""
import http.server
import json
import sys
import urllib.request

PORT, UPSTREAM = int(sys.argv[1]), sys.argv[2]
BIND = sys.argv[3] if len(sys.argv) > 3 else "127.0.0.1"
frozen = None


def upstream(body):
    req = urllib.request.Request(UPSTREAM, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read()


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        global frozen
        if self.path == "/freeze":
            out = json.loads(upstream(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode()))
            frozen = out["result"]
        elif self.path == "/thaw":
            frozen = None
        self.send_response(200)
        self.end_headers()
        self.wfile.write(f"frozen={frozen}\n".encode())

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if frozen and req.get("method") == "eth_blockNumber":
            body = json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": frozen}).encode()
        else:
            if frozen:
                req["params"] = [frozen if p == "latest" else p for p in req.get("params", [])]
            body = upstream(json.dumps(req).encode())
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


http.server.ThreadingHTTPServer((BIND, PORT), H).serve_forever()
