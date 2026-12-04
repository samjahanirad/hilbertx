"""The hotel's rules: a deterministic state machine.

Every node runs exactly this code on exactly the same blocks, so every honest node ends with the
same state, and the SHA-256 of that state (the `state_root`) is written into the next block header.
If one node computed anything differently, its root would differ and the network would see it.

Who is who
* Guest         - any account. Checks a video in: gets the next room number (#1, #2 ... never a gap).
* Housekeeper   - any account that archives rooms: downloads the video, keeps a copy, publishes
                  where it can be fetched, and later proves it still has it. Earns keys.
* Receptionist  - a validator. Checks each archive (SHA-256 + Merkle root + video format +
                  description) and votes. >2/3 of receptionist power decides. They also run
                  the BFT consensus that orders blocks (consensus.py).
* Keys          - what housekeeping earns. Spent on a "stay" (network access beyond the free tier)
                  or transferred. Later they can be bridged to TON; nothing here depends on it.
"""
import copy
import re
import unicodedata

from . import merkle
from .crypto import H, address, obj_hash, unb64
from .tx import ADDR, HEX64, TxError, check_form, is_int, is_pub, tx_id, vote_ok

DEFAULT_PARAMS = {
    "pow_bits": 8,               # hashcash on every tx (about 256 hashes)
    "checkin_pow_bits": 14,      # checking a video in costs more work (about 16k hashes)
    "free_checkins": 3,          # check-ins per account without a stay
    "reward_archive": 10,        # keys for an archive the receptionists accept
    "reward_proof": 1,           # keys for each storage proof
    "reward_attest": 1,          # keys for a receptionist vote
    "replicas": 3,               # how many housekeepers may hold one room
    "max_attempts": 3,           # archive attempts per housekeeper per room
    "epoch_blocks": 20,          # one storage challenge per archive per epoch
    "max_misses": 2,             # epochs without proof before an archive counts as lost
    "stay_blocks_per_key": 100,  # access bought with one key
    "max_size": 2_000_000_000,
    "desc_min": 10,
    "desc_max": 280,
    "max_txs": 500,
    "max_validator_power": 1000,
}
VIDEO_MIMES = ("video/mp4", "video/quicktime", "video/webm", "video/x-matroska")
LOCATION_SCHEMES = ("file://", "http://", "https://", "tg://")
BIDI = {chr(c) for c in list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A))}


class BlockError(Exception):
    pass


# ---------------------------------------------------------------- shared rules
def description_problem(text, p=DEFAULT_PARAMS):
    """None if the description is acceptable, else the reason. Same answer on every node."""
    if not isinstance(text, str):
        return "description must be text"
    if text != text.strip():
        return "description has spaces at the start or end"
    if len(text) < p["desc_min"]:
        return f"description too short (min {p['desc_min']} characters)"
    if len(text) > p["desc_max"]:
        return f"description too long (max {p['desc_max']} characters)"
    for c in text:
        cat = unicodedata.category(c)
        if (cat in ("Cc", "Co", "Cs", "Cn") and c != "\n") or c in BIDI:
            return "description has hidden or control characters"
    if len(re.findall(r"[^\W\d_]{2,}", text)) < 2:
        return "description needs at least 2 real words"
    if len(set(text.lower())) < 5:
        return "description is too repetitive"
    if re.fullmatch(r"(\S+://\S+\s*)+", text):
        return "description cannot be only links"
    return None


def location_problem(loc):
    if not isinstance(loc, str) or not 8 <= len(loc) <= 500:
        return "bad location"
    if not loc.startswith(LOCATION_SCHEMES):
        return "location must start with " + ", ".join(LOCATION_SCHEMES)
    if any(c.isspace() or unicodedata.category(c) == "Cc" for c in loc):
        return "location has spaces or control characters"
    return None


def challenge(seed_hex, claim_id, chunks):
    """Which 1 KiB chunk a housekeeper must reveal this epoch. Unknown until the epoch's seed
    (a block hash) exists, so it cannot be prepared in advance."""
    return int.from_bytes(H(bytes.fromhex(seed_hex), b"|", claim_id.encode()), "big") % chunks


