"""Real-world transport: a real clock and an HTTP hub between processes.

One process (one computer) can host several nodes (for example 4 receptionists + a bot).
Nodes in the same process talk directly; nodes in other processes are reached over HTTP:

    POST /hx          {"items": [{"src": "R1", "dst": null, "msg": {...}}, ...]}
    GET  /file/<sha>  a housekeeper's copy of a video (that is the archive "location")
    GET  /status      heights of the nodes in this process

Messages need no trust: every transaction, vote and commit is signed and checked by the node,
so the hub only moves bytes. Sending happens on background threads, never blocking consensus.
"""
import heapq
import json
import os
import queue
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

MAX_BODY = 8 * 1024 * 1024
SHA = re.compile(r"^[0-9a-f]{64}$")


class RealLoop:
    """Same interface as sim.Loop, but on the wall clock and safe to feed from other threads."""

    def __init__(self):
        self.q, self.seq, self.lock = [], 0, threading.Lock()

    def now(self):
        return time.time()

    def schedule(self, delay, fn):
        with self.lock:
            self.seq += 1
            heapq.heappush(self.q, (time.time() + max(0.0, delay), self.seq, fn))

    def run_due(self, log=print):
        """Run everything that is due; returns seconds until the next job."""
        while True:
            with self.lock:
                if not self.q or self.q[0][0] > time.time():
                    return (self.q[0][0] - time.time()) if self.q else 1.0
                _, _, fn = heapq.heappop(self.q)
            try:
                fn()
            except Exception as e:  # one bad job must not stop the hotel
                log("job failed:", repr(e))

    def run_for(self, seconds, log=print):
        end = time.time() + seconds
        while time.time() < end:
            time.sleep(max(0.0, min(0.05, self.run_due(log), end - time.time())))


class Hub:
    def __init__(self, loop, listen=None, peers=(), log=print):
        self.loop, self.log = loop, log
        self.nodes = {}
        self.peers, self.out = [], {}
        self.shelves = []            # agents.Storage objects served at /file/<sha>
        self.down = set()
        self.server = None
        self.stats = {"sent": 0, "recv": 0, "errors": 0}
        for p in peers:
            self.add_peer(p)
        if listen:
            self._serve(*listen)

    def add_peer(self, url):
        url = url.rstrip("/")
        if url not in self.out:
            self.peers.append(url)
            self.out[url] = queue.Queue()
            threading.Thread(target=self._sender, args=(url,), daemon=True).start()

    # ---- the Node-facing interface (same as sim.Net)
    def add(self, node):
        self.nodes[node.name] = node

    def broadcast(self, src, msg):
        self._local(src, None, msg)
        self._remote(src, None, msg)

    def send(self, src, dst, msg):
        if dst in self.nodes:
            self._local(src, dst, msg)
        else:
            self._remote(src, dst, msg)

    # ---- delivery
    def _local(self, src, dst, msg):
        data = json.dumps(msg)
        for name, node in list(self.nodes.items()):
            if name == src or (dst and name != dst) or name in self.down:
                continue
            self.loop.schedule(0, lambda n=node: n.alive and n.receive(src, json.loads(data)))

    def _remote(self, src, dst, msg):
        for p in self.peers:
            self.out[p].put({"src": src, "dst": dst, "msg": msg})

    def _sender(self, peer):
        q = self.out[peer]
        while True:
            items = [q.get()]
            while not q.empty() and len(items) < 200:
                items.append(q.get_nowait())
            try:
                r = requests.post(peer + "/hx", json={"items": items}, timeout=10)
                r.raise_for_status()
                self.stats["sent"] += len(items)
            except Exception:
                self.stats["errors"] += 1      # lost messages are fine: nodes re-gossip and re-sync
                time.sleep(1.0)

    def _incoming(self, items):
        for it in items[:2000]:
            if not isinstance(it, dict) or not isinstance(it.get("msg"), dict):
                continue
            src, dst = str(it.get("src"))[:40], it.get("dst")
            if src in self.nodes:      # never accept traffic pretending to be one of our own nodes
                continue
            self.stats["recv"] += 1
            for name, node in list(self.nodes.items()):
                if dst is None or dst == name:
                    self.loop.schedule(0, lambda n=node, m=it["msg"], s=src: n.alive and n.receive(s, m))

    def file_path(self, sha):
        if not SHA.match(sha or ""):
            return None
        for s in self.shelves:
            if s.has(sha):
                return s.path(sha)
        return None

    # ---- HTTP server
    def _serve(self, host, port):
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, body=b"", ctype="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if self.path != "/hx" or not 0 < n <= MAX_BODY:
                    return self._reply(400)
                try:
                    items = json.loads(self.rfile.read(n)).get("items", [])
                except Exception:
                    return self._reply(400)
                hub._incoming(items if isinstance(items, list) else [])
                self._reply(200, b"{}")

            def do_GET(self):
                if self.path == "/status":
                    body = {n: node.state.height for n, node in hub.nodes.items()}
                    return self._reply(200, json.dumps(body).encode())
                if self.path.startswith("/file/"):
                    p = hub.file_path(self.path[6:])
                    if not p:
                        return self._reply(404)
                    size = os.path.getsize(p)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    with open(p, "rb") as f:
                        while True:
                            chunk = f.read(1 << 16)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    return
                self._reply(404)

        self.server = ThreadingHTTPServer((host, port), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.log(f"hub listening on http://{host}:{self.server.server_address[1]}")

    @property
    def port(self):
        return self.server.server_address[1] if self.server else None

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
