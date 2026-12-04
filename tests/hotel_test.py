"""Hilbert's Hotel test suite: maths, rules, the full guest -> housekeeper -> receptionist flow,
and attacks (lost messages, crashes, partitions, double-signing, forged data).

Run:  python tests/hotel_test.py
"""
import copy
import json
import os
import random
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from hotel import merkle                                    # noqa: E402
from hotel.agents import Guest, Housekeeper, Receptionist, Storage, describe_file  # noqa: E402
from hotel.consensus import verify_commit                   # noqa: E402
from hotel.crypto import Key, b64, file_sha256, obj_hash    # noqa: E402
from hotel.node import Node                                 # noqa: E402
from hotel.sim import World                                 # noqa: E402
from hotel.state import Hotel, description_problem, block_id  # noqa: E402
from hotel.tx import TxError, check_form, make, vote_bytes  # noqa: E402

OUT = os.path.join(ROOT, "tests", "out", "hotel")
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("  PASS " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def fresh(sub):
    d = os.path.join(OUT, sub)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


def fake_video(path, size, seed):
    """Bytes that look like an MP4 (ftyp box) followed by random data."""
    rnd = random.Random(seed)
    head = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
    with open(path, "wb") as f:
        f.write(head + bytes(rnd.getrandbits(8) for _ in range(size - len(head))))
    return path


def same_chain(nodes):
    h = min(n.state.height for n in nodes)
    ids = {tuple(block_id(b) for b, _ in n.blocks[:h]) for n in nodes}
    return len(ids) == 1, h


# ====================================================================== 1. maths
def test_merkle():
    print("\n1. Merkle trees (RFC 9162)")
    ok = True
    for n in range(1, 41):
        leaves = [merkle.leaf_hash(bytes([i])) for i in range(n)]
        r = merkle.root(leaves)
        for i in range(n):
            pth = merkle.proof(leaves, i)
            ok &= merkle.verify(leaves[i], i, n, pth, r)
            ok &= not merkle.verify(merkle.leaf_hash(b"x"), i, n, pth, r)
            if n > 1:
                ok &= not merkle.verify(leaves[i], (i + 1) % n, n, pth, r)
    check("every leaf of trees 1..40 proves, wrong leaf/index never does", ok)
    check("RFC 9162 empty-tree root", merkle.EMPTY_ROOT ==
          "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
    d = fresh("merkle")
    f = fake_video(os.path.join(d, "v.mp4"), 5000, 1)
    root = merkle.file_root(f)
    chunk, pth = merkle.file_proof(f, 4)
    check("file chunk proof verifies against the file root", merkle.verify_chunk(chunk, 4, 5, pth, root))
    check("a changed byte breaks the proof", not merkle.verify_chunk(b"!" + chunk[1:], 4, 5, pth, root))


def test_tx():
    print("\n2. Transactions, signatures, proof-of-work")
    k = Key.from_seed(b"alice")
    tx = make(k, "net-a", "stay", 1, {"keys": 1}, 8)
    try:
        check_form(tx, "net-a", 8)
        good = True
    except TxError:
        good = False
    check("a correct tx passes", good)

    def refused(t, chain="net-a", bits=8):
        try:
            check_form(t, chain, bits)
            return False
        except TxError:
            return True

    bad = copy.deepcopy(tx)
    bad["body"]["keys"] = 99
    check("changing the body breaks the signature or the PoW", refused(bad))
    check("a tx from another network is refused (replay protection)", refused(tx, chain="net-b"))
    check("not enough proof-of-work is refused", refused(tx, bits=30))
    stolen = copy.deepcopy(tx)
    stolen["from"] = Key.from_seed(b"mallory").pub
    check("someone else's key cannot claim the tx", refused(stolen))
    check("descriptions: good one accepted", description_problem("Sunset over the city canals") is None)
    check("descriptions: junk refused",
          all(description_problem(x) for x in ["hi", "aaaaaaaaaaaaaaa", "https://spam.example/x",
                                               "12345 67890 1111", " padded text here ", "x" * 300,
                                               "evil \u202e reversed text"]))


# ====================================================================== 3. full flow
class EvilHousekeeper(Housekeeper):
    """Copies the room honestly, then serves a corrupted file."""

    def _archive_new_rooms(self):
        super()._archive_new_rooms()
        for name in os.listdir(self.store.dir):
            p = os.path.join(self.store.dir, name)
            with open(p, "r+b") as f:
                f.seek(100)
                f.write(b"EVIL")


def test_flow():
    print("\n3. Guest -> housekeepers -> receptionists (4 receptionists, 5% message loss)")
    d = fresh("flow")
    params = {"epoch_blocks": 10, "max_misses": 2, "replicas": 3, "free_checkins": 2}
    w = World(4, seed=7, drop=0.05, params=params)
    for i, r in enumerate(w.receptionists):
        Receptionist(r, os.path.join(d, f"R{i + 1}-tmp"))
    gnode = w.add_node("guest", Key.from_seed(b"guest-1"))
    guest = Guest(gnode, os.path.join(d, "guest-inbox"))
    hk = []
    for name, cls in (("H1", Housekeeper), ("H2", Housekeeper), ("H3", EvilHousekeeper)):
        n = w.add_node(name, Key.from_seed(name.encode()))
        hk.append(cls(n, Storage(os.path.join(d, name)), os.path.join(d, name + "-tmp")))
    h1, h2, h3 = hk
    v1 = fake_video(os.path.join(d, "video1.mp4"), 6000, 11)
    v2 = fake_video(os.path.join(d, "video2.mp4"), 3000, 12)
    v3 = fake_video(os.path.join(d, "video3.mp4"), 2500, 13)
    w.run_until_height(2)

    guest.checkin(v1, "My first Hilbertx video at the canal")
    ok = w.loop.run(until=w.loop.t + 120, stop=lambda: gnode.state.room(1) is not None)
    check("guest checked in -> room #1 exists", ok and gnode.state.room(1)["sha256"] == file_sha256(v1))

    def claims_done():
        cs = [gnode.state.claim(c) for c in gnode.state.room(1)["archives"]]
        return len(cs) == 3 and all(c["status"] != "pending" for c in cs)

    w.loop.run(until=w.loop.t + 300, stop=claims_done)
    st = gnode.state
    by_hk = {st.claim(c)["housekeeper"]: st.claim(c) for c in st.room(1)["archives"]}
    check("honest housekeepers H1 and H2 accepted by >2/3 receptionists",
          by_hk.get(h1.address, {}).get("status") == "accepted" and by_hk.get(h2.address, {}).get("status") == "accepted",
          str({k[:6]: v["status"] for k, v in by_hk.items()}))
    check("evil housekeeper H3 (corrupted copy) rejected", by_hk.get(h3.address, {}).get("status") == "rejected")
    reasons = {r for (_, r) in by_hk.get(h3.address, {}).get("votes", {}).values()}
    check("receptionists say why: SHA-256 differs", any("SHA-256" in r for r in reasons), str(reasons))
    check("H1 earned keys for archiving", st.account(h1.address)["balance"] >= 10)
    check("H3 earned nothing", st.account(h3.address)["balance"] == 0)
    check("room #1 status = archived", st.room(1)["status"] == "archived")

    got = guest.watch(1)
    check("guest receives the media: fetched from a housekeeper, SHA-256 matches", file_sha256(got) == file_sha256(v1))

    # rule violations go through the real network and are refused by every node
    guest.wallet.send("checkin", dict(describe_file(v1), description="The same video again please",
                                      source="file:///x/v1.mp4"))
    guest.wallet.send("archive", {"room": 1, "location": "file:///x/y.mp4", "description": "my own archive try"})
    h1.wallet.send("attest", {"claim": "1-1", "valid": True, "reason": "ok"})
    w.run_for(30)
    reasons = [r for (_, _, r) in guest.wallet.failed] + [r for (_, _, r) in h1.wallet.failed]
    check("duplicate video refused (points to its room)", any("already in room #1" in r for r in reasons), str(reasons))
    check("guest cannot archive own room", any("own room" in r for r in reasons))
    check("only receptionists can attest", any("only receptionists" in r for r in reasons))
    try:
        guest.checkin(v2, "x")
        check("bad description refused before sending", False)
    except ValueError:
        check("bad description refused before sending", True)
    notvideo = os.path.join(d, "notes.txt")
    open(notvideo, "w").write("hello this is not a video at all")
    try:
        guest.checkin(notvideo, "This is not really a video")
        check("non-video file refused", False)
    except ValueError:
        check("non-video file refused", True)

    # storage proofs over epochs; H2 loses its copy
    guest.checkin(v2, "Second video from the market square")
    w.run_until_height(gnode.state.height + 25, [gnode])
    st = gnode.state
    p1 = st.claim(by_hk[h1.address]["id"])["proofs"]
    check("H1 answers storage challenges each epoch (Merkle chunk proofs)", p1 >= 1, f"proofs={p1}")
    h2.store.delete(st.room(1)["sha256"])
    w.run_until_height(gnode.state.height + 35, [gnode])
    st = gnode.state
    check("H2 deleted its copy -> archive marked lost after missed challenges",
          st.claim(by_hk[h2.address]["id"])["status"] == "lost")
    check("room #1 still archived thanks to H1", st.room(1)["status"] == "archived")
    check("room #2 got archived too", st.room(2) and st.room(2)["status"] == "archived")

    # forged storage proof: right chunk number, wrong bytes (checked on a scratch copy of the state)
    from hotel.state import challenge
    cid = by_hk[h1.address]["id"]
    trial = st.copy()
    trial.begin_block(st.height + 1, st.last_hash)
    ep = trial.d["epoch"]
    ep["proved"].pop(cid, None)
    if ep["seed"] is None:
        ep["seed"] = st.last_hash
    room = trial.room(1)
    idx = challenge(ep["seed"], cid, room["chunks"])
    real_chunk, pth = merkle.file_proof(h1.store.path(room["sha256"]), idx)
    nonce = trial.account(h1.address)["nonce"] + 1

    def proof_tx(chunk):
        return make(h1.node.key, st.chain, "proof", nonce, {"claim": cid, "epoch": ep["n"], "index": idx,
                                                             "chunk": b64(chunk), "path": pth}, st.p["pow_bits"])
    try:
        trial.copy().apply_tx(proof_tx(b"X" * len(real_chunk)))
        check("forged storage proof refused (Merkle mismatch)", False)
    except TxError as e:
        check("forged storage proof refused (Merkle mismatch)", "Merkle" in str(e), str(e))
    try:
        trial.apply_tx(proof_tx(real_chunk))
        check("the real chunk + path proves storage", True)
    except TxError as e:
        check("the real chunk + path proves storage", False, str(e))

    # keys buy a stay; free check-ins run out without one
    guest.checkin(v3, "Third video with a long description here")
    w.run_for(30)
    check("third check-in refused: free tier used up",
          any("free check-ins used up" in r for (_, _, r) in guest.wallet.failed))
    h1.wallet.send("transfer", {"to": guest.address, "amount": 5})
    w.run_for(20)
    guest.stay(2)
    w.run_for(20)
    check("guest bought a stay with keys from a housekeeper", gnode.state.has_access(guest.address))
    guest.checkin(v3, "Third video with a long description here")
    ok = w.loop.run(until=w.loop.t + 120, stop=lambda: gnode.state.room(3) is not None)
    check("with a stay the guest can check in again -> room #3", ok)
    numbers = [r["number"] for r in gnode.state.d["rooms"]]
    check("room numbers have no gaps", numbers == list(range(1, len(numbers) + 1)), str(numbers))

    w.run_for(10)
    nodes = [n for n in w.net.nodes.values()]
    same, h = same_chain(nodes)
    check(f"all {len(nodes)} nodes hold the identical chain", same)
    top = max(n.state.height for n in nodes)
    w.run_until_height(top, nodes)
    roots = {n.state.root() for n in nodes if n.state.height == top}
    check("all nodes compute the identical state root", len(roots) == 1)
    st = gnode.state
    check("supply = sum of all balances (no keys appear from nowhere)",
          st.d["supply"] == sum(a["balance"] for a in st.d["accounts"].values()))
    return w, guest, hk


# ====================================================================== 4. faults
def test_faults():
    print("\n4. Crashes, message loss and network splits")
    w = World(4, seed=11, drop=0.2)
    check("progress with 20% of all messages lost", w.run_until_height(10))
    same, _ = same_chain(w.receptionists)
    check("... and no fork", same)

    w.crash(w.receptionists[3])
    alive = w.receptionists[:3]
    check("1 of 4 receptionists crashed -> hotel keeps running", w.run_until_height(20, alive, timeout=300))
    w.crash(w.receptionists[2])
    h = max(n.state.height for n in w.receptionists[:2])
    w.run_for(60)
    check("2 of 4 crashed -> hotel stops safely (no block without >2/3)",
          max(n.state.height for n in w.receptionists[:2]) <= h + 1)
    for n in w.receptionists[2:]:
        w.net.down.discard(n.name)
        n.alive = True
        n.cons.stopped = False
        n.start()
    check("crashed receptionists come back, catch up and the hotel resumes",
          w.run_until_height(h + 8, w.receptionists, timeout=600))
    same, _ = same_chain(w.receptionists)
    check("... still one chain", same)

    w2 = World(4, seed=5)
    w2.run_until_height(5)
    w2.net.partition({"R1", "R2"}, {"R3", "R4"})
    h = max(n.state.height for n in w2.receptionists)
    w2.run_for(60)
    check("network split 2|2 -> neither half can finalize a block",
          max(n.state.height for n in w2.receptionists) <= h + 1)
    w2.net.heal()
    check("split healed -> hotel resumes", w2.run_until_height(h + 5, timeout=600))
    same, _ = same_chain(w2.receptionists)
    check("... with one chain (no double history)", same)

    w3 = World(7, seed=9, drop=0.1)
    for n in w3.receptionists[5:]:
        w3.crash(n)
    check("7 receptionists, 2 crashed -> still runs (n >= 3f+1)", w3.run_until_height(8, w3.receptionists[:5]))


def test_byzantine():
    print("\n5. A lying receptionist (double-signing)")
    w = World(4, seed=21)
    evil = w.receptionists[3]
    ekey = w.rkeys[3]

    def tap(src, dst, msg):
        if src != evil.name or dst not in ("R1", "R2"):
            return msg
        if msg.get("t") == "proposal":
            alt = copy.deepcopy(msg["block"])
            alt["header"]["time"] += 1
            bid = block_id(alt)
            m = dict(msg, block=alt, id=bid)
            m["sig"] = ekey.sign(vote_bytes(w.genesis["chain_id"], "proposal", m["h"], m["r"], bid, m["vr"]))
            return m
        if msg.get("t") in ("prevote", "precommit") and msg.get("id") is not None:
            m = dict(msg, id=None)
            m["sig"] = ekey.sign(vote_bytes(w.genesis["chain_id"], m["kind"], m["h"], m["r"], None))
            return m
        return msg

    w.net.tap = tap
    honest = w.receptionists[:3]
    w.loop.run(until=w.loop.t + 900, stop=lambda: all(evil.key.pub not in n.state.validators for n in honest))
    gone = all(evil.key.pub not in n.state.validators for n in honest)
    check("double-signing is caught and the liar is removed (slashed) automatically", gone)
    same, h = same_chain(honest)
    check(f"no fork while it lied ({h} blocks)", same)
    check("the hotel continues with the 3 honest receptionists", w.run_until_height(h + 5, honest, timeout=300))


def test_persistence_and_forgery():
    print("\n6. Restart from disk, tampered files, forged commits, governance")
    d = fresh("persist")
    w = World(4, seed=31)
    # give R1 a data folder by replacing it with a persistent node before it starts working
    w.crash(w.receptionists[0])
    del w.net.nodes["R1"]
    w.net.down.discard("R1")
    r1 = w.add_node("R1", w.rkeys[0], data_dir=os.path.join(d, "R1"))
    w.receptionists[0] = r1
    w.run_until_height(12)
    root, height = r1.state.root(), r1.state.height
    w.crash(r1)
    del w.net.nodes["R1"]
    w.net.down.discard("R1")
    again = w.add_node("R1", w.rkeys[0], data_dir=os.path.join(d, "R1"), start=False)
    check("restart rebuilds the same state from blocks.jsonl (every commit re-verified)",
          again.state.height == height and again.state.root() == root)
    again.start()
    w.receptionists[0] = again
    check("restarted receptionist catches up with the others",
          w.run_until_height(max(n.state.height for n in w.receptionists) + 2, timeout=300))

    bad = os.path.join(d, "tampered")
    shutil.copytree(os.path.join(d, "R1"), bad)
    lines = open(os.path.join(bad, "blocks.jsonl"), encoding="utf-8").read().splitlines()
    rec = json.loads(lines[3])
    rec["block"]["header"]["time"] += 5
    lines[3] = json.dumps(rec)
    open(os.path.join(bad, "blocks.jsonl"), "w", encoding="utf-8").write("\n".join(lines) + "\n")
    try:
        Node("X", w.genesis, w.net, w.loop, data_dir=bad)
        check("a tampered chain file is refused", False)
    except ValueError:
        check("a tampered chain file is refused", True)

    # forged commit from fake receptionists
    st = again.state
    fake_keys = [Key.from_seed(b"fake%d" % i) for i in range(4)]
    from hotel.state import make_block
    blk = make_block(st, [], st.d["validators"] and next(iter(st.validators)), st.d["time"] + 1000)
    bid = block_id(blk)
    sigs = {k.pub: k.sign(vote_bytes(st.chain, "precommit", blk["header"]["height"], 0, bid)) for k in fake_keys}
    check("a commit signed by impostor keys is refused",
          not verify_commit(st.chain, st.validators, blk, {"h": blk["header"]["height"], "r": 0, "id": bid, "sigs": sigs}))
    real = {k.pub: k.sign(vote_bytes(st.chain, "precommit", blk["header"]["height"], 0, bid)) for k in w.rkeys[:2]}
    check("a commit with only 2 of 4 real signatures is refused (needs >2/3)",
          not verify_commit(st.chain, st.validators, blk, {"h": blk["header"]["height"], "r": 0, "id": bid, "sigs": real}))

    # governance: add a 5th receptionist
    newk = Key.from_seed(b"receptionist-5")
    for n in w.receptionists[:3]:
        n.wallet.send("govern", {"pub": newk.pub, "power": 10, "name": "Receptionist 5"})
    w.loop.run(until=w.loop.t + 200, stop=lambda: newk.pub in again.state.validators)
    check("3 of 4 receptionists vote -> a 5th receptionist joins", newk.pub in again.state.validators)
    r5 = w.add_node("R5", newk)
    w.receptionists.append(r5)
    check("the new receptionist syncs and the 5-member hotel runs",
          w.run_until_height(again.state.height + 4, w.receptionists, timeout=300))


def test_determinism():
    print("\n7. Determinism")
    roots = []
    for _ in range(2):
        w = World(4, seed=77, drop=0.1)
        w.run_until_height(15)
        roots.append(tuple(block_id(b) for b, _ in w.receptionists[0].blocks[:15]))
    check("same seed -> bit-identical chain (reproducible runs)", roots[0] == roots[1])


def main():
    t = time.time()
    shutil.rmtree(OUT, ignore_errors=True)
    test_merkle()
    test_tx()
    world = test_flow()
    test_faults()
    test_byzantine()
    test_persistence_and_forgery()
    test_determinism()
    if "--excel" in sys.argv:
        from hotel.excel import export_all
        w, guest, hk = world
        print("Excel:", export_all(w.receptionists[0].state, os.path.join(OUT, "excel"), w.receptionists[0].blocks))
    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed in {time.time() - t:.1f}s")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