def _need(body, keys):
    if set(body) != set(keys):
        raise TxError("body must have exactly: " + ", ".join(sorted(keys)))


# ---------------------------------------------------------------- the hotel
class Hotel:
    def __init__(self, genesis):
        check_genesis(genesis)
        gh = obj_hash(genesis)
        p = dict(DEFAULT_PARAMS)
        p.update(genesis.get("params", {}))
        self.genesis_hash = gh
        self.cur = 1
        self.d = {
            "chain": genesis["chain_id"], "height": 0, "last": gh, "time": genesis["time"], "params": p,
            "validators": {v["pub"]: v["power"] for v in genesis["validators"]},
            "names": {v["pub"]: v.get("name", "") for v in genesis["validators"]},
            "accounts": {}, "supply": 0, "rooms": [], "sha": {}, "claims": {},
            "proposals": {}, "updates": {}, "evidence": {},
            "epoch": {"n": 0, "start": 0, "seed": gh, "proved": {}},
        }
        for addr, bal in sorted(genesis.get("accounts", {}).items()):
            self._acct(addr)["balance"] += bal
            self.d["supply"] += bal

    # ---- reading
    @property
    def p(self):
        return self.d["params"]

    @property
    def chain(self):
        return self.d["chain"]

    @property
    def height(self):
        return self.d["height"]

    @property
    def last_hash(self):
        return self.d["last"]

    @property
    def validators(self):
        return self.d["validators"]

    def total_power(self):
        return sum(self.validators.values())

    def root(self):
        return obj_hash(self.d)

    def copy(self):
        new = Hotel.__new__(Hotel)
        new.genesis_hash, new.cur, new.d = self.genesis_hash, self.cur, copy.deepcopy(self.d)
        return new

    def account(self, addr):
        return self.d["accounts"].get(addr, {"balance": 0, "nonce": 0, "stay_until": 0, "checkins": 0})

    def has_access(self, addr):
        return self.account(addr)["stay_until"] >= self.height

    def room(self, number):
        if not is_int(number) or not 1 <= number <= len(self.d["rooms"]):
            return None
        return self.d["rooms"][number - 1]

    def room_by_sha(self, sha):
        n = self.d["sha"].get(sha)
        return self.room(n) if n else None

    def claim(self, cid):
        return self.d["claims"].get(cid)

    def locations(self, number):
        r = self.room(number)
        if not r:
            return []
        return [self.d["claims"][c]["location"] for c in r["archives"]
                if self.d["claims"][c]["status"] == "accepted"]

    def bits_for(self, type_):
        return self.p["checkin_pow_bits"] if type_ == "checkin" else self.p["pow_bits"]

    # ---- writing helpers
    def _acct(self, addr):
        return self.d["accounts"].setdefault(addr, {"balance": 0, "nonce": 0, "stay_until": 0, "checkins": 0})

    def _mint(self, addr, n):
        if n > 0:
            self._acct(addr)["balance"] += n
            self.d["supply"] += n

    def _room_status(self, room):
        st = [self.d["claims"][c]["status"] for c in room["archives"]]
        room["status"] = "archived" if "accepted" in st else ("lost" if "lost" in st else "waiting")

    # ---- transactions
    def apply_tx(self, tx):
        """Check one transaction against the current state and apply it, or raise TxError.
        Handlers do every check before the first change, so a failed tx changes nothing."""
        check_form(tx, self.chain, self.bits_for(tx.get("type") if isinstance(tx, dict) else None))
        sender = address(tx["from"])
        expected = self.account(sender)["nonce"] + 1
        if tx["nonce"] != expected:
            raise TxError(f"bad nonce (expected {expected})")
        getattr(self, "_tx_" + tx["type"])(tx, sender, tx["body"])
        self._acct(sender)["nonce"] += 1

    def _tx_checkin(self, tx, sender, b):
        p = self.p
        _need(b, ("sha256", "root", "size", "mime", "description", "source"))
        if not (isinstance(b["sha256"], str) and HEX64.match(b["sha256"])):
            raise TxError("bad sha256")
        if not (isinstance(b["root"], str) and HEX64.match(b["root"])):
            raise TxError("bad merkle root")
        if not is_int(b["size"]) or not 1 <= b["size"] <= p["max_size"]:
            raise TxError("bad size")
        if b["mime"] not in VIDEO_MIMES:
            raise TxError("only videos can check in")
        prob = description_problem(b["description"], p) or location_problem(b["source"])
        if prob:
            raise TxError(prob)
        if b["sha256"] in self.d["sha"]:
            raise TxError(f"this video is already in room #{self.d['sha'][b['sha256']]}")
        a = self.account(sender)
        if a["checkins"] >= p["free_checkins"] and a["stay_until"] < self.cur:
            raise TxError("free check-ins used up: buy a stay with keys")
        n = len(self.d["rooms"]) + 1
        self.d["rooms"].append({
            "number": n, "sha256": b["sha256"], "root": b["root"], "size": b["size"],
            "chunks": merkle.chunk_count(b["size"]), "mime": b["mime"], "description": b["description"],
            "source": b["source"], "guest": sender, "height": self.cur, "status": "waiting", "archives": []})
        self.d["sha"][b["sha256"]] = n
        self._acct(sender)["checkins"] += 1

    def _tx_archive(self, tx, sender, b):
        _need(b, ("room", "location", "description"))
        room = self.room(b["room"])
        if not room:
            raise TxError("no such room")
        if sender == room["guest"]:
            raise TxError("a guest cannot archive their own room")
        mine = [self.d["claims"][c] for c in room["archives"] if self.d["claims"][c]["housekeeper"] == sender]
        if any(c["status"] in ("pending", "accepted") for c in mine):
            raise TxError("you already hold this room")
        if len(mine) >= self.p["max_attempts"]:
            raise TxError("too many attempts for this room")
        active = [c for c in room["archives"] if self.d["claims"][c]["status"] in ("pending", "accepted")]
        if len(active) >= self.p["replicas"]:
            raise TxError("this room already has enough housekeepers")
        prob = location_problem(b["location"]) or description_problem(b["description"], self.p)
        if prob:
            raise TxError(prob)
        cid = f"{room['number']}-{len(room['archives']) + 1}"
        self.d["claims"][cid] = {
            "id": cid, "room": room["number"], "housekeeper": sender, "location": b["location"],
            "description": b["description"], "height": self.cur, "status": "pending", "votes": {},
            "accepted_at": 0, "misses": 0, "proofs": 0}
        room["archives"].append(cid)

    def _tx_attest(self, tx, sender, b):
        _need(b, ("claim", "valid", "reason"))
        pub = tx["from"]
        if not self.validators.get(pub):
            raise TxError("only receptionists can attest")
        c = self.d["claims"].get(b["claim"]) if isinstance(b["claim"], str) else None
        if not c:
            raise TxError("no such archive claim")
        if c["status"] != "pending":
            raise TxError("this claim is already decided")
        if pub in c["votes"]:
            raise TxError("you already voted on this claim")
        if not isinstance(b["valid"], bool) or not isinstance(b["reason"], str) or len(b["reason"]) > 120:
            raise TxError("bad vote")
        c["votes"][pub] = [b["valid"], b["reason"]]
        self._mint(sender, self.p["reward_attest"])
        total = self.total_power()
        yes = sum(self.validators.get(v, 0) for v, (ok, _) in c["votes"].items() if ok)
        no = sum(self.validators.get(v, 0) for v, (ok, _) in c["votes"].items() if not ok)
        if 3 * yes > 2 * total:
            c["status"], c["accepted_at"] = "accepted", self.cur
            self._mint(c["housekeeper"], self.p["reward_archive"])
        elif 3 * no >= total:  # >2/3 "valid" is now impossible
            c["status"] = "rejected"
        self._room_status(self.room(c["room"]))

    def _tx_proof(self, tx, sender, b):
        _need(b, ("claim", "epoch", "index", "chunk", "path"))
        c = self.d["claims"].get(b["claim"]) if isinstance(b["claim"], str) else None
        ep = self.d["epoch"]
        if not c or c["status"] != "accepted" or c["housekeeper"] != sender:
            raise TxError("not your accepted archive")
        if b["epoch"] != ep["n"] or ep["seed"] is None:
            raise TxError("wrong epoch")
        if c["accepted_at"] > ep["start"]:
            raise TxError("no proof due yet for this archive")
        if c["id"] in ep["proved"]:
            raise TxError("already proved this epoch")
        room = self.room(c["room"])
        if b["index"] != challenge(ep["seed"], c["id"], room["chunks"]):
            raise TxError("wrong chunk index")
        if not isinstance(b["path"], list) or len(b["path"]) > 64 or not isinstance(b["chunk"], str):
            raise TxError("bad proof")
        try:
            chunk = unb64(b["chunk"])
        except Exception:
            raise TxError("bad chunk encoding")
        if not merkle.verify_chunk(chunk, b["index"], room["chunks"], b["path"], room["root"]):
            raise TxError("proof does not match the room's Merkle root")
        ep["proved"][c["id"]] = self.cur
        c["proofs"] += 1
        self._mint(sender, self.p["reward_proof"])

    def _tx_stay(self, tx, sender, b):
        _need(b, ("keys",))
        a = self.account(sender)
        if not is_int(b["keys"]) or not 1 <= b["keys"] <= a["balance"]:
            raise TxError("not enough keys")
        a = self._acct(sender)
        a["balance"] -= b["keys"]
        self.d["supply"] -= b["keys"]
        a["stay_until"] = max(a["stay_until"], self.cur) + b["keys"] * self.p["stay_blocks_per_key"]

    def _tx_transfer(self, tx, sender, b):
        _need(b, ("to", "amount"))
        if not (isinstance(b["to"], str) and ADDR.match(b["to"])) or b["to"] == sender:
            raise TxError("bad recipient")
        if not is_int(b["amount"]) or not 1 <= b["amount"] <= self.account(sender)["balance"]:
            raise TxError("not enough keys")
        self._acct(sender)["balance"] -= b["amount"]
        self._acct(b["to"])["balance"] += b["amount"]

    def _tx_govern(self, tx, sender, b):
        """Add, re-weight or remove a receptionist: needs votes from >2/3 of current power."""
        _need(b, ("pub", "power", "name"))
        if not self.validators.get(tx["from"]):
            raise TxError("only receptionists can govern")
        if not is_pub(b["pub"]) or not is_int(b["power"]) or not 0 <= b["power"] <= self.p["max_validator_power"]:
            raise TxError("bad proposal")
        if not isinstance(b["name"], str) or len(b["name"]) > 40:
            raise TxError("bad name")
        pid = obj_hash(b)
        prop = self.d["proposals"].get(pid, {"body": b, "votes": []})
        if tx["from"] in prop["votes"]:
            raise TxError("already voted for this proposal")
        prop["votes"].append(tx["from"])
        yes = sum(self.validators.get(v, 0) for v in prop["votes"])
        if 3 * yes > 2 * self.total_power():
            self.d["updates"][b["pub"]] = [b["power"], b["name"]]
            self.d["proposals"].pop(pid, None)
        else:
            self.d["proposals"][pid] = prop

    def _tx_evidence(self, tx, sender, b):
        """Proof that a receptionist signed two different things for the same step: slashing."""
        _need(b, ("a", "b"))
        va, vb = b["a"], b["b"]
        if not (isinstance(va, dict) and isinstance(vb, dict)):
            raise TxError("bad evidence")
        same = all(va.get(k) == vb.get(k) for k in ("kind", "h", "r", "pub"))
        if not same or va.get("id") == vb.get("id"):
            raise TxError("votes do not conflict")
        if not (vote_ok(self.chain, va) and vote_ok(self.chain, vb)):
            raise TxError("bad vote signature")
        if va["h"] > self.cur:
            raise TxError("evidence from the future")
        pub = va["pub"]
        key = f"{pub}|{va['kind']}|{va['h']}|{va['r']}"
        if key in self.d["evidence"]:
            raise TxError("evidence already used")
        if not self.validators.get(pub):
            raise TxError("not a current receptionist")
        self.d["evidence"][key] = self.cur
        self.d["updates"][pub] = [0, self.d["names"].get(pub, "")]
        addr = address(pub)
        burn = self.account(addr)["balance"] // 2
        if burn:
            self._acct(addr)["balance"] -= burn
            self.d["supply"] -= burn

    # ---- blocks
    def begin_block(self, height, prev):
        self.cur = height
        if self.d["epoch"]["seed"] is None:
            self.d["epoch"]["seed"] = prev

    def end_block(self):
        d, p = self.d, self.p
        # receptionist changes take effect from the next block; never leave the hotel empty
        for pub in sorted(d["updates"]):
            power, name = d["updates"][pub]
            vals = dict(d["validators"])
            if power:
                vals[pub] = power
            else:
                vals.pop(pub, None)
            if vals:
                d["validators"] = vals
                d["names"][pub] = name or d["names"].get(pub, "")
        d["updates"] = {}
        # storage-proof epoch settlement
        if self.cur % p["epoch_blocks"] == 0:
            ep = d["epoch"]
            for cid in sorted(d["claims"]):
                c = d["claims"][cid]
                if c["status"] != "accepted" or c["accepted_at"] > ep["start"]:
                    continue
                if cid in ep["proved"]:
                    c["misses"] = 0
                else:
                    c["misses"] += 1
                    if c["misses"] >= p["max_misses"]:
                        c["status"] = "lost"
                        self._room_status(self.room(c["room"]))
            d["epoch"] = {"n": ep["n"] + 1, "start": self.cur, "seed": None, "proved": {}}
        d["height"] = self.cur

    def apply_block(self, block):
        """Apply a whole block or raise BlockError. Call on a copy: a failed block leaves junk."""
        try:
            hd, txs = block["header"], block["txs"]
            if set(hd) != {"chain", "height", "time", "prev", "state_root", "txs_root", "proposer", "validators"}:
                raise BlockError("bad header")
            if hd["chain"] != self.chain or hd["height"] != self.height + 1 or hd["prev"] != self.last_hash:
                raise BlockError("block does not extend this chain")
            if hd["state_root"] != self.root():
                raise BlockError("state root mismatch")
            if hd["validators"] != obj_hash(self.validators) or hd["proposer"] not in self.validators:
                raise BlockError("wrong receptionist set")
            if not is_int(hd["time"]) or hd["time"] <= self.d["time"]:
                raise BlockError("time must move forward")
            if not isinstance(txs, list) or len(txs) > self.p["max_txs"] or hd["txs_root"] != txs_root(txs):
                raise BlockError("bad transaction list")
        except (KeyError, TypeError) as e:
            raise BlockError(f"malformed block ({e})")
        self.begin_block(hd["height"], hd["prev"])
        for i, tx in enumerate(txs):
            try:
                self.apply_tx(tx)
            except TxError as e:
                raise BlockError(f"tx {i}: {e}")
        self.end_block()
        self.d["time"] = hd["time"]
        self.d["last"] = block_id(block)


