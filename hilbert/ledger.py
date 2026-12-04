"""The Hilbertx ledger: an append-only, hash-chained, signed list of entries.

Like a blockchain with one block per entry:
  entry.hash = sha256(canonical JSON of the entry without 'hash' and 'sig')
  entry.prev = hash of the entry before it   (so nothing can be changed or removed)
  entry.sig  = Ed25519 signature of entry.hash by the signer

Signers:
  'genesis'  - the network owner key (kept offline). Signs the genesis entry and
               node certificates (which bots belong to the network).
  <node_id>  - a bot that holds a genesis-signed certificate. Signs media entries.

Entry kinds:
  genesis  {network, channel, genesis_pub, first_video_id}
  node     {cert: {node_id, bot, pub, rank}, cert_sig}       cert signed by genesis
  revoke   {cert: {revoke: node_id}, cert_sig}                 cert signed by genesis
  media    {video_id, code, sha256, sha256_wm, size, duration, archive_msg,
            file_unique_id, submitter, caption, inbox}

Video IDs are sequential with no gaps (like room numbers): seeing #102 and #104
proves #103 exists. Codes are derived from the video's SHA-256, so anyone holding
the file can recompute and check them.

The working copy is ledger.jsonl (one entry per line). Hilbert_Ledger.xlsx is the
same data as one plain sheet; it can be imported back and is verified on import.
"""
import base64
import json
import os
import time

from .crypto import canon, sha256_hex, unb64, verify, verify_obj, fingerprint

VERSION = 1
CODE_LEN = 7
XLSX_COLUMNS = ["index", "kind", "video_id", "code", "sha256", "sha256_wm", "ts",
                "signer", "node_bot", "archive_msg", "size", "duration",
                "caption", "prev", "hash", "sig", "data"]


class LedgerError(Exception):
    pass


def entry_hash(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k not in ("hash", "sig")}
    return sha256_hex(canon(body).encode())


def derive_code(sha256: str, taken) -> str:
    """Short public code from the media hash. Lengthens only on a collision."""
    b32 = base64.b32encode(bytes.fromhex(sha256)).decode().rstrip("=")
    n = CODE_LEN
    while b32[:n] in taken:
        n += 1
    return b32[:n]


