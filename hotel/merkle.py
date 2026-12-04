"""Merkle trees (RFC 9162 / Certificate Transparency style, as used by Bitcoin-like systems).

Leaves and inner nodes are hashed with different prefixes (0x00 / 0x01) so a leaf can never be
passed off as an inner node (the second-preimage attack that plain Bitcoin trees allow).

Used for:
* media files: the file is cut into 1 KiB chunks; the root commits to every byte. A housekeeper
  proves it still holds a file by revealing one random chunk + its path (a few KB), and anyone
  can check it against the root without downloading the file.
* blocks: the root of all transaction ids.
"""
import math

from .crypto import H

CHUNK = 1024
EMPTY_ROOT = H(b"").hex()


def leaf_hash(data: bytes) -> bytes:
    return H(b"\x00", data)


def node_hash(left: bytes, right: bytes) -> bytes:
    return H(b"\x01", left, right)


def _split(n):
    k = 1
    while k * 2 < n:
        k *= 2
    return k


def root(leaves) -> bytes:
    """Merkle Tree Hash of a list of leaf hashes."""
    n = len(leaves)
    if n == 0:
        return H(b"")
    if n == 1:
        return leaves[0]
    k = _split(n)
    return node_hash(root(leaves[:k]), root(leaves[k:]))


def proof(leaves, index):
    """Audit path for leaf `index` (sibling hashes, bottom-up)."""
    n = len(leaves)
    if not 0 <= index < n:
        raise IndexError(index)
    if n == 1:
        return []
    k = _split(n)
    if index < k:
        return proof(leaves[:k], index) + [root(leaves[k:])]
    return proof(leaves[k:], index - k) + [root(leaves[:k])]


def verify(leaf: bytes, index: int, size: int, path, expected_root: bytes) -> bool:
    """RFC 9162 section 2.1.3.2 inclusion-proof verification."""
    if not (isinstance(index, int) and isinstance(size, int)) or index < 0 or index >= size:
        return False
    fn, sn, r = index, size - 1, leaf
    for p in path:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            r = node_hash(p, r)
            if not fn & 1:
                while not (fn & 1) and fn != 0:
                    fn >>= 1
                    sn >>= 1
        else:
            r = node_hash(r, p)
        fn >>= 1
        sn >>= 1
    return sn == 0 and r == expected_root


# ---------------------------------------------------------------- media files
def chunk_count(size: int) -> int:
    return max(1, math.ceil(size / CHUNK))


def file_leaves(path):
    leaves = []
    with open(path, "rb") as f:
        while True:
            c = f.read(CHUNK)
            if not c:
                break
            leaves.append(leaf_hash(c))
    return leaves or [leaf_hash(b"")]


def file_root(path) -> str:
    return root(file_leaves(path)).hex()


def file_chunk(path, index) -> bytes:
    with open(path, "rb") as f:
        f.seek(index * CHUNK)
        return f.read(CHUNK)


def file_proof(path, index):
    """(chunk bytes, audit path as hex list) for chunk `index` of a file."""
    leaves = file_leaves(path)
    return file_chunk(path, index), [h.hex() for h in proof(leaves, index)]


def verify_chunk(chunk: bytes, index: int, chunks: int, path_hex, root_hex: str) -> bool:
    try:
        path = [bytes.fromhex(p) for p in path_hex]
        return len(chunk) <= CHUNK and verify(leaf_hash(chunk), index, chunks, path, bytes.fromhex(root_hex))
    except (ValueError, TypeError):
        return False
