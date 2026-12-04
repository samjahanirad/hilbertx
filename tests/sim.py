"""End-to-end test of the Hilbertx network on a fake Telegram (no tokens needed).

python tests/sim.py      -> prints each check, writes tests/out/ (frames, ledger.xlsx)
"""
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fake_tg import FakeBot, FakeNet  # noqa: E402
from hilbert.crypto import Key, verify_obj  # noqa: E402
from hilbert.ledger import Ledger, LedgerError, load_entries, verify_chain  # noqa: E402
from hilbert.media import _bin  # noqa: E402
from hilbert.node import Node  # noqa: E402

OUT = os.path.join(ROOT, "tests", "out")
ARCHIVE, HANDLE = -1001, "@HilbertxOfficial"
PASS = []


def check(name, cond, detail=""):
    PASS.append(bool(cond))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"  [{detail}]" if detail else ""))
    if not cond:
        raise SystemExit("FAILED: " + name)


def make_videos():
    specs = {"v1": "testsrc=size=1280x720:rate=30", "v2": "testsrc2=size=720x1280:rate=30",
             "v3": "testsrc2=size=1080x1080:rate=24", "v4": "smptebars=size=1280x720:rate=30",
             "v5": "rgbtestsrc=size=640x480:rate=30"}
    paths = {}
    for k, src in specs.items():
        p = os.path.join(OUT, k + ".mp4")
        subprocess.run([_bin("ffmpeg"), "-y", "-v", "error", "-f", "lavfi", "-i", src + ":duration=3",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", p], check=True)
        paths[k] = p
    return paths


def last_to(net, uid):
    return net.inbox[uid][-1][1] if net.inbox[uid] else {}


def main():
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT)
    vids = make_videos()
    clock = [1_800_000_000.0]
    clk = lambda: clock[0]

    def adv(s):
        clock[0] += s

    # ---------------- network setup (what `hilbert.py init` + `new-node` do) ----------------
    print("\n1. Genesis + two certified bots")
    gk = Key.generate()
    net_led = Ledger(os.path.join(OUT, "network", "ledger.jsonl"))
    g = net_led.make("genesis", {"network": "Hilbertx", "channel": HANDLE, "genesis_pub": gk.pub,
                                 "first_video_id": 1}, "genesis", gk, ts=clk())
    net_led.append(g)
    keys = {}

    def certify(nid, bot, rank, into_ledger=True):
        k = Key.generate()
        keys[nid] = k
        cert = {"node_id": nid, "bot": bot, "pub": k.pub, "rank": rank}
        signed = {"cert": cert, "cert_sig": gk.sign_obj(cert)}
        if into_ledger:
            net_led.append(net_led.make("node", signed, "genesis", gk, ts=clk()))
        return signed

    certify("alpha", "@HilbertArchiveBot", 0)
    certify("beta", "@HilbertMirrorBot", 1)
    check("genesis + 2 node certificates verify", verify_chain(net_led.entries).length == 3)

    net = FakeNet()
    salt = "test-salt"

    def make_node(nid, bot, scratch, ledger_entries):
        d = os.path.join(OUT, "nodes", nid)
        os.makedirs(d, exist_ok=True)
        keys[nid].save(os.path.join(d, "node.key"))
        with open(os.path.join(d, "ledger.jsonl"), "w", encoding="utf-8") as f:
            for e in ledger_entries:
                f.write(json.dumps(e, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")
        net.members[ARCHIVE].add(bot.lstrip("@"))
        net.members[scratch].add(bot.lstrip("@"))
        cfg = {"node_id": nid, "data_dir": d, "genesis_hash": g["hash"], "handle": HANDLE,
               "archive_chat_id": ARCHIVE, "scratch_chat_id": scratch, "operators": [900],
               "submitter_salt": salt, "max_mb": 20, "encoder": "libx264",
               "alive_secs": 180, "heartbeat_secs": 60, "sync_secs": 20, "snapshot_every": 3}
        return Node(cfg, FakeBot(net, bot), clock=clk, log=lambda l: None)

    A = make_node("alpha", "@HilbertArchiveBot", -2001, net_led.entries)
    B = make_node("beta", "@HilbertMirrorBot", -2002, net_led.entries)
    A.start()
    B.start()
    check("both nodes started; alpha (rank 0) is the writer", A.is_writer() and B.writer() == "alpha")

    def tick(*nodes):
        for n in nodes:
            adv(21)
            n.tick(poll=0)

    def press(bot, uid, data, mid=None):
        """User taps an inline (glass) button."""
        net.queues[bot].append({"update_id": next(net.upd_id), "callback_query": {
            "id": "cb", "data": data, "message": {"chat": {"id": uid}, "message_id": mid}}})

    def upload(bot, uid, video, caption=None):
        """User taps 📤 Upload, then sends the video."""
        press(bot, uid, "up")
        net.user_send(bot, uid, video=video, caption=caption)

    # ---------------- submissions ----------------
    print("\n2. User sends a video to the main bot")
    upload("HilbertArchiveBot", 501, vids["v1"], caption="my first clip")
    tick(A)
    m = last_to(net, 501)
    check("user gets the watermarked video back with ID #1", "video" in m and "#1 " in m.get("caption", ""),
          m.get("caption", "").replace("\n", " | "))
    e1 = A.ledger.by_video(1)
    check("ledger entry has SHA-256 of original + watermarked file", e1["sha256"] != e1["sha256_wm"])

    print("\n3. Second bot follows the ledger (reads the archive channel)")
    tick(B)
    check("beta has the same ledger as alpha", B.ledger.state.head_hash == A.ledger.state.head_hash,
          f"{len(B.ledger)} entries")

    print("\n4. User sends a video to the second bot while alpha is alive -> relayed")
    upload("HilbertMirrorBot", 502, vids["v2"])
    tick(B)
    check("beta relays to the writer (does not write itself)", B.ledger.media_count() == 1,
          last_to(net, 502).get("text", "")[:60])
    tick(A)
    check("alpha processes the inbox item as #2", A.ledger.by_video(2) is not None)
    tick(B)
    m = last_to(net, 502)
    check("user of beta receives #2 from beta", "#2 " in m.get("caption", ""), m.get("caption", "").replace("\n", " | "))

    print("\n5. Duplicate + authenticity check")
    upload("HilbertMirrorBot", 503, vids["v1"])
    tick(B)
    m = last_to(net, 503)
    check("same video again -> 'Already archived' #1, no new ID", "Already archived" in m.get("caption", "")
          and B.ledger.media_count() == 2)
    net.user_send("HilbertMirrorBot", 503, text="/check")
    tick(B)
    net.user_forward("HilbertMirrorBot", 503, m)
    tick(B)
    check("/check on a forwarded Hilbertx video -> genuine #1", "Genuine Hilbertx video #1" in last_to(net, 503).get("text", ""))
    net.user_send("HilbertMirrorBot", 503, text="/check")
    net.user_send("HilbertMirrorBot", 503, video=vids["v5"])
    tick(B)
    check("/check on an unknown video -> not in ledger", "Not in the Hilbertx ledger" in last_to(net, 503).get("text", ""))

    print("\n6. Main bot goes DOWN -> second bot takes over, numbering continues")
    net.down.add("HilbertArchiveBot")
    adv(200)
    B.heartbeat()
    upload("HilbertMirrorBot", 504, vids["v3"])
    tick(B)
    m = last_to(net, 504)
    check("beta became writer and archived #3", B.ledger.by_video(3) and B.ledger.by_video(3)["signer"] == "beta",
          m.get("caption", "").replace("\n", " | "))

    print("\n7. Main bot comes back -> catches up, takes the lead again")
    net.down.discard("HilbertArchiveBot")
    tick(A)
    A.heartbeat()
    check("alpha imported #3 written by beta", A.ledger.state.head_hash == B.ledger.state.head_hash)
    B.peer_cache.clear()
    upload("HilbertMirrorBot", 505, vids["v4"])
    tick(B)
    tick(A)
    tick(B)
    check("beta relays again; alpha writes #4", A.ledger.by_video(4)["signer"] == "alpha"
          and "#4 " in last_to(net, 505).get("caption", ""))
    ids = sorted(A.ledger.state.vids)
    check("video IDs are 1..N with no gaps", ids == list(range(1, len(ids) + 1)), str(ids))

    print("\n8. A new bot joins later (cert via /addnode, starts from the pinned Excel snapshot)")
    signed = certify("gamma", "@HilbertThirdBot", 2, into_ledger=False)
    cp = os.path.join(OUT, "gamma_cert.json")
    with open(cp, "w") as f:
        json.dump(signed, f)
    doc = net.store("HilbertArchiveBot", cp, "document")
    net.queues["HilbertArchiveBot"].append({"update_id": next(net.upd_id), "message": {
        "message_id": 1, "chat": {"id": 900, "type": "private"}, "from": {"id": 900},
        "document": doc, "caption": "/addnode"}})
    tick(A)
    check("writer added gamma's certificate", "gamma" in A.ledger.state.nodes)
    C = make_node("gamma", "@HilbertThirdBot", ARCHIVE, net_led.entries[:1])   # knows only genesis; no scratch chat
    C.start()
    check("gamma synced the full ledger (snapshot + channel, scratch = archive)", C.ledger.state.head_hash == A.ledger.state.head_hash,
          f"{len(C.ledger)} entries")

    print("\n9. Impostors and tampering")
    fake = Key.generate()
    try:
        A.ledger.append(A.ledger.make_media("ab" * 32, "alpha", fake, ts=clk(), archive_msg=1))
        check("forged entry (stolen node name, wrong key) rejected", False)
    except LedgerError as x:
        check("forged entry (stolen node name, wrong key) rejected", True, str(x))
    fake_cert = {"node_id": "evil", "bot": "@HilbertxOfficial_Bot", "pub": fake.pub, "rank": 0}
    try:
        A.ledger.append(A.ledger.make("node", {"cert": fake_cert, "cert_sig": fake.sign_obj(fake_cert)}, "alpha", keys["alpha"]))
        check("self-made certificate for a copy-cat bot rejected", False)
    except LedgerError as x:
        check("self-made certificate for a copy-cat bot rejected", True, str(x))
    tampered = [dict(e) for e in A.ledger.entries]
    tampered[4]["sha256"] = "00" * 32
    try:
        verify_chain(tampered)
        check("edited ledger row detected", False)
    except LedgerError as x:
        check("edited ledger row detected", True, str(x))
    fg = Key.generate()
    other = Ledger(os.path.join(OUT, "fake_network.jsonl"))
    other.append(other.make("genesis", {"network": "Hilbertx", "channel": HANDLE, "genesis_pub": fg.pub,
                                        "first_video_id": 1}, "genesis", fg))
    try:
        verify_chain(other.entries, expect_genesis=g["hash"])
        check("copy-cat network with the same name rejected", False)
    except LedgerError as x:
        check("copy-cat network with the same name rejected", True, str(x)[:70])

    print("\n10. Proof of identity + Excel round trip + feed buttons")
    net.user_send("HilbertMirrorBot", 506, text="/prove banana42")
    tick(B)
    sig = last_to(net, 506)["text"].split("sig=")[1].split()[0]
    check("/prove signature verifies with beta's certified key",
          verify_obj(keys["beta"].pub, {"proof": "hilbert", "node": "beta", "nonce": "banana42"}, sig))
    x = A.ledger.export_xlsx(os.path.join(OUT, "Hilbertx_Ledger.xlsx"))
    st = verify_chain(load_entries(x), expect_genesis=g["hash"])
    check("Excel ledger re-imports and fully verifies", st.head_hash == A.ledger.state.head_hash, x)
    net.queues["HilbertMirrorBot"].append({"update_id": next(net.upd_id), "callback_query": {
        "id": "c1", "data": "v:2", "message": {"chat": {"id": 506}}}})
    tick(B)
    check("◀ ▶ feed button delivers #2", "#2 " in last_to(net, 506).get("caption", ""))

    print("\n10b. Glass buttons: Upload / Cancel")
    net.user_send("HilbertArchiveBot", 507, text="/start")
    tick(A)
    m = last_to(net, 507)
    check("/start shows the 📤 Upload button",
          m.get("reply_markup", {}).get("inline_keyboard", [[{}]])[0][0].get("callback_data") == "up")
    press("HilbertArchiveBot", 507, "up", m["message_id"])
    tick(A)
    m = last_to(net, 507)
    check("Upload -> upload mode with ✖ Cancel", "Upload mode is on" in m.get("text", "")
          and m["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "cancel")
    press("HilbertArchiveBot", 507, "cancel", m["message_id"])
    tick(A)
    n0 = A.ledger.media_count()
    check("Cancel leaves upload mode", "Cancelled" in last_to(net, 507).get("text", "") and 507 not in A.st["upload"])
    net.user_send("HilbertArchiveBot", 507, video=vids["v5"])
    tick(A)
    m = last_to(net, 507)
    check("video without Upload -> asks 'Upload this video?' [Upload][Cancel]",
          "Upload this video" in m.get("text", "") and A.ledger.media_count() == n0)
    press("HilbertArchiveBot", 507, "up", m["message_id"])
    tick(A)
    check("tapping Upload archives the held video", A.ledger.media_count() == n0 + 1
          and f"#{n0 + 1} " in last_to(net, 507).get("caption", ""))

    print("\n11. Submissions Excel (what was added to the database and what not)")
    from openpyxl import load_workbook
    for n in (A, B):
        n.save()
    wb = load_workbook(B.subs_xlsx, read_only=True)
    rows = [r for r in wb.active.iter_rows(values_only=True)][1:]
    wb.close()
    results = [r[1] for r in rows]
    for r in rows:
        print("     ", r[0], r[2], r[1])
    check("beta's sheet shows added, duplicate and relayed videos",
          any(x.startswith("ADDED as #2") for x in results) and any(x.startswith("DUPLICATE of #1") for x in results)
          and any(x.startswith("SENT TO WRITER") for x in results) and any(x == "ADDED as #3" for x in results))
    check("ledger Excel exists next to it", os.path.exists(B.ledger_xlsx) and B.ledger_xlsx.endswith("Hilbertx_Ledger.xlsx"))

    # frames of the watermarked #1 for a visual check
    blob = net.blobs[e1["file_unique_id"]]
    p = os.path.join(OUT, "wm_1.mp4")
    open(p, "wb").write(blob)
    for t, n in (("0.8", "a"), ("2.4", "b")):
        subprocess.run([_bin("ffmpeg"), "-y", "-v", "error", "-ss", t, "-i", p, "-frames:v", "1",
                        os.path.join(OUT, f"frame_{n}.png")], check=True)
    subprocess.run([_bin("ffmpeg"), "-y", "-v", "error", "-i", os.path.join(OUT, "frame_a.png"),
                    "-i", os.path.join(OUT, "frame_b.png"), "-filter_complex", "hstack,scale=1600:-1",
                    os.path.join(OUT, "watermark_preview.png")], check=True)
    print(f"\nALL {len(PASS)} CHECKS PASSED.  Preview: {os.path.join(OUT, 'watermark_preview.png')}")


if __name__ == "__main__":
    main()