class State:
    """Everything a verifier needs to check the next entry."""

    def __init__(self):
        self.genesis_pub = None
        self.genesis_hash = None
        self.network = None
        self.channel = None
        self.first_video_id = 1
        self.nodes = {}          # node_id -> {bot, pub, rank, revoked}
        self.next_video_id = None
        self.codes = {}          # code -> index
        self.shas = {}           # sha256 (original or watermarked) -> index
        self.vids = {}           # video_id -> index
        self.inbox = {}          # inbox ref -> index
        self.head_hash = None
        self.length = 0

    def signer_pub(self, signer, ts=None):
        if signer == "genesis":
            return self.genesis_pub
        n = self.nodes.get(signer)
        if not n or n["revoked"]:
            return None
        return n["pub"]

    def apply(self, e: dict, check=True):
        """Check entry e against the state (if check) and then apply it."""
        i = self.length
        if check:
            if e.get("v") != VERSION:
                raise LedgerError(f"#{i}: unknown version {e.get('v')}")
            if e.get("index") != i:
                raise LedgerError(f"#{i}: index is {e.get('index')}, expected {i}")
            if e.get("prev") != self.head_hash:
                raise LedgerError(f"#{i}: prev hash does not link to the entry before")
            if e.get("hash") != entry_hash(e):
                raise LedgerError(f"#{i}: hash mismatch - entry was altered")
        kind = e.get("kind")
        if i == 0:
            if kind != "genesis" or e.get("signer") != "genesis":
                raise LedgerError("#0 must be the genesis entry")
            self.genesis_pub = e["genesis_pub"]
        elif kind == "genesis":
            raise LedgerError(f"#{i}: second genesis entry")
        pub = self.signer_pub(e.get("signer"))
        if check:
            if not pub:
                raise LedgerError(f"#{i}: signer '{e.get('signer')}' is not a member of this network")
            if not verify(pub, bytes.fromhex(e["hash"]), e.get("sig", "")):
                raise LedgerError(f"#{i}: bad signature by '{e.get('signer')}' - forged entry")

        if kind == "genesis":
            self.genesis_hash = e["hash"]
            self.network = e["network"]
            self.channel = e.get("channel")
            self.first_video_id = int(e.get("first_video_id", 1))
            self.next_video_id = self.first_video_id
        elif kind in ("node", "revoke"):
            cert = e.get("cert") or {}
            if check and not verify_obj(self.genesis_pub, cert, e.get("cert_sig", "")):
                raise LedgerError(f"#{i}: certificate not signed by the genesis key")
            if kind == "node":
                if check and cert.get("node_id") in self.nodes:
                    raise LedgerError(f"#{i}: node id {cert.get('node_id')} already exists")
                self.nodes[cert["node_id"]] = {"bot": cert["bot"], "pub": cert["pub"],
                                               "rank": int(cert["rank"]), "revoked": False,
                                               "index": i}
            else:
                if cert.get("revoke") in self.nodes:
                    self.nodes[cert["revoke"]]["revoked"] = True
        elif kind == "media":
            if check:
                if e.get("signer") == "genesis":
                    raise LedgerError(f"#{i}: media must be signed by a node")
                if e.get("video_id") != self.next_video_id:
                    raise LedgerError(f"#{i}: video id {e.get('video_id')} breaks the sequence "
                                      f"(expected {self.next_video_id})")
                if e["sha256"] in self.shas or e.get("sha256_wm") in self.shas:
                    raise LedgerError(f"#{i}: media already archived (duplicate SHA-256)")
                if e.get("code") != derive_code(e["sha256"], self.codes):
                    raise LedgerError(f"#{i}: code does not match the media SHA-256")
                if e.get("inbox") and e["inbox"] in self.inbox:
                    raise LedgerError(f"#{i}: inbox item already processed")
            self.codes[e["code"]] = i
            self.shas[e["sha256"]] = i
            if e.get("sha256_wm"):
                self.shas[e["sha256_wm"]] = i
            self.vids[e["video_id"]] = i
            if e.get("inbox"):
                self.inbox[e["inbox"]] = i
            self.next_video_id = e["video_id"] + 1
        elif check:
            raise LedgerError(f"#{i}: unknown kind '{kind}'")
        self.head_hash = e["hash"]
        self.length += 1


def verify_chain(entries, expect_genesis=None) -> State:
    st = State()
    for e in entries:
        st.apply(e, check=True)
    if expect_genesis and st.genesis_hash != expect_genesis:
        raise LedgerError("this ledger belongs to a DIFFERENT network (genesis hash differs) - "
                          "it is not the official Hilbertx ledger")
    return st


