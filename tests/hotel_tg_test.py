"""Hilbert's Hotel + Telegram front desk, offline.

Part A: fake Telegram (tests/fake_tg.py) + simulated receptionists: what a user sees.
Part B: real HTTP between two hubs on this computer (receptionists split over two "computers").
Part C: hotel_node.py init/export.

Run:  python tests/hotel_tg_test.py
"""
import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
sys.stdout.reconfigure(encoding="utf-8")

from fake_tg import FakeBot, FakeNet                              # noqa: E402
from hilbert.media import watermark                               # noqa: E402
from hotel.agents import Housekeeper, Receptionist, Storage, fetch  # noqa: E402
from hotel.crypto import Key, file_sha256                         # noqa: E402
from hotel.desk import FrontDesk                                  # noqa: E402
from hotel.hub import Hub, RealLoop                               # noqa: E402
from hotel.node import Node                                       # noqa: E402
from hotel.sim import World, make_genesis                         # noqa: E402

OUT = os.path.join(ROOT, "tests", "out", "hotel-tg")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
ARCHIVE = -1009000000001
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("  PASS " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def make_video(path, seconds, hue):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=360x640:r=30:d={seconds}",
                    "-vf", f"hue=h={hue}", "-c:v", "libx264", "-pix_fmt", "yuv420p", path], check=True)
    return path


class RecordingBot(FakeBot):
    """Remembers every text as it was shown (Telegram edits change one message in place)."""

    def __init__(self, net, username):
        super().__init__(net, username)
        self.shown = {}

    def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.shown.setdefault(chat_id, []).append(text)
        return super().send_message(chat_id, text, reply_markup, **kw)

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.shown.setdefault(chat_id, []).append(text)
        return super().edit_message_text(chat_id, message_id, text, reply_markup)


def inbox_text(net, uid, since=0):
    return [m.get("text") or m.get("caption") or "" for _, m in net.inbox[uid][since:]]


def videos(net, uid, since=0):
    return [m for _, m in net.inbox[uid][since:] if m.get("video")]