def txs_root(txs):
    try:
        leaves = [merkle.leaf_hash(bytes.fromhex(tx_id(t))) for t in txs]
    except (KeyError, TypeError):
        return None
    return merkle.root(leaves).hex()


def block_id(block):
    return obj_hash(block["header"])


def make_block(state, txs, proposer, time):
    return {"header": {"chain": state.chain, "height": state.height + 1, "time": time,
                       "prev": state.last_hash, "state_root": state.root(), "txs_root": txs_root(txs),
                       "proposer": proposer, "validators": obj_hash(state.validators)},
            "txs": txs}


def check_genesis(g):
    if not isinstance(g, dict) or not isinstance(g.get("chain_id"), str) or not is_int(g.get("time")):
        raise ValueError("genesis needs chain_id and integer time")
    vals = g.get("validators")
    if not isinstance(vals, list) or not vals:
        raise ValueError("genesis needs receptionists")
    pubs = [v.get("pub") for v in vals]
    if len(set(pubs)) != len(pubs) or not all(is_pub(p) for p in pubs):
        raise ValueError("bad receptionist keys")
    if not all(is_int(v.get("power")) and v["power"] > 0 for v in vals):
        raise ValueError("receptionist power must be positive")
    for addr, bal in g.get("accounts", {}).items():
        if not ADDR.match(addr) or not is_int(bal) or bal < 0:
            raise ValueError("bad genesis account")
    unknown = set(g.get("params", {})) - set(DEFAULT_PARAMS)
    if unknown:
        raise ValueError(f"unknown params {sorted(unknown)}")