class Ledger:
    def __init__(self, path, expect_genesis=None):
        self.path = path
        self.expect_genesis = expect_genesis
        self.entries = []
        self.state = State()
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        self.entries.append(json.loads(line))
            self.state = verify_chain(self.entries, expect_genesis)

    # ---------- reading ----------
    def __len__(self):
        return len(self.entries)

    @property
    def head(self):
        return self.entries[-1] if self.entries else None

    def by_video(self, vid):
        i = self.state.vids.get(int(vid))
        return self.entries[i] if i is not None else None

    def by_code(self, code):
        i = self.state.codes.get(code.strip().upper())
        return self.entries[i] if i is not None else None

    def by_sha(self, sha):
        i = self.state.shas.get(sha)
        return self.entries[i] if i is not None else None

    def by_inbox(self, ref):
        i = self.state.inbox.get(ref)
        return self.entries[i] if i is not None else None

    def find(self, query: str):
        q = query.strip().lstrip("#")
        if q.isdigit():
            return self.by_video(int(q))
        return self.by_code(q)

    def media_count(self):
        return len(self.state.vids)

    # ---------- writing ----------
    def make(self, kind, body, signer, key, ts=None):
        e = {"v": VERSION, "index": len(self.entries), "kind": kind,
             "ts": int(ts if ts is not None else time.time()),
             "prev": self.state.head_hash, "signer": signer}
        e.update(body)
        e["hash"] = entry_hash(e)
        e["sig"] = key.sign(bytes.fromhex(e["hash"]))
        return e

    def make_media(self, sha256, signer, key, ts=None, **fields):
        body = {"video_id": self.state.next_video_id,
                "code": derive_code(sha256, self.state.codes),
                "sha256": sha256}
        body.update(fields)
        return self.make("media", body, signer, key, ts)

    def append(self, e):
        """Verify then append. Raises LedgerError and changes nothing if invalid."""
        trial = _clone_state(self.state)
        trial.apply(e, check=True)
        if trial.length == 1 and self.expect_genesis and trial.genesis_hash != self.expect_genesis:
            raise LedgerError("genesis differs from the official network")
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(canon(e) + "\n")
        self.entries.append(e)
        self.state = trial

    def truncate(self, n):
        """Drop entries from index n on (only used to resolve a fork). Returns dropped."""
        dropped = self.entries[n:]
        self.entries = self.entries[:n]
        self.state = verify_chain(self.entries, self.expect_genesis)
        self._rewrite()
        return dropped

    def replace_all(self, entries):
        st = verify_chain(entries, self.expect_genesis)
        self.entries, self.state = list(entries), st
        self._rewrite()

    def _rewrite(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for e in self.entries:
                f.write(canon(e) + "\n")
        os.replace(tmp, self.path)

    # ---------- Excel ----------
    def export_xlsx(self, path):
        return export_xlsx(self.entries, self.state, path)

    def summary(self):
        st = self.state
        return {"network": st.network, "channel": st.channel,
                "genesis_hash": st.genesis_hash,
                "genesis_fingerprint": fingerprint(st.genesis_pub) if st.genesis_pub else None,
                "entries": st.length, "videos": len(st.vids),
                "last_video_id": st.next_video_id - 1 if st.next_video_id else None,
                "head_hash": st.head_hash,
                "nodes": {k: {"bot": v["bot"], "rank": v["rank"], "revoked": v["revoked"],
                              "fingerprint": fingerprint(v["pub"])} for k, v in st.nodes.items()}}


def _clone_state(st: State) -> State:
    c = State()
    c.__dict__.update({k: (dict(v) if isinstance(v, dict) else v) for k, v in st.__dict__.items()})
    c.nodes = {k: dict(v) for k, v in st.nodes.items()}
    return c


def export_xlsx(entries, state, path):
    """Plain Excel: one sheet, header row, no styling. Column 'data' holds the exact
    signed entry, so the file can be imported back and fully re-verified."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Ledger"
    ws.append(XLSX_COLUMNS)
    for e in entries:
        node_bot = ""
        if e.get("kind") == "node":
            node_bot = e["cert"]["bot"]
        elif e.get("signer") in state.nodes:
            node_bot = state.nodes[e["signer"]]["bot"]
        ws.append([e.get("index"), e.get("kind"), e.get("video_id"), e.get("code"),
                   e.get("sha256"), e.get("sha256_wm"),
                   time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(e.get("ts", 0))),
                   e.get("signer"), node_bot, e.get("archive_msg"), e.get("size"),
                   e.get("duration"), e.get("caption"), e.get("prev"), e.get("hash"),
                   e.get("sig"), canon(e)])
    tmp = path + ".tmp.xlsx"
    wb.save(tmp)
    os.replace(tmp, path)
    return path


def load_entries(path):
    """Read entries from a .jsonl or an exported .xlsx (any copy, from any channel)."""
    if path.lower().endswith(".xlsx"):
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True)
        try:
            rows = wb.active.iter_rows(values_only=True)
            header = list(next(rows))
            di = header.index("data")
            return [json.loads(r[di]) for r in rows if r and r[di]]
        finally:
            wb.close()
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]
