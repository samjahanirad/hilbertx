"""Run Hilbert's Hotel for real.

  python hotel_node.py init   --dir hotelnet/main [--receptionists 4] [--free-checkins 10]
  python hotel_node.py run    --dir hotelnet/main
  python hotel_node.py export --dir hotelnet/main        (Excel views, also written while running)

`init` makes a new hotel: receptionist keys, a desk key, genesis.json and run.json.
`run` starts every node listed in run.json in this process, the HTTP hub for other computers,
and the Telegram front desk if a node has a "telegram" section. Keys stay in <dir>/keys (never share).
"""
import argparse
import json
import os
import re
import secrets
import subprocess
import threading
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from hotel import agents  # noqa: E402
from hotel.agents import Housekeeper, Receptionist, Storage, TelegramShelf  # noqa: E402
from hotel.crypto import file_sha256  # noqa: E402
from hotel.crypto import Key, address  # noqa: E402
from hotel.excel import export_all  # noqa: E402
from hotel.hub import Hub, RealLoop  # noqa: E402
from hotel.node import Node  # noqa: E402

EXCEL_EVERY = 30.0


def p(d, *parts):
    return os.path.join(d, *parts)


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)


def cmd_init(a):
    d = os.path.abspath(a.dir)
    if os.path.exists(p(d, "genesis.json")):
        sys.exit(f"{d} already has a hotel; pick another --dir")
    os.makedirs(p(d, "keys"), exist_ok=True)
    vals, nodes = [], []
    for i in range(1, a.receptionists + 1):
        k = Key.generate()
        k.save(p(d, "keys", f"R{i}.key"))
        vals.append({"pub": k.pub, "power": 10, "name": f"Receptionist {i}"})
        nodes.append({"name": f"R{i}", "key": f"keys/R{i}.key", "receptionist": True})
    desk = Key.generate()
    desk.save(p(d, "keys", "desk.key"))
    nodes.append({"name": "desk", "key": "keys/desk.key", "housekeeper": True,
                  "telegram": {"token_file": a.token_file or "", "handle": a.handle, "archive_chat_id": a.archive,
                               "operators": a.operator, "max_mb": 20, "watermark": True,
                               "store_in_telegram": True, "salt": secrets.token_hex(16)}})
    genesis = {"chain_id": a.chain, "time": int(time.time() * 1000), "validators": vals, "accounts": {},
               "params": {"free_checkins": a.free_checkins}}
    save_json(p(d, "genesis.json"), genesis)
    save_json(p(d, "run.json"), {"listen": ["127.0.0.1", a.port], "public_url": f"http://127.0.0.1:{a.port}",
                                 "peers": [], "idle_gap": 60, "block_gap": 1.0,
                                 "excel_dir": os.path.join(ROOT, "Database", "Hotel"), "nodes": nodes})
    print(f"New hotel '{a.chain}' in {d}\n  {a.receptionists} receptionists, desk key {desk.address}\n"
          f"  edit run.json (telegram.token_file, archive_chat_id) then: python hotel_node.py run --dir {a.dir}")


def labels_for(genesis, run, d):
    out = {}
    for v in genesis["validators"]:
        out[address(v["pub"])] = v.get("name", "")
    for n in run["nodes"]:
        if not n.get("receptionist"):
            out[Key.load(p(d, n["key"])).address] = "Desk " + n["name"]
    return out


