"""Seeders: a Telegram channel as the shelf, joining a public hub from behind a router.

Part A: TelegramShelf on (fake) Telegram, and moving an old disk shelf into it.
Part B: `hilbertx seed` first-run setup (token + "add me as admin to a channel").
Part C: a real hotel over HTTP: 4 receptionists + the front desk (its shelf is the archive
        channel) on a public hub, and a seeder that only pulls from that hub. A user uploads in
        Telegram, the seeder keeps the video in its own channel and earns keys; its computer
        keeps no video. Then the Feed channel.

Run:  python tests/hotel_seed_test.py
"""
import os
import shutil
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
sys.stdout.reconfigure(encoding="utf-8")

from fake_tg import FakeBot, FakeNet                              # noqa: E402
from hotel import seed                                            # noqa: E402
from hotel.agents import Housekeeper, Receptionist, Storage, TelegramShelf, fetch  # noqa: E402
from hotel.crypto import Key, file_sha256                         # noqa: E402
from hotel.desk import FrontDesk                                  # noqa: E402
from hotel.hub import Hub, RealLoop                               # noqa: E402
from hotel.node import Node                                       # noqa: E402
from hotel.sim import make_genesis                                # noqa: E402
import hotel_node                                                 # noqa: E402

OUT = os.path.join(ROOT, "tests", "out", "hotel-seed")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
ARCHIVE, SHELF, FEED = -1009000000001, -1009000000002, -1009000000003
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("  PASS " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def make_video(path, seconds, hue):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=360x640:r=30:d={seconds}",
                    "-vf", f"hue=h={hue}", "-c:v", "libx264", "-pix_fmt", "yuv420p", path], check=True)
    return path


def files_in(d, exts=(".mp4", ".bin", ".part", ".tg", ".get", ".move")):
    return [os.path.join(r, f) for r, _, fs in os.walk(d) for f in fs if f.endswith(exts)]


# ====================================================================== A
def part_a():
    print("\nA. A Telegram channel as a shelf")
    d = os.path.join(OUT, "a")
    tg = FakeNet()
    tg.members[SHELF].add("seedbot")
    api = FakeBot(tg, "seedbot")
    shelf = TelegramShelf(api, SHELF, os.path.join(d, "shelf.json"), os.path.join(d, "tmp"),
                          location_base="http://hub.example/relay/S-abc/")
    v = make_video(os.path.join(d, "holiday.mp4"), 1, 30)
    sha = file_sha256(v)
    shelf.put(v, sha)
    post = tg.chats[SHELF]["msgs"][1]
    check("put → one document post in the channel", shelf.has(sha) and "document" in post)
    check("the post shows the fingerprint, never the original file name",
          sha in post["caption"] and "holiday" not in post["document"]["file_name"])
    check("nothing of the video stays on this computer", not os.path.exists(v) and not files_in(d))
    p = shelf.local(sha)
    check("local() brings it back for a moment, same SHA-256", p and file_sha256(p) == sha)
    shelf.release(p)
    check("release() deletes that temporary copy", not os.path.exists(p))
    check("location = the relay address + SHA", shelf.location(sha) == "http://hub.example/relay/S-abc/" + sha)
    again = TelegramShelf(api, SHELF, os.path.join(d, "shelf.json"), os.path.join(d, "tmp"))
    check("the small index survives a restart", again.has(sha))
    shelf.max_size = 10
    v2 = make_video(os.path.join(d, "big.mp4"), 1, 90)
    try:
        shelf.put(v2, file_sha256(v2))
        check("files over the Telegram download limit are refused", False)
    except ValueError:
        check("files over the Telegram download limit are refused", True)
    shelf.max_size = TelegramShelf.max_size
    tg.down.add("seedbot")
    check("Telegram unreachable → no copy, but the room is not forgotten", shelf.local(sha) is None and shelf.has(sha))
    tg.down.discard("seedbot")
    shelf.delete(sha)
    check("delete removes the post and the index entry", not shelf.has(sha) and 1 not in tg.chats[SHELF]["msgs"])

    disk = Storage(os.path.join(d, "old-disk-shelf"))
    v3 = make_video(os.path.join(d, "old.mp4"), 1, 150)
    s3 = file_sha256(v3)
    disk.put(v3, s3)
    hotel_node.move_to_telegram(disk, shelf, log=lambda *x: None)
    check("an old disk shelf moves into Telegram (deleted here only after it came back intact)",
          shelf.has(s3) and not disk.has(s3))