# ====================================================================== A
def part_a():
    print("\nA. Front desk on (fake) Telegram")
    d = os.path.join(OUT, "a")
    w = World(4, seed=4, params={"free_checkins": 2, "epoch_blocks": 10})
    for i, r in enumerate(w.receptionists):
        Receptionist(r, os.path.join(d, f"R{i + 1}"))
    tg = FakeNet()
    tg.members[ARCHIVE].add("deskbot")
    api = RecordingBot(tg, "deskbot")
    dnode = w.add_node("desk", Key.from_seed(b"desk"))
    shelf = Storage(os.path.join(d, "desk-shelf"))
    Housekeeper(dnode, shelf, os.path.join(d, "desk-tmp"))
    h2 = w.add_node("H2", Key.from_seed(b"h2"))
    Housekeeper(h2, Storage(os.path.join(d, "h2-shelf")), os.path.join(d, "h2-tmp"))
    rendered = []

    def render(src, dst, n):
        rendered.append(n)
        watermark(src, dst, n, "@HilbertxOfficial")

    desk = FrontDesk(dnode, api, {"data_dir": os.path.join(d, "desk"), "salt": "test-salt", "archive_chat_id": ARCHIVE,
                                  "operators": [999]}, shelf, log=lambda *x: None, render=render)

    def poll():
        desk.tick(poll=0)
        w.loop.schedule(0.5, poll)
    poll()

    def press(uid, data, msg):
        tg.queues["deskbot"].append({"update_id": next(tg.upd_id), "callback_query": {
            "id": "cb", "from": {"id": uid}, "data": data, "message": msg}})

    def wait_for(cond, secs=120):
        return w.loop.run(until=w.loop.t + secs, stop=cond)

    v = [make_video(os.path.join(d, f"v{i}.mp4"), 2, i * 70) for i in range(4)]
    w.run_until_height(2)
    ANNA, BEN = 111, 222

    tg.user_send("deskbot", ANNA, text="/start")
    wait_for(lambda: len(tg.inbox[ANNA]) >= 1, 10)
    hello = tg.inbox[ANNA][-1][1]
    check("/start: welcome + two glass buttons, Upload and Watch", "Hilbert's Hotel" in hello["text"]
          and [b["callback_data"] for b in hello["reply_markup"]["inline_keyboard"][0]] == ["up", "watch"])
    press(ANNA, "up", hello)
    tg.user_send("deskbot", ANNA, video=v[0], caption="Canal walk in the old town at sunset")
    ok = wait_for(lambda: videos(tg, ANNA), 200)
    msgs = api.shown[ANNA]
    check("Anna's upload: 1/3 → 2/3 → 3/3 room shown while it happens",
          any("1/3" in t for t in msgs) and any("2/3" in t for t in msgs) and any("Room #1" in t for t in msgs), str(msgs))
    vid = videos(tg, ANNA)
    check("Anna gets her video back once archived, as room #1", ok and "Archived in room #1" in (vid[0].get("caption") or ""),
          str([m.get("caption") for m in vid]))
    check("it was watermarked with its room number (#1)", rendered == [1], str(rendered))
    st = dnode.state
    check("on the chain: room #1, archived by 2 housekeepers", st.room(1) and st.room(1)["status"] == "archived"
          and len(st.locations(1)) == 2)

    n0 = len(tg.inbox[BEN])
    tg.user_send("deskbot", BEN, video=v[1])          # no Upload tap, no caption
    wait_for(lambda: len(tg.inbox[BEN]) > n0, 10)
    confirm = tg.inbox[BEN][-1][1]
    check("video without tapping Upload → asks to confirm", "Check this video in" in confirm["text"])
    press(BEN, "up", confirm)
    wait_for(lambda: any("Write a short description" in t for t in inbox_text(tg, BEN)), 30)
    check("no caption → the desk asks for a description",
          any("Write a short description" in t for t in inbox_text(tg, BEN)))
    tg.user_send("deskbot", BEN, text="ok")
    wait_for(lambda: any("Please write it again" in t for t in inbox_text(tg, BEN)), 10)
    check("too-short description → explains and asks again",
          any("too short" in t and "again" in t for t in inbox_text(tg, BEN)), str(inbox_text(tg, BEN)[-2:]))
    tg.user_send("deskbot", BEN, text="Street food market on Saturday")
    ok = wait_for(lambda: videos(tg, BEN), 200)
    check("Ben's video → room #2, delivered", ok and "room #2" in (videos(tg, BEN)[0].get("caption") or ""))

    k = len(tg.inbox[BEN])
    menu_msg = tg.inbox[BEN][-1][1]
    press(BEN, "watch", menu_msg)
    wait_for(lambda: any("Type a room number" in t for t in api.shown[BEN][-1:]), 10)
    check("▶️ Watch → asks for a room number, offers Latest / Random",
          "Type a room number (1–2)" in api.shown[BEN][-1], api.shown[BEN][-1])
    press(BEN, "latest", menu_msg)
    wait_for(lambda: videos(tg, BEN, k), 20)
    got = videos(tg, BEN, k)
    check("🆕 Latest → the newest room (#2)", got and "Hilbertx #2" in got[0].get("caption", ""))
    nav = [b["callback_data"] for b in got[0]["reply_markup"]["inline_keyboard"][0]] if got else []
    check("under a video: ◀ #1 to browse to the previous room", nav == ["w:1"], str(nav))
    k = len(tg.inbox[BEN])
    press(BEN, "w:1", got[0])
    wait_for(lambda: videos(tg, BEN, k), 20)
    got = videos(tg, BEN, k)
    nav = [b["callback_data"] for b in got[0]["reply_markup"]["inline_keyboard"][0]] if got else []
    check("◀ opens room #1, which offers #2 ▶", got and "Hilbertx #1" in got[0]["caption"] and nav == ["w:2"], str(nav))
    k = len(tg.inbox[BEN])
    press(BEN, "random", menu_msg)
    wait_for(lambda: videos(tg, BEN, k), 20)
    check("🎲 Random → some archived room", bool(videos(tg, BEN, k)))

    k = len(tg.inbox[BEN])
    tg.user_send("deskbot", BEN, text="1")
    wait_for(lambda: videos(tg, BEN, k), 20)
    got = videos(tg, BEN, k)
    check("typing a room number (1) → that video arrives", got and "Hilbertx #1" in got[0].get("caption", ""))
    check("second viewing reuses the archived rendition (no re-encode)", rendered == [1, 2], str(rendered))
    k = len(tg.inbox[BEN])
    tg.user_send("deskbot", BEN, text="#99")
    wait_for(lambda: len(tg.inbox[BEN]) > k, 10)
    check("unknown room → friendly answer", "no room #99" in inbox_text(tg, BEN, k)[0], str(inbox_text(tg, BEN, k)))

    k = len(tg.inbox[BEN])
    press(BEN, "up", tg.inbox[BEN][-1][1])
    tg.user_send("deskbot", BEN, video=v[0], caption="Trying to upload Anna's video again")
    wait_for(lambda: videos(tg, BEN, k), 30)
    got = videos(tg, BEN, k)
    check("duplicate video → 'already in room #1' and the video", got and "already in room #1" in got[0]["caption"])

    k = len(tg.inbox[ANNA])
    press(ANNA, "up", tg.inbox[ANNA][-1][1])
    tg.user_send("deskbot", ANNA, video=v[2], caption="Bike ride through the old town")
    wait_for(lambda: videos(tg, ANNA, k), 200)
    press(ANNA, "up", tg.inbox[ANNA][-1][1])
    tg.user_send("deskbot", ANNA, video=v[3], caption="Rainy morning at the station")
    wait_for(lambda: any("free check-ins" in t for t in inbox_text(tg, ANNA, k)), 60)
    check("after the free check-ins → explains keys and stays",
          any("free check-ins" in t for t in inbox_text(tg, ANNA, k)), str(inbox_text(tg, ANNA, k)[-2:]))
    k = len(tg.inbox[ANNA])
    tg.user_send("deskbot", ANNA, text="/keys")
    wait_for(lambda: len(tg.inbox[ANNA]) > k, 10)
    t = inbox_text(tg, ANNA, k)[0]
    check("/keys shows her hotel account", "Keys: 0" in t and "Free check-ins left: 0" in t and "hx" in t, t)
    k = len(tg.inbox[999])
    tg.user_send("deskbot", 999, text="/status")
    wait_for(lambda: len(tg.inbox[999]) > k, 10)
    check("operator /status", "rooms" in inbox_text(tg, 999, k)[0])
    keyfiles = os.listdir(os.path.join(d, "desk", "users"))
    check("each user has their own key; Telegram ids are not stored in clear",
          len(keyfiles) == 2 and not any(str(x) in "".join(keyfiles) for x in (ANNA, BEN)))
    accts = {a for a in dnode.state.d["accounts"]}
    check("rooms are signed by the users' own accounts, not the desk's",
          dnode.state.room(1)["guest"] != dnode.key.address and dnode.state.room(1)["guest"] in accts)


