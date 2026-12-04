"""A hotel node: keeps the chain, a mempool, and (for receptionists) runs consensus.

Transport is pluggable: `net` needs broadcast(src, msg) and send(src, dst, msg) and calls
node.receive(src, msg); `clock` needs now() -> seconds and schedule(delay, fn).
The simulator (sim.py) provides both; the Telegram/HTTP transports come later.
"""
import json
import os

from .consensus import Tendermint, verify_commit
from .state import BlockError, Hotel, block_id, make_block
from .tx import TxError, check_form, make, tx_id
from .crypto import address

MAX_DRIFT = 30.0      # seconds a proposed block time may be ahead of our clock
STATUS_EVERY = 2.0    # seconds between status heartbeats (lets laggards catch up)
BLOCK_GAP = 1.0       # pause after a commit before the next height (Tendermint "timeout_commit")
MEMPOOL_MAX = 20000


class Node:
    def __init__(self, name, genesis, net, clock, key=None, data_dir=None, log=None):
        self.name, self.net, self.clock, self.key = name, net, clock, key
        self.genesis = genesis
        self.state = Hotel(genesis)
        self.chain = self.state.chain
        self.blocks = []                 # [(block, commit)]
        self.mempool = {}                # tx id -> tx
        self.rejected = {}               # tx id -> reason (dropped from mempool)
        self.listeners = []              # fn(node, block) after each committed block
        self.evidence_seen = set()
        self.alive = True
        self.pending_commits = {}        # height -> (block, commit) received ahead of time
        self._last_sync = {}
        self.log = log or (lambda *a: None)
        self.data_dir = data_dir
        self.block_gap = BLOCK_GAP
        self.idle_gap = 0.0          # >0: with nothing to do, make an empty block only this often
        self.last_commit_at = 0.0
        self.wallet = Wallet(key, self) if key else None
        self.cons = Tendermint(key, self.chain, _Hooks(self)) if key else None
        if data_dir:
            os.makedirs(data_dir, exist_ok=True)
            self._load()

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        if self.cons:
            self.cons.start(self.state.height + 1)
        self._status_tick()

    def stop(self):
        self.alive = False
        if self.cons:
            self.cons.stopped = True

    def _status_tick(self):
        if not self.alive:
            return
        self.net.broadcast(self.name, {"t": "status", "height": self.state.height})
        self.clock.schedule(STATUS_EVERY, self._status_tick)

    def now_ms(self):
        return int(self.clock.now() * 1000)

    # ---------------------------------------------------------------- persistence
    @property
    def chain_file(self):
        return os.path.join(self.data_dir, "blocks.jsonl")

    def _load(self):
        if not os.path.exists(self.chain_file):
            return
        with open(self.chain_file, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                if not line.strip():
                    continue
                rec = json.loads(line)
                if not self._accept(rec["block"], rec["commit"], persist=False):
                    raise ValueError(f"{self.chain_file} line {n}: invalid block or commit, refusing to start")

    def _persist(self, block, commit):
        if self.data_dir:
            with open(self.chain_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({"block": block, "commit": commit}, separators=(",", ":")) + "\n")

    # ---------------------------------------------------------------- blocks
    def validate(self, block):
        """New state if `block` is a valid next block, else None."""
        hd = block.get("header", {}) if isinstance(block, dict) else {}
        if isinstance(hd.get("time"), int) and hd["time"] > self.now_ms() + MAX_DRIFT * 1000:
            self.log(self.name, "invalid block: time too far in the future")
            return None
        nxt = self.state.copy()
        try:
            nxt.apply_block(block)
        except BlockError as e:
            self.log(self.name, "invalid block:", e)
            return None
        return nxt

    def build_block(self, h):
        if h != self.state.height + 1:
            return None
        txs = self._select(self.state.p["max_txs"])
        t = max(self.now_ms(), self.state.d["time"] + 1)
        return make_block(self.state, txs, self.key.pub, t)

    def _select(self, limit, drop=False):
        """Pick mempool txs that apply cleanly, in nonce order per sender."""
        trial = self.state.copy()
        trial.begin_block(self.state.height + 1, self.state.last_hash)
        picked = []
        for tid, tx in sorted(self.mempool.items(), key=lambda kv: (kv[1]["from"], kv[1]["nonce"])):
            if len(picked) >= limit:
                break
            nonce = trial.account(address(tx["from"]))["nonce"]
            if tx["nonce"] <= nonce:
                if drop:
                    self.mempool.pop(tid, None)
                continue
            if tx["nonce"] > nonce + 1:
                continue  # wait for the gap to fill
            try:
                trial.apply_tx(tx)
                picked.append(tx)
            except TxError as e:
                if drop:
                    self.mempool.pop(tid, None)
                    self.rejected[tid] = str(e)
        return picked

    def _accept(self, block, commit, persist=True):
        if not verify_commit(self.chain, self.state.validators, block, commit):
            return False
        nxt = self.state.copy()
        try:
            nxt.apply_block(block)
        except BlockError as e:
            self.log(self.name, "committed block failed to apply:", e)
            return False
        self.state = nxt
        self.blocks.append((block, commit))
        if persist:
            self._persist(block, commit)
        for tx in block["txs"]:
            self.mempool.pop(tx_id(tx), None)
        return True

    def commit(self, block, commit, origin="consensus"):
        if block["header"]["height"] != self.state.height + 1:
            return False
        if not self._accept(block, commit):
            return False
        self.last_commit_at = self.clock.now()
        self.log(self.name, f"committed #{self.state.height} ({len(block['txs'])} txs) via {origin}")
        self._select(10 ** 9, drop=True)
        if self.cons:
            self.cons.decided, self.cons.stopped = True, False  # old height is over
            h = self.state.height + 1
            self.clock.schedule(self.block_gap, lambda: self._next_height(h))
        if origin == "consensus":
            self.net.broadcast(self.name, {"t": "commit", "block": block, "commit": commit})
        for fn in list(self.listeners):
            fn(self, block)
        if self.wallet:
            self.wallet.on_block()
        nxt = self.pending_commits.pop(self.state.height + 1, None)
        if nxt:
            self.commit(*nxt, origin="sync")
        return True

    def _next_height(self, h):
        if not (self.alive and self.cons and self.state.height + 1 == h and self.cons.h < h):
            return
        if self.idle_gap and not self.has_work() and self.clock.now() - self.last_commit_at < self.idle_gap:
            self.clock.schedule(0.5, lambda: self._next_height(h))   # quiet hotel: no empty blocks
            return
        self.cons.start(h)

    def has_work(self):
        """Is any mempool tx ready to go into the next block?"""
        for tx in self.mempool.values():
            if tx["nonce"] == self.state.account(address(tx["from"]))["nonce"] + 1:
                return True
        return False

    # ---------------------------------------------------------------- transactions
    def submit(self, tx, relay=True):
        """Add a tx to the mempool after stateless checks; returns an error string or None."""
        try:
            check_form(tx, self.chain, self.state.bits_for(tx.get("type")))
        except TxError as e:
            return str(e)
        tid = tx_id(tx)
        if tid in self.mempool:
            return None
        if tx["nonce"] <= self.state.account(address(tx["from"]))["nonce"]:
            return "already used nonce"
        if len(self.mempool) >= MEMPOOL_MAX:
            return "mempool full"
        self.mempool[tid] = tx
        if relay:
            self.net.broadcast(self.name, {"t": "tx", "tx": tx})
        return None

    # ---------------------------------------------------------------- network
    def receive(self, src, msg):
        if not self.alive or not isinstance(msg, dict):
            return
        t = msg.get("t")
        try:
            if t == "tx":
                self.submit(msg.get("tx"), relay=False)
            elif t in ("proposal", "prevote", "precommit"):
                h = msg.get("h")
                if isinstance(h, int) and h <= self.state.height:
                    self._send_commit(src, h)
                elif isinstance(h, int) and h > self.state.height + 1:
                    self._ask_sync(src)
                if self.cons:
                    self.cons.on_message(msg)
                    if h == self.state.height + 1 and self.cons.h < h and self.alive:
                        self.cons.start(h)   # someone already works on the next block: join now
            elif t == "commit":
                self._on_commit(src, msg.get("block"), msg.get("commit"))
            elif t == "status":
                h = msg.get("height")
                if isinstance(h, int):
                    if h > self.state.height:
                        self._ask_sync(src)
                    elif h < self.state.height:
                        self._send_commit(src, h + 1)
            elif t == "sync":
                frm = msg.get("from")
                if isinstance(frm, int) and frm >= 1:
                    for hh in range(frm, min(frm + 20, self.state.height + 1)):
                        self._send_commit(src, hh, force=True)
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            self.log(self.name, f"bad message from {src}: {e}")

    def _on_commit(self, src, block, commit):
        if not isinstance(block, dict) or not isinstance(commit, dict):
            return
        h = block.get("header", {}).get("height")
        if not isinstance(h, int) or h <= self.state.height:
            return
        if h == self.state.height + 1:
            if self.cons:
                self.cons.stopped = True  # stop voting on a height that is already decided
            if not self.commit(block, commit, origin="sync"):
                if self.cons and self.cons.h == h:
                    self.cons.stopped = False
        elif h <= self.state.height + 200:
            self.pending_commits[h] = (block, commit)
            self._ask_sync(src)

    def _send_commit(self, dst, h, force=False):
        if not 1 <= h <= len(self.blocks):
            return
        key = (dst, h)
        now = self.clock.now()
        if not force and now - self._last_sync.get(key, -99) < 1.0:
            return
        self._last_sync[key] = now
        block, commit = self.blocks[h - 1]
        self.net.send(self.name, dst, {"t": "commit", "block": block, "commit": commit})

    def _ask_sync(self, dst):
        key = (dst, "ask")
        now = self.clock.now()
        if now - self._last_sync.get(key, -99) < 1.0:
            return
        self._last_sync[key] = now
        self.net.send(self.name, dst, {"t": "sync", "from": self.state.height + 1})

    def on_evidence(self, a, b):
        k = (a["pub"], a["kind"], a["h"], a["r"])
        if k in self.evidence_seen or not self.wallet:
            return
        self.evidence_seen.add(k)
        self.log(self.name, f"caught double-signing by {a['pub'][:8]} at h{a['h']} r{a['r']}")
        self.wallet.send("evidence", {"a": a, "b": b})


class _Hooks:
    def __init__(self, node):
        self.n = node

    def validators(self):
        return self.n.state.validators

    def propose(self, h):
        return self.n.build_block(h)

    def valid(self, block):
        return self.n.validate(block) is not None

    def decide(self, block, commit):
        self.n.commit(block, commit, origin="consensus")

    def broadcast(self, msg):
        self.n.net.broadcast(self.n.name, msg)

    def schedule(self, delay, fn):
        self.n.clock.schedule(delay, fn)

    def evidence(self, a, b):
        self.n.on_evidence(a, b)


class Wallet:
    """Signs and sends txs for one key, keeping nonces in order and re-sending lost ones."""

    RESEND_BLOCKS = 3

    def __init__(self, key, node):
        self.key, self.node = key, node
        self.pending = {}      # nonce -> [tx, height sent]
        self.failed = []       # (type, body, reason)
        self.sent = 0

    @property
    def address(self):
        return self.key.address

    def balance(self):
        return self.node.state.account(self.key.address)["balance"]

    def send(self, type_, body):
        st = self.node.state
        n = max([st.account(self.key.address)["nonce"]] + list(self.pending)) + 1
        tx = make(self.key, st.chain, type_, n, body, st.bits_for(type_))
        self.pending[n] = [tx, st.height]
        self.sent += 1
        err = self.node.submit(tx)
        if err:
            self.node.log(self.node.name, f"tx refused locally: {err}")
        return tx

    def on_block(self):
        st = self.node.state
        done = st.account(self.key.address)["nonce"]
        for n in [n for n in self.pending if n <= done]:
            del self.pending[n]
        if not self.pending:
            return
        low = min(self.pending)
        tx, at = self.pending[low]
        tid = tx_id(tx)
        if tid in self.node.rejected:
            # the network refused it for good: renumber everything after it
            self.failed.append((tx["type"], tx["body"], self.node.rejected[tid]))
            if "already decided" not in self.node.rejected[tid]:   # a late vote is normal, not news
                self.node.log(self.node.name, f"{tx['type']} rejected: {self.node.rejected[tid]}")
            rest = [self.pending[n][0] for n in sorted(self.pending) if n > low]
            self.pending = {}
            for old in rest:
                self.node.mempool.pop(tx_id(old), None)
                self.send(old["type"], old["body"])
            return
        if st.height - at >= self.RESEND_BLOCKS:
            for n in sorted(self.pending):
                self.pending[n][1] = st.height
                self.node.net.broadcast(self.node.name, {"t": "tx", "tx": self.pending[n][0]})
                self.node.mempool.setdefault(tx_id(self.pending[n][0]), self.pending[n][0])
