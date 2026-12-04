"""Real-world transport: a real clock and an HTTP hub between processes.

One process (one computer) can host several nodes (for example 4 receptionists + a bot).
Nodes in the same process talk directly; nodes in other processes are reached over HTTP:

    POST /hx          {"items": [{"src": "R1", "dst": null, "msg": {...}}, ...]}
    GET  /file/<sha>  a housekeeper's copy of a video (that is the archive "location")
    GET  /status      heights of the nodes in this process
    GET  /genesis     the hotel's genesis, so a new seeder can join

Seeders at home (behind a router, nobody can connect to them) join a public hub instead of
listening themselves, like a torrent client talks to a tracker:

    POST /pull               {"client", "secret"} -> waits up to 15 s, returns their mailbox
    GET  /relay/<client>/<sha>   asks that seeder for a file; it uploads it to
    POST /give/<rid>             and the hub passes it on (that is a seeder's "location")

Messages need no trust: every transaction, vote and commit is signed and checked by the node,
so the hub only moves bytes. Sending happens on background threads, never blocking consensus.
"""
import collections
import secrets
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
MAX_FILE = 64 * 1024 * 1024
SHA = re.compile(r"^[0-9a-f]{64}$")
CLIENT = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
CLIENT_TTL = 45.0       # a seeder that has not pulled for this long is gone
MAX_CLIENTS = 500
PULL_WAIT = 15.0
GIVE_WAIT = 90.0
MAX_RELAYS = 8          # file relays at the same time (each holds a thread while the seeder uploads)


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
    def __init__(self, loop, listen=None, peers=(), log=print, join=None, client=None, secret=None):
        """join: URL of a public hub to use as a seeder (no listening needed); client/secret name us there."""
        self.loop, self.log = loop, log
        self.nodes = {}
        self.peers, self.out = [], {}
        self.shelves = []            # shelves (agents.Storage / TelegramShelf) served at /file/<sha>
        self.down = set()
        self.server = None
        self.genesis = None
        self.stats = {"sent": 0, "recv": 0, "errors": 0}
        self.clients = {}            # seeders pulling from us: id -> {"secret", "q", "seen"}
        self.clients_lock = threading.Condition()
        self.gives = {}              # rid -> {"event", "data"}
        self.relays = threading.BoundedSemaphore(MAX_RELAYS)
        self.join = join.rstrip("/") if join else None
        self.client = client
        self.secret = secret
        for p in peers:
            self.add_peer(p)
        if listen:
            self._serve(*listen)
        if self.join:
            self.out[self.join] = queue.Queue()
            threading.Thread(target=self._sender, args=(self.join,), daemon=True).start()
            threading.Thread(target=self._puller, daemon=True).start()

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

    def _remote(self, src, dst, msg, skip_client=None, to_peers=True):
        item = {"src": src, "dst": dst, "msg": msg}
        if to_peers:
            for p in self.peers:
                self.out[p].put(item)
            if self.join:
                self.out[self.join].put(item)
        self._to_clients(item, skip_client)

    # ---- seeders that pull from us
    def _to_clients(self, item, skip=None):
        with self.clients_lock:
            now = time.time()
            for cid, c in list(self.clients.items()):
                if now - c["seen"] > CLIENT_TTL:
                    del self.clients[cid]
                elif cid != skip:
                    c["q"].append(item)
            self.clients_lock.notify_all()

    def _client(self, cid, secret):
        """The mailbox of seeder `cid`, created on first contact; None if the secret is wrong."""
        if not isinstance(cid, str) or not CLIENT.match(cid) or cid in self.nodes:
            return None
        if not isinstance(secret, str) or not 16 <= len(secret) <= 128:
            return None
        with self.clients_lock:
            c = self.clients.get(cid)
            if c and time.time() - c["seen"] <= CLIENT_TTL and not secrets.compare_digest(c["secret"], secret):
                return None              # someone else is using this name right now
            if not c or c["secret"] != secret:
                if len(self.clients) >= MAX_CLIENTS:
                    return None
                c = self.clients[cid] = {"secret": secret, "q": collections.deque(maxlen=5000), "seen": 0}
            c["seen"] = time.time()
            return c

    def _pull(self, c, wait):
        end = time.time() + wait
        with self.clients_lock:
            while not c["q"] and time.time() < end:
                self.clients_lock.wait(min(1.0, end - time.time()))
            out = []
            while c["q"] and len(out) < 500:
                out.append(c["q"].popleft())
            c["seen"] = time.time()
        return out

    def relay_file(self, cid, sha):
        """Ask seeder `cid` for a file and wait for it to upload it to us. Bytes or None."""
        if not self.relays.acquire(timeout=5):
            return None
        try:
            return self._relay(cid, sha)
        finally:
            self.relays.release()

    def holders(self, sha):
        """Connected seeders whose copy of `sha` the chain knows about (tg://<seeder>/<sha>)."""
        node = next(iter(self.nodes.values()), None)
        if not node:
            return []
        out = []
        with self.clients_lock:
            live = {c for c, v in self.clients.items() if time.time() - v["seen"] <= CLIENT_TTL}
        try:
            claims = list(node.state.d["claims"].values())
        except RuntimeError:          # the chain moved on while we looked: try once more
            claims = list(node.state.d["claims"].values())
        for c in claims:
            loc = c.get("location", "")
            if c["status"] in ("accepted", "pending") and loc.startswith("tg://") and loc.endswith("/" + sha):
                cid = loc[5:].split("/")[0]
                if cid in live and cid not in out:
                    out.append(cid)
        return out

    def _relay(self, cid, sha):
        with self.clients_lock:
            c = self.clients.get(cid)
            if not c or time.time() - c["seen"] > CLIENT_TTL:
                return None
            rid = secrets.token_hex(16)
            self.gives[rid] = {"event": threading.Event(), "data": None}
            c["q"].append({"want": sha, "rid": rid})
            self.clients_lock.notify_all()
        g = self.gives[rid]
        g["event"].wait(GIVE_WAIT)
        self.gives.pop(rid, None)
        return g["data"]

    # ---- our side when we are the seeder
    def _puller(self):
        while True:
            try:
                r = requests.post(self.join + "/pull", json={"client": self.client, "secret": self.secret},
                                  timeout=PULL_WAIT + 15)
                r.raise_for_status()
                items = r.json().get("items", [])
            except Exception:
                self.stats["errors"] += 1
                time.sleep(2.0)
                continue
            wants = [it for it in items if isinstance(it, dict) and "want" in it]
            for w in wants:
                threading.Thread(target=self._give, args=(w,), daemon=True).start()
            self._incoming([it for it in items if not (isinstance(it, dict) and "want" in it)], relay=False)

    def _give(self, w):
        sha, rid = str(w.get("want")), str(w.get("rid"))
        if not SHA.match(sha) or not re.match(r"^[0-9a-f]{32}$", rid):
            return
        for s in self.shelves:
            if s.has(sha):
                p = s.local(sha)
                if not p:
                    continue
                try:
                    with open(p, "rb") as f:
                        requests.post(f"{self.join}/give/{rid}", data=f, timeout=300)
                    return
                except Exception:
                    self.stats["errors"] += 1
                finally:
                    s.release(p)

    def _sender(self, peer):
        q = self.out[peer]
        while True:
            items = [q.get()]
            while not q.empty() and len(items) < 200:
                items.append(q.get_nowait())
            try:
                body = {"items": items}
                if peer == self.join:
                    body.update(client=self.client, secret=self.secret)
                r = requests.post(peer + "/hx", json=body, timeout=10)
                r.raise_for_status()
                self.stats["sent"] += len(items)
            except Exception:
                self.stats["errors"] += 1      # lost messages are fine: nodes re-gossip and re-sync
                time.sleep(1.0)

    def _incoming(self, items, client=None, relay=True):
        """Deliver to our nodes. As a public hub we also pass items on: from a seeder to the
        other seeders and our peers, from a peer to our seeders (never peer to peer: no loops)."""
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
            if relay and (dst is None or dst not in self.nodes):
                self._remote(src, dst, it["msg"], skip_client=client, to_peers=client is not None)

    def open_file(self, sha):
        """(shelf, readable path) for a file we hold, else (None, None). Call shelf.release(path) after."""
        if not SHA.match(sha or ""):
            return None, None
        for s in self.shelves:
            if s.has(sha):
                p = s.local(sha)
                if p:
                    return s, p
        return None, None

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
                if self.path.startswith("/give/"):
                    g = hub.gives.get(self.path[6:])
                    if not g or not 0 < n <= MAX_FILE:
                        return self._reply(404)
                    g["data"] = self.rfile.read(n)
                    g["event"].set()
                    return self._reply(200, b"{}")
                if self.path not in ("/hx", "/pull") or not 0 < n <= MAX_BODY:
                    return self._reply(400)
                try:
                    body = json.loads(self.rfile.read(n))
                    if not isinstance(body, dict):
                        return self._reply(400)
                    items = body.get("items", []) if self.path == "/hx" else []
                except Exception:
                    return self._reply(400)
                c, cid = None, body.get("client")
                if cid is not None:
                    c = hub._client(cid, body.get("secret"))
                    if c is None:
                        return self._reply(403)
                if self.path == "/pull":
                    if c is None:
                        return self._reply(400)
                    return self._reply(200, json.dumps({"items": hub._pull(c, PULL_WAIT)}).encode())
                hub._incoming(items if isinstance(items, list) else [], client=cid)
                self._reply(200, b"{}")

            def _send_file(self, size, chunks):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(chunk)

            def do_GET(self):
                if self.path == "/status":
                    body = {n: node.state.height for n, node in hub.nodes.items()}
                    return self._reply(200, json.dumps(body).encode())
                if self.path == "/genesis" and hub.genesis:
                    return self._reply(200, json.dumps(hub.genesis).encode())
                if self.path.startswith("/file/"):
                    shelf, p = hub.open_file(self.path[6:])
                    if not p:
                        if not SHA.match(self.path[6:]):
                            return self._reply(404)
                        for cid in hub.holders(self.path[6:]):     # not here: ask a seeder that has it
                            data = hub.relay_file(cid, self.path[6:])
                            if data is not None:
                                return self._send_file(len(data), [data])
                        return self._reply(404)
                    try:
                        with open(p, "rb") as f:
                            return self._send_file(os.path.getsize(p), iter(lambda: f.read(1 << 16), b""))
                    finally:
                        shelf.release(p)
                if self.path.startswith("/relay/"):
                    parts = self.path.split("/")
                    if len(parts) != 4 or not CLIENT.match(parts[2]) or not SHA.match(parts[3]):
                        return self._reply(404)
                    data = hub.relay_file(parts[2], parts[3])
                    if data is None:
                        return self._reply(404)
                    return self._send_file(len(data), [data])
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
