"""Hilbert's Hotel demo: a whole simulated hotel in a few seconds, then plain Excel files to read.

    python hotel_demo.py

4 receptionists, 3 housekeepers (one cheats), 2 guests, real little MP4 videos made with ffmpeg.
Output: Database\\Hotel-Demo\\Hotel_Rooms.xlsx, Hotel_Archives.xlsx, Hotel_Accounts.xlsx, Hotel_Blocks.xlsx
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from hotel.agents import Guest, Housekeeper, Receptionist, Storage  # noqa: E402
from hotel.crypto import Key  # noqa: E402
from hotel.excel import export_all  # noqa: E402
from hotel.sim import World  # noqa: E402

WORK = os.path.join(ROOT, "tests", "out", "hotel-demo")
EXCEL = os.path.join(ROOT, "Database", "Hotel-Demo")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


def make_video(path, seconds, hue):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=360x640:r=30:d={seconds}",
                    "-vf", f"hue=h={hue}", "-c:v", "libx264", "-pix_fmt", "yuv420p", path], check=True)
    return path


class CheatingHousekeeper(Housekeeper):
    def _archive_new_rooms(self):
        super()._archive_new_rooms()
        for name in os.listdir(self.store.dir):
            with open(os.path.join(self.store.dir, name), "r+b") as f:
                f.seek(2000)
                f.write(b"FAKE")


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(WORK)
    w = World(4, seed=2026, drop=0.05, params={"epoch_blocks": 10, "free_checkins": 2})
    labels = {}
    for i, r in enumerate(w.receptionists):
        Receptionist(r, os.path.join(WORK, f"R{i + 1}"), deep=True)
    guests = []
    for name in ("Guest Anna", "Guest Ben"):
        n = w.add_node(name, Key.from_seed(name.encode()))
        guests.append(Guest(n, os.path.join(WORK, name)))
        labels[n.key.address] = name
    hks = []
    for name, cls in (("Housekeeper Kai", Housekeeper), ("Housekeeper Lea", Housekeeper),
                      ("Housekeeper Cheat", CheatingHousekeeper)):
        n = w.add_node(name, Key.from_seed(name.encode()))
        hks.append(cls(n, Storage(os.path.join(WORK, name, "shelf")), os.path.join(WORK, name, "tmp")))
        labels[n.key.address] = name
    anna, ben = guests
    print("Making 3 small test videos with ffmpeg ...")
    v = [make_video(os.path.join(WORK, f"clip{i}.mp4"), 2 + i, i * 90) for i in range(3)]
    w.run_until_height(2)

    print("Anna checks in 2 videos, Ben checks in 1 ...")
    anna.checkin(v[0], "Canal walk in the old town at sunset")
    anna.checkin(v[1], "Street food market on Saturday")
    ben.checkin(v[2], "Bike ride through the old town")
    w.loop.run(until=w.loop.t + 400, stop=lambda: len(anna.node.state.d["rooms"]) == 3 and all(
        r["status"] == "archived" for r in anna.node.state.d["rooms"]))
    print("Anna tries a 3rd check-in without a stay (should be refused) ...")
    make_video(os.path.join(WORK, "clip3.mp4"), 2, 200)
    anna.checkin(os.path.join(WORK, "clip3.mp4"), "Rainy morning at the station")
    w.run_until_height(anna.node.state.height + 30, [anna.node])
    print("Housekeeper Kai gives Anna 4 keys, she buys a stay and checks in again ...")
    hks[0].wallet.send("transfer", {"to": anna.address, "amount": 4})
    w.run_for(15)
    anna.stay(2)
    w.run_for(15)
    anna.checkin(os.path.join(WORK, "clip3.mp4"), "Rainy morning at the station")
    w.run_until_height(anna.node.state.height + 25, [anna.node])

    got = ben.watch(1)
    st = w.receptionists[0].state
    print(f"\nBen watched room #1 -> {got}")
    print(f"Blocks: {st.height}   Rooms: {len(st.d['rooms'])}   Keys in circulation: {st.d['supply']}")
    for r in st.d["rooms"]:
        print(f"  room #{r['number']}: {r['status']:9} {r['description']}")
    for h in hks:
        print(f"  {labels[h.address]:18} keys = {st.account(h.address)['balance']}")
    for f in export_all(st, EXCEL, w.receptionists[0].blocks, labels):
        print("Excel:", f)


if __name__ == "__main__":
    main()
