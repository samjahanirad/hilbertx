"""Transactions and signed consensus votes.

A transaction is a signed JSON object:

    {"chain": "<network id>", "type": "checkin", "from": "<Ed25519 public key>",
     "nonce": 7, "body": {...}, "pow": 18213, "sig": "<signature>"}

* chain  - replay protection between networks (a tx for a test net is invalid on the real one)
* nonce  - 1, 2, 3 ... per account; a tx can never be replayed or reordered on the same network
* pow    - hashcash: SHA-256(core|pow) must start with N zero bits, so flooding costs CPU
* sig    - Ed25519 over everything except the signature itself
"""
import base64
import re

from .crypto import canon, mine, obj_hash, pow_ok, verify

TYPES = ("checkin", "archive", "attest", "proof", "stay", "transfer", "govern", "evidence")
FIELDS = {"chain", "type", "from", "nonce", "body", "pow", "sig"}
MAX_TX_BYTES = 16384
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ADDR = re.compile(r"^hx[a-z2-7]{32}$")


class TxError(Exception):
    pass


def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def is_pub(x):
    if not isinstance(x, str) or len(x) != 44:
        return False
    try:
        return len(base64.b64decode(x.encode(), validate=True)) == 32
    except Exception:
        return False


def _core(tx):
    return {k: tx[k] for k in ("chain", "type", "from", "nonce", "body")}


def pow_prefix(tx) -> bytes:
    return canon(_core(tx))


def sign_bytes(tx) -> bytes:
    return canon(dict(_core(tx), pow=tx["pow"]))


def tx_id(tx) -> str:
    return obj_hash(dict(_core(tx), pow=tx["pow"]))


def make(key, chain, type_, nonce, body, bits):
    tx = {"chain": chain, "type": type_, "from": key.pub, "nonce": nonce, "body": body}
    tx["pow"] = mine(pow_prefix(tx), bits)
    tx["sig"] = key.sign(sign_bytes(tx))
    return tx


def check_form(tx, chain, bits):
    """Stateless checks: shape, network, size, proof-of-work and signature."""
    if not isinstance(tx, dict) or set(tx) != FIELDS:
        raise TxError("malformed transaction")
    if tx["chain"] != chain:
        raise TxError("wrong network (tx belongs to another chain)")
    if tx["type"] not in TYPES:
        raise TxError("unknown transaction type")
    if not is_int(tx["nonce"]) or tx["nonce"] < 1:
        raise TxError("bad nonce")
    if not isinstance(tx["body"], dict):
        raise TxError("bad body")
    if not is_pub(tx["from"]):
        raise TxError("bad sender key")
    if not isinstance(tx["sig"], str):
        raise TxError("bad signature")
    try:
        size = len(canon(tx))
    except (TypeError, ValueError):
        raise TxError("transaction is not plain JSON")
    if size > MAX_TX_BYTES:
        raise TxError("transaction too large")
    if not is_int(tx["pow"]) or not pow_ok(pow_prefix(tx), tx["pow"], bits):
        raise TxError("not enough proof-of-work")
    if not verify(tx["from"], sign_bytes(tx), tx["sig"]):
        raise TxError("bad signature")


# ---------------------------------------------------------------- consensus votes
VOTE_KINDS = ("proposal", "prevote", "precommit")


def vote_bytes(chain, kind, h, r, block_id, vr=None) -> bytes:
    obj = {"chain": chain, "kind": kind, "h": h, "r": r, "id": block_id}
    if kind == "proposal":
        obj["vr"] = vr
    return canon(obj)


def vote_ok(chain, v) -> bool:
    """Is `v` a well-formed vote/proposal correctly signed by v['pub']?"""
    try:
        if v["kind"] not in VOTE_KINDS or not is_pub(v["pub"]):
            return False
        if not (is_int(v["h"]) and is_int(v["r"]) and v["h"] >= 1 and v["r"] >= 0):
            return False
        if v["id"] is not None and not (isinstance(v["id"], str) and HEX64.match(v["id"])):
            return False
        vr = v.get("vr") if v["kind"] == "proposal" else None
        if v["kind"] == "proposal" and not (is_int(vr) and -1 <= vr < v["r"] and v["id"] is not None):
            return False
        return verify(v["pub"], vote_bytes(chain, v["kind"], v["h"], v["r"], v["id"], vr), v["sig"])
    except (KeyError, TypeError):
        return False
