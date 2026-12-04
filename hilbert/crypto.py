"""Hashing + Ed25519 signatures for the Hilbertx ledger.

Everything that gets hashed or signed is first turned into *canonical JSON*
(sorted keys, no spaces) so every node computes the exact same bytes.
"""
import base64
import hashlib
import hmac
import json
import os

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


def canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def hmac_id(salt: str, value) -> str:
    """Pseudonymous submitter id: same user -> same id, but not reversible without the salt."""
    return hmac.new(salt.encode(), str(value).encode(), hashlib.sha256).hexdigest()[:16]


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s.encode())


def fingerprint(pub_b64: str) -> str:
    """Short human-checkable fingerprint, e.g. 'A1B2-C3D4-E5F6-0718'."""
    h = sha256_hex(unb64(pub_b64))[:16].upper()
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


class Key:
    def __init__(self, priv: Ed25519PrivateKey):
        self._priv = priv

    @classmethod
    def generate(cls):
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def load(cls, path):
        with open(path, "r", encoding="utf-8") as f:
            raw = unb64(f.read().strip().splitlines()[-1])
        return cls(Ed25519PrivateKey.from_private_bytes(raw))

    def save(self, path):
        if os.path.exists(path):
            raise FileExistsError(f"refusing to overwrite key {path}")
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        raw = self._priv.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
        )
        with open(path, "w", encoding="utf-8") as f:
            f.write("# Hilbertx private key - NEVER share, NEVER upload, NEVER put in Brain\n")
            f.write(b64(raw) + "\n")

    @property
    def pub(self) -> str:
        return b64(self._priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw))

    def sign(self, msg: bytes) -> str:
        return b64(self._priv.sign(msg))

    def sign_obj(self, obj) -> str:
        return self.sign(canon(obj).encode())


def verify(pub_b64: str, msg: bytes, sig_b64: str) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(unb64(pub_b64)).verify(unb64(sig_b64), msg)
        return True
    except Exception:
        return False


def verify_obj(pub_b64: str, obj, sig_b64: str) -> bool:
    return verify(pub_b64, canon(obj).encode(), sig_b64)
