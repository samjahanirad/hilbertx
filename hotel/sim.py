"""A deterministic network simulator: virtual clock, message delay, loss, partitions, crashes.

Everything runs in one process with a fake clock, so hours of network time take seconds and a
run with the same seed always gives the same result (good for tests and demos).
"""
import heapq
import json
import random

from .crypto import Key
from .node import Node


class Loop:
    START = 1_700_000_000.0   # the virtual clock is a normal Unix time

    def __init__(self):
        self.t, self.q, self.seq = self.START, [], 0

    def now(self):
        return self.t

    def schedule(self, delay, fn):
        self.seq += 1
        heapq.heappush(self.q, (self.t + max(0.0, delay), self.seq, fn))

    def run(self, until=None, stop=None, max_events=2_000_000):
        n = 0
        while self.q and n < max_events:
            if stop and stop():
                return True
            t, _, fn = self.q[0]
            if until is not None and t > until:
                self.t = until
                return False
            heapq.heappop(self.q)
            self.t = t
            fn()
            n += 1
        return bool(stop and stop())


class Net:
    def __init__(self, loop, seed=1, delay=(0.02, 0.25), drop=0.0):
        self.loop, self.rng = loop, random.Random(seed)
        self.delay, self.drop = delay, drop
        self.nodes = {}
        self.down = set()
        self.groups = None          # list of sets when partitioned
        self.sent = 0
        self.tap = None             # optional fn(src, dst, msg) -> msg or None (attacks)

    def add(self, node):
        self.nodes[node.name] = node

    def partition(self, *groups):
        self.groups = [set(g) for g in groups]

    def heal(self):
        self.groups = None

    def _cut(self, a, b):
        if a in self.down or b in self.down:
            return True
        return bool(self.groups) and not any(a in g and b in g for g in self.groups)

    def broadcast(self, src, msg):
        for dst in list(self.nodes):
            if dst != src:
                self.send(src, dst, msg)

    def send(self, src, dst, msg):
        if dst not in self.nodes or self._cut(src, dst) or self.rng.random() < self.drop:
            return
        if self.tap:
            msg = self.tap(src, dst, msg)
            if msg is None:
                return
        data = json.dumps(msg)          # every message really goes through JSON
        self.sent += 1
        node = self.nodes[dst]
        self.loop.schedule(self.rng.uniform(*self.delay),
                           lambda: (node.alive and node.name in self.nodes and dst not in self.down
                                    and node.receive(src, json.loads(data))))


def make_genesis(n_receptionists, chain="hilbertx-sim", params=None, seed=b"sim", powers=None):
    keys = [Key.from_seed(seed + b"-receptionist-%d" % i) for i in range(n_receptionists)]
    vals = [{"pub": k.pub, "power": (powers[i] if powers else 10), "name": f"Receptionist {i + 1}"}
            for i, k in enumerate(keys)]
    g = {"chain_id": chain, "time": 1_700_000_000_000, "validators": vals, "accounts": {},
         "params": params or {}}
    return g, keys


class World:
    """A small hotel: receptionist nodes + extra full nodes for guests and housekeepers."""

    def __init__(self, n_receptionists=4, seed=1, drop=0.0, delay=(0.02, 0.25), params=None, data_root=None,
                 log=False):
        self.loop = Loop()
        self.net = Net(self.loop, seed=seed, delay=delay, drop=drop)
        self.genesis, self.rkeys = make_genesis(n_receptionists, params=params)
        self.data_root = data_root
        self.logs = []
        self._log = (lambda *a: (self.logs.append(" ".join(map(str, a))), print(*a))) if log else \
            (lambda *a: self.logs.append(" ".join(map(str, a))))
        self.receptionists = [self.add_node(f"R{i + 1}", k) for i, k in enumerate(self.rkeys)]

    def add_node(self, name, key=None, start=True, data_dir=None):
        node = Node(name, self.genesis, self.net, self.loop, key=key, data_dir=data_dir,
                    log=lambda *a: self._log(f"[{self.loop.t - Loop.START:8.2f}]", *a))
        self.net.add(node)
        if start:
            node.start()
        return node

    def crash(self, node):
        node.stop()
        self.net.down.add(node.name)

    def run_until_height(self, h, nodes=None, timeout=600.0):
        nodes = nodes or [n for n in self.net.nodes.values() if n.alive]
        return self.loop.run(until=self.loop.t + timeout, stop=lambda: all(n.state.height >= h for n in nodes))

    def run_for(self, seconds):
        self.loop.run(until=self.loop.t + seconds)

    def heights(self):
        return {n.name: n.state.height for n in self.net.nodes.values()}