# ====================================================================== B
def part_b():
    print("\nB. Two computers (real HTTP hubs on localhost)")
    loop = RealLoop()
    genesis, keys = make_genesis(4, chain="hilbertx-http-test")
    import hotel.node as N
    a = Hub(loop, listen=("127.0.0.1", 0), log=lambda *x: None)
    b = Hub(loop, listen=("127.0.0.1", 0), log=lambda *x: None)
    a.add_peer(f"http://127.0.0.1:{b.port}")
    b.add_peer(f"http://127.0.0.1:{a.port}")
    nodes = []
    for i, k in enumerate(keys):
        hub = a if i < 2 else b
        n = Node(f"R{i + 1}", genesis, hub, loop, key=k)
        n.block_gap = 0.2
        hub.add(n)
        nodes.append(n)
    for n in nodes:
        n.start()
    t = time.time()
    while time.time() - t < 30 and min(n.state.height for n in nodes) < 3:
        loop.run_for(0.2, log=lambda *x: None)
    check("4 receptionists on 2 'computers' agree over HTTP", min(n.state.height for n in nodes) >= 3,
          str([n.state.height for n in nodes]))
    ids = {tuple(n.state.last_hash for n in nodes if n.state.height == nodes[0].state.height)}
    check("... on one chain", len(ids) == 1)

    for n in nodes:
        n.idle_gap = 2.0
    h0, t0 = nodes[0].state.height, time.time()
    loop.run_for(6, log=lambda *x: None)
    made = nodes[0].state.height - h0
    check("quiet hotel: no empty block spam (idle gap 2 s → ~3 blocks in 6 s, not ~30)", made <= 5, f"{made} blocks")

    shelf = Storage(os.path.join(OUT, "b-shelf"), f"http://127.0.0.1:{a.port}")
    src = make_video(os.path.join(OUT, "b.mp4"), 1, 10)
    sha = file_sha256(src)
    shutil.copyfile(src, shelf.path(sha))
    a.shelves.append(shelf)
    dst = os.path.join(OUT, "b-fetched.mp4")
    fetch(shelf.location(sha), dst, os.path.getsize(src))
    check("a housekeeper's copy is served over HTTP and arrives intact", file_sha256(dst) == sha)
    try:
        fetch(f"http://127.0.0.1:{a.port}/file/../../secret", dst, 10)
        check("no path tricks on the file server", False)
    except Exception:
        check("no path tricks on the file server", True)
    try:
        fetch(shelf.location(sha), dst, 100)
        check("a file bigger than announced is cut off", False)
    except Exception:
        check("a file bigger than announced is cut off", True)
    a.close()
    b.close()
    for n in nodes:
        n.stop()


# ====================================================================== C
def part_c():
    print("\nC. hotel_node.py init / export")
    d = os.path.join(OUT, "c-net")
    py = sys.executable
    r = subprocess.run([py, os.path.join(ROOT, "hotel_node.py"), "init", "--dir", d, "--receptionists", "4"],
                       capture_output=True, text=True)
    check("init makes keys, genesis.json and run.json", r.returncode == 0 and
          all(os.path.exists(os.path.join(d, f)) for f in ("genesis.json", "run.json", "keys/R4.key", "keys/desk.key")),
          r.stderr[-300:])
    r2 = subprocess.run([py, os.path.join(ROOT, "hotel_node.py"), "init", "--dir", d], capture_output=True, text=True)
    check("init refuses to overwrite an existing hotel", r2.returncode != 0)
    r3 = subprocess.run([py, os.path.join(ROOT, "hotel_node.py"), "export", "--dir", d, "--out",
                         os.path.join(OUT, "c-excel")], capture_output=True, text=True)
    check("export writes the 4 Excel views", r3.returncode == 0 and len(os.listdir(os.path.join(OUT, "c-excel"))) == 4,
          r3.stderr[-300:])


def main():
    t = time.time()
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT)
    part_a()
    part_b()
    part_c()
    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed in {time.time() - t:.1f}s")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
