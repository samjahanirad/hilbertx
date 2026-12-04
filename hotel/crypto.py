"""Cryptographic primitives for Hilbert's Hotel.

* SHA-256 everywhere (like Bitcoin).
* Ed25519 signatures (RFC 8032) for every participant.
* Canonical JSON (sorted keys, no whitespace, UTF-8) so all nodes hash the same bytes.
* Addresses = hash of the public key (like a Bitcoin address): "hx" + 32 base32 chars.
* Hashcash proof-of-work: a small CPU puzzle on every transaction, so spam costs real work.
"""
import base64
import hashlib
import json
import os

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


def canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def H(*parts: bytes) -> bytes:
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
    return h.digest()


def hx(*parts: bytes) -> str:
    return H(*parts).hex()


def obj_hash(obj) -> str:
    return hx(canon(obj))


def file_sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s.encode(), validate=True)


def address(pub_b64: str) -> str:
    """Account address = 'hx' + base32(SHA-256(public key))[:32]."""
    return "hx" + base64.b32encode(H(unb64(pub_b64))).decode().lower()[:32]


def fingerprint(pub_b64: str) -> str:
    h = hx(unb64(pub_b64))[:16].upper()
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


class Key:
    """An Ed25519 key pair. The private half never leaves the owner's machine."""

    def __init__(self, priv: Ed25519PrivateKey):
        self._priv = priv
        self.pub = b64(priv.public_key().public_bytes(serialization.Encoding.Raw,
                                                      serialization.PublicFormat.Raw))
        self.address = address(self.pub)

    @classmethod
    def generate(cls):
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_seed(cls, seed: bytes):
        """Deterministic key (tests / reproducible demos only)."""
        return cls(Ed25519PrivateKey.from_private_bytes(H(b"hilbertx-seed", seed)))

    @classmethod
    def load(cls, path):
        with open(path, encoding="utf-8") as f:
            raw = unb64([l for l in f.read().splitlines() if l and not l.startswith("#")][-1])
        return cls(Ed25519PrivateKey.from_private_bytes(raw))

    def save(self, path):
        if os.path.exists(path):
            raise FileExistsError(f"refusing to overwrite key {path}")
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        raw = self._priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                       serialization.NoEncryption())
        with open(path, "w", encoding="utf-8") as f:
            f.write("# Hilbertx private key - never share or upload\n" + b64(raw) + "\n")

    def sign(self, msg: bytes) -> str:
        return b64(self._priv.sign(msg))


def verify(pub_b64: str, msg: bytes, sig_b64: str) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(unb64(pub_b64)).verify(unb64(sig_b64), msg)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- hashcash proof-of-work
def leading_zero_bits(digest: bytes) -> int:
    n = 0
    for byte in digest:
        if byte == 0:
            n += 8
            continue
        return n + 8 - byte.bit_length()
    return n


def pow_digest(prefix: bytes, nonce: int) -> bytes:
    return H(prefix, b"|", str(nonce).encode())


def mine(prefix: bytes, bits: int) -> int:
    """Find a nonce so SHA-256(prefix|nonce) starts with `bits` zero bits (2^bits tries on average)."""
    nonce = 0
    while leading_zero_bits(pow_digest(prefix, nonce)) < bits:
        nonce += 1
    return nonce


def pow_ok(prefix: bytes, nonce, bits: int) -> bool:
    return isinstance(nonce, int) and nonce >= 0 and leading_zero_bits(pow_digest(prefix, nonce)) >= bits