def cmd_run(a):
    d = os.path.abspath(a.dir)
    genesis, run = load_json(p(d, "genesis.json")), load_json(p(d, "run.json"))
    log_path = p(d, "hotel.log")

    def log(*parts):
        line = time.strftime("%H:%M:%S ") + " ".join(map(str, parts))
        print(line, flush=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    loop = RealLoop()
    hub = Hub(loop, listen=tuple(run["listen"]) if run.get("listen") else None, peers=run.get("peers", []), log=log)
    hub.genesis = genesis                       # served at /genesis so seeders can join
    if hub.port:
        agents.RELAY_BASES[:] = [f"http://127.0.0.1:{hub.port}"]   # our receptionists reach seeders here
    public = {"url": run.get("public_hub")}
    tunnel = start_tunnel(hub.port, public, log) if run.get("tunnel") and hub.port else None
    nodes, desk = [], None
    for spec in run["nodes"]:
        key = Key.load(p(d, spec["key"]))
        node = Node(spec["name"], genesis, hub, loop, key=key, data_dir=p(d, "data", spec["name"]),
                    log=lambda *x: log(*x) if "committed" not in str(x[1:2]) else None)
        node.block_gap, node.idle_gap = run.get("block_gap", 1.0), run.get("idle_gap", 60)
        hub.add(node)
        nodes.append(node)
        tmp = p(d, "data", spec["name"], "tmp")
        if spec.get("receptionist"):
            Receptionist(node, tmp, deep=True)
        tg = spec.get("telegram")
        api = None
        if tg and tg.get("token_file"):
            from hilbert.tg import BotAPI
            token_file = tg["token_file"] if os.path.isabs(tg["token_file"]) else p(d, tg["token_file"])
            with open(token_file, encoding="utf-8") as f:
                api = BotAPI(f.read().strip())
        shelf = None
        if spec.get("housekeeper") or spec.get("telegram"):
            disk = Storage(p(d, "data", spec["name"], "shelf"), run.get("public_url"))
            shelf = disk
            if api and tg.get("store_in_telegram") and tg.get("archive_chat_id"):
                base = (run.get("public_url") or "").rstrip("/")
                shelf = TelegramShelf(api, tg["archive_chat_id"], p(d, "data", spec["name"], "shelf.json"),
                                      p(d, "data", spec["name"], "shelf-tmp"),
                                      location_base=f"{base}/file/" if base else None)
                move_to_telegram(disk, shelf, log)
            hub.shelves.append(shelf)
        if spec.get("housekeeper"):
            Housekeeper(node, shelf, tmp)
        if api:
            from hotel.desk import FrontDesk
            render = None
            if tg.get("watermark", True):
                from hilbert.media import watermark
                handle = tg.get("handle", "@HilbertxOfficial")
                render = lambda src, dst, n: watermark(src, dst, n, handle)  # noqa: E731
            desk = FrontDesk(node, api, dict(tg, data_dir=p(d, "data", spec["name"])), shelf, log=log,
                             render=render)
            desk.hub_url = lambda: public["url"]
            me = api.get_me()
            log(f"front desk = @{me.get('username')}")
    for n in nodes:
        n.start()
    log(f"hotel '{genesis['chain_id']}' running: {len(nodes)} nodes here, {len(run.get('peers', []))} peer computers")
    excel_dir, labels = run.get("excel_dir"), labels_for(genesis, run, d)
    last_excel, last_h = 0.0, -1
    try:
        while True:
            wait = loop.run_due(log)
            if desk:
                try:
                    desk.tick(poll=0 if wait < 0.5 else 1)
                except Exception as e:
                    log("telegram:", repr(e))
                    time.sleep(2)
            else:
                time.sleep(max(0.0, min(wait, 0.2)))
            top = max(nodes, key=lambda n: n.state.height)
            if excel_dir and top.state.height != last_h and time.time() - last_excel > EXCEL_EVERY:
                try:
                    export_all(top.state, excel_dir, top.blocks, labels)
                    last_h, last_excel = top.state.height, time.time()
                except PermissionError:
                    last_excel = time.time()       # open in Excel right now: try again later
    except KeyboardInterrupt:
        log("stopped")
    finally:
        if tunnel:
            tunnel.terminate()


def start_tunnel(port, public, log):
    """A free Cloudflare quick tunnel to our hub (no account, no router change). Its address is new
    at every start; the bot's /seed always shows the current one. Needs cloudflared on PATH
    (or CLOUDFLARED_BIN)."""
    exe = os.environ.get("CLOUDFLARED_BIN") or shutil.which("cloudflared")
    if not exe:
        log("tunnel: cloudflared not found, no public address")
        return None
    proc = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace")

    def watch():
        for line in proc.stderr:
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and public["url"] != m.group(0):
                public["url"] = m.group(0)
                log(f"tunnel: public address {public['url']}")
        log("tunnel: cloudflared stopped")
    threading.Thread(target=watch, daemon=True).start()
    return proc


def move_to_telegram(disk, shelf, log):
    """Old videos on disk -> the Telegram shelf. A file is deleted here only after it came back
    from Telegram with the same SHA-256."""
    for sha in disk.shas():
        if not shelf.has(sha):
            tmp = os.path.join(shelf.tmp, sha + ".move")
            shutil.copyfile(disk.path(sha), tmp)
            shelf.put(tmp, sha)
        back = shelf.local(sha)
        try:
            ok = back is not None and file_sha256(back) == sha
        finally:
            shelf.release(back)
        if ok:
            disk.delete(sha)
            log(f"shelf: {sha[:12]}… now kept in Telegram, removed from this computer")
        else:
            log(f"shelf: {sha[:12]}… could not be verified in Telegram, kept on disk")


def cmd_export(a):
    d = os.path.abspath(a.dir)
    genesis, run = load_json(p(d, "genesis.json")), load_json(p(d, "run.json"))
    best = None
    loop = RealLoop()
    hub = Hub(loop)
    for spec in run["nodes"]:
        node = Node(spec["name"], genesis, hub, loop, data_dir=p(d, "data", spec["name"]))
        if not best or node.state.height > best.state.height:
            best = node
    out = a.out or run.get("excel_dir") or p(d, "excel")
    for f in export_all(best.state, out, best.blocks, labels_for(genesis, run, d)):
        print(f)


def main():
    ap = argparse.ArgumentParser(description="Hilbert's Hotel node runner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--dir", required=True)
    i.add_argument("--chain", default="hilbertx-hotel-1")
    i.add_argument("--receptionists", type=int, default=4)
    i.add_argument("--free-checkins", type=int, default=10)
    i.add_argument("--port", type=int, default=7700)
    i.add_argument("--token-file")
    i.add_argument("--handle", default="@HilbertxOfficial")
    i.add_argument("--archive", type=int)
    i.add_argument("--operator", type=int, action="append", default=[])
    r = sub.add_parser("run")
    r.add_argument("--dir", required=True)
    e = sub.add_parser("export")
    e.add_argument("--dir", required=True)
    e.add_argument("--out")
    a = ap.parse_args()
    {"init": cmd_init, "run": cmd_run, "export": cmd_export}[a.cmd](a)


if __name__ == "__main__":
    main()