# ====================================================================== B
def part_b():
    print("\nB. hilbertx seed: first-run setup")
    tg = FakeNet()
    api = FakeBot(tg, "mybot")
    said = []
    tg.queues["mybot"].append({"update_id": 1, "my_chat_member": {
        "chat": {"id": -100555, "type": "channel", "title": "Shelf"},
        "new_chat_member": {"status": "administrator", "can_post_messages": False}}})
    tg.queues["mybot"].append({"update_id": 2, "my_chat_member": {
        "chat": {"id": -100777, "type": "supergroup", "title": "A group"},
        "new_chat_member": {"status": "administrator"}}})
    tg.queues["mybot"].append({"update_id": 3, "my_chat_member": {
        "chat": {"id": -100666, "type": "channel", "title": "My Hilbertx Shelf"},
        "new_chat_member": {"status": "administrator", "can_post_messages": True}}})
    got = seed.wait_for_shelf(api, log=said.append, seconds=5)
    check("waits until the bot is admin of a channel where it may post", got == (-100666, "My Hilbertx Shelf"), str(got))
    check("explains when it may not post", any("Post messages" in s for s in said))


# ====================================================================== C
def part_c():
    print("\nC. A seeder at home joins the hotel over HTTP")
    d = os.path.join(OUT, "c")
    params = {"free_checkins": 5, "epoch_blocks": 6, "replicas": 3}
    genesis, keys = make_genesis(4, chain="hilbertx-seed-test", params=params)
    tg = FakeNet()
    tg.members[ARCHIVE].add("deskbot")
    tg.members[FEED].add("deskbot")
    tg.members[SHELF].add("seedbot")
    desk_api, seed_api = FakeBot(tg, "deskbot"), FakeBot(tg, "seedbot")
    quiet = lambda *x: None  # noqa: E731

    # ---- the public hotel: 4 receptionists + the desk, one hub
    loop = RealLoop()
    hub = Hub(loop, listen=("127.0.0.1", 0), log=quiet)
    hub.genesis = genesis
    url = f"http://127.0.0.1:{hub.port}"
    nodes = []
    for i, k in enumerate(keys):
        n = Node(f"R{i + 1}", genesis, hub, loop, key=k)
        n.block_gap = 0.2
        hub.add(n)
        nodes.append(n)
        Receptionist(n, os.path.join(d, f"R{i + 1}"))
    dnode = Node("desk", genesis, hub, loop, key=Key.from_seed(b"desk"))
    hub.add(dnode)
    dshelf = TelegramShelf(desk_api, ARCHIVE, os.path.join(d, "desk", "shelf.json"), os.path.join(d, "desk", "tmp"),
                           location_base=url + "/file/")
    hub.shelves.append(dshelf)
    desk = FrontDesk(dnode, desk_api, {"data_dir": os.path.join(d, "desk"), "salt": "s", "archive_chat_id": ARCHIVE,
                                       "operators": [999]}, dshelf, log=quiet)
    desk.hub_url = lambda: "https://words-here.trycloudflare.com"
    for n in nodes + [dnode]:
        n.start()

    # ---- the seeder: first-run setup against the hub, then start (no listening port)
    sd = os.path.join(d, "seeder-home")
    tg.queues["seedbot"].append({"update_id": 1, "my_chat_member": {
        "chat": {"id": SHELF, "type": "channel", "title": "My Hilbertx Shelf"},
        "new_chat_member": {"status": "administrator", "can_post_messages": True}}})
    cfg = seed.prepare(sd, join=url, token="123:fake", api_factory=lambda t: seed_api, log=quiet)
    check("setup: shelf channel found, genesis fetched from the hub", cfg["shelf_chat"] == SHELF and
          os.path.exists(os.path.join(sd, "genesis.json")))
    sloop = RealLoop()
    shub, snode, keeper, sshelf = seed.start(sd, cfg, seed_api, sloop, log=quiet)
    check("the seeder does not listen on any port", shub.server is None)

    stop = threading.Event()

    def seeder_loop():
        while not stop.is_set():
            sloop.run_for(0.1, log=quiet)
    threading.Thread(target=seeder_loop, daemon=True).start()

    def run(cond, secs):
        end = time.time() + secs
        while time.time() < end:
            loop.run_for(0.1, log=quiet)
            desk.tick(poll=0)
            if cond():
                return True
        return False

    ok = run(lambda: snode.state.height >= nodes[0].state.height - 1 and snode.state.height >= 3, 40)
    check("the seeder catches up with the chain through the hub", ok,
          f"seeder {snode.state.height} vs {nodes[0].state.height}")

    # ---- a user uploads in Telegram
    v = make_video(os.path.join(d, "v.mp4"), 2, 40)
    sha = file_sha256(v)
    tg.queues["deskbot"].append({"update_id": next(tg.upd_id), "callback_query": {
        "id": "cb", "from": {"id": 111}, "data": "up", "message": {"chat": {"id": 111}}}})
    tg.user_send("deskbot", 111, video=v, caption="Canal walk in the old town at sunset")
    me = snode.key.address

    def seeder_claim():
        st = nodes[0].state
        return next((c for c in st.d["claims"].values() if c["housekeeper"] == me), None)
    ok = run(lambda: (seeder_claim() or {}).get("status") == "accepted", 120)
    c = seeder_claim() or {}
    check("the seeder archives the room and the receptionists accept its copy", ok, str(c.get("status")))
    check("its location is tg://<seeder>/<sha>: in its channel, reachable through any hub (no address on the chain)",
          c.get("location", "") == f"tg://{cfg['client']}/{sha}", c.get("location"))
    check("the seeder's copy lives in its own channel", sshelf.has(sha) and any(
        "document" in m for m in tg.chats[SHELF]["msgs"].values()))
    check("no video on the seeder's computer", not files_in(sd), str(files_in(sd)))
    check("no video on the desk's computer either (its shelf is the archive channel)",
          not files_in(os.path.join(d, "desk")), str(files_in(os.path.join(d, "desk"))))
    got = os.path.join(d, "via-relay.mp4")
    try:
        fetch(c["location"], got, os.path.getsize(v))
        check("anyone can fetch the seeder's copy through the hub, SHA-checked", file_sha256(got) == sha)
    except Exception as e:
        check("anyone can fetch the seeder's copy through the hub, SHA-checked", False, repr(e))
    dshelf.delete(sha)
    got2 = os.path.join(d, "via-hub-file.mp4")
    try:
        fetch(f"{url}/file/{sha}", got2, os.path.getsize(v))
        check("hub /file/<sha> finds a seeder that has it when the hub itself has no copy", file_sha256(got2) == sha)
    except Exception as e:
        check("hub /file/<sha> finds a seeder that has it when the hub itself has no copy", False, repr(e))
    check("archiving earned keys", nodes[0].state.account(me)["balance"] >= 10,
          str(nodes[0].state.account(me)["balance"]))

    bal0 = nodes[0].state.account(me)["balance"]
    ok = run(lambda: nodes[0].state.account(me)["balance"] > bal0, 90)
    check("every epoch it proves it still has the video (piece read from Telegram) → more keys", ok,
          f"{bal0} → {nodes[0].state.account(me)['balance']}")
    check("... and still keeps no video on disk", not files_in(sd), str(files_in(sd)))

    # ---- the Feed channel
    tg.user_send("deskbot", 999, text=f"/feed {FEED}")
    ok = run(lambda: any("Hilbertx #1" in (m.get("caption") or "") for m in tg.chats.get(FEED, {}).get("msgs", {}).values()), 30)
    check("operator /feed → archived rooms are posted to the public Feed channel", ok)
    post = next((m for m in tg.chats.get(FEED, {}).get("msgs", {}).values()), {})
    btn = ((post.get("reply_markup") or {}).get("inline_keyboard") or [[{}]])[0][0]
    check("each Feed post has a button that opens the bot on that room", btn.get("url", "").endswith("?start=r1"),
          str(btn))
    k = len(tg.inbox[222])
    tg.user_send("deskbot", 222, text="/start r1")
    run(lambda: len(tg.inbox[222]) > k + 1, 20)
    vids = [m for _, m in tg.inbox[222][k:] if m.get("video")]
    check("tapping it (/start r1) shows room #1", vids and "Hilbertx #1" in vids[0].get("caption", ""))

    k = len(tg.inbox[333])
    tg.user_send("deskbot", 333, text="/seed")
    run(lambda: len(tg.inbox[333]) > k, 10)
    t = (tg.inbox[333][-1][1].get("text") or "") if tg.inbox[333] else ""
    check("/seed explains the 4 steps with the hotel's current address",
          "@BotFather" in t and "hilbertx seed --join https://words-here.trycloudflare.com" in t and "pip install" in t, t)

    stop.set()
    hub.close()


def main():
    t = time.time()
    shutil.rmtree(OUT, ignore_errors=True)
    for x in ("a", "c"):
        os.makedirs(os.path.join(OUT, x))
    part_a()
    part_b()
    part_c()
    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed in {time.time() - t:.1f}s")
    sys.stdout.flush()
    os._exit(1 if bad else 0)


if __name__ == "__main__":
    main()
