"""hilbertx — seed the hotel with a Telegram bot and a private channel.

    pip install git+https://github.com/samjahanirad/hilbertx
    hilbertx seed --join https://<a public hotel hub>
    hilbertx status

First run asks for a bot token (Telegram: @BotFather -> /newbot) and waits until you add that
bot as an admin of a private channel. That channel is your shelf: Telegram holds the videos,
this computer keeps only a key, a small index and the chain. Your bot copies rooms that have
fewer than 3 copies, and every epoch it proves it still has them. That earns keys (credits).

Nothing needs to be opened on your router: the seeder only makes outgoing connections.
"""
import argparse
import getpass
import json
import os
import secrets
import sys
import time

import requests

from . import agents
from .agents import Housekeeper, TelegramShelf
from .crypto import Key
from .hub import Hub, RealLoop
from .node import Node

STATUS_EVERY = 60.0


def default_dir():
    return os.environ.get("HILBERTX_HOME") or os.path.join(os.path.expanduser("~"), ".hilbertx")


def _load(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def wait_for_shelf(api, log=print, seconds=900):
    """Wait until the bot is made admin of a channel; returns (chat_id, title) or None."""
    offset, end = None, time.time() + seconds
    while time.time() < end:
        for u in api.get_updates(offset, timeout=20, allowed=("my_chat_member",)):
            offset = u["update_id"] + 1
            m = u.get("my_chat_member") or {}
            chat, new = m.get("chat", {}), m.get("new_chat_member", {})
            if chat.get("type") != "channel" or new.get("status") != "administrator":
                continue
            if new.get("can_post_messages") is False:
                log(f"I am admin of '{chat.get('title')}' but may not post. Turn on 'Post messages' for me.")
                continue
            api.get_updates(offset, timeout=0, allowed=("my_chat_member",))   # mark as read
            return chat["id"], chat.get("title", "")
    return None


def prepare(d, join=None, token=None, api_factory=None, log=print, ask=getpass.getpass):
    """First-run setup (token, shelf channel, key, genesis). Returns the config dict."""
    os.makedirs(d, exist_ok=True)
    cfg_path = os.path.join(d, "config.json")
    cfg = _load(cfg_path, {})
    if join:
        cfg["join"] = join.rstrip("/")
    if not cfg.get("join"):
        sys.exit("First run needs --join <URL of a public hotel hub>.")
    if api_factory is None:
        from hilbert.tg import BotAPI as api_factory
    token_path = os.path.join(d, "token.txt")
    if token:
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(token.strip())
    if not os.path.exists(token_path):
        log("Step 1/2: make a bot. In Telegram open @BotFather, send /newbot, then paste its token here.")
        t = ask("Bot token: ").strip()
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(t)
    with open(token_path, encoding="utf-8") as f:
        api = api_factory(f.read().strip())
    me = api.get_me()
    log(f"Bot: @{me.get('username')}")
    if not cfg.get("shelf_chat"):
        log(f"Step 2/2: make a PRIVATE channel (any name, e.g. 'My Hilbertx Shelf') and add "
            f"@{me.get('username')} to it as an admin. Waiting…")
        got = wait_for_shelf(api, log)
        if not got:
            sys.exit("No channel yet. Run the same command again when you have added the bot.")
        cfg["shelf_chat"], cfg["shelf_title"] = got
        log(f"Shelf channel: '{got[1]}'")
    if not os.path.exists(os.path.join(d, "seeder.key")):
        Key.generate().save(os.path.join(d, "seeder.key"))
    key = Key.load(os.path.join(d, "seeder.key"))
    cfg.setdefault("client", "S-" + key.address[2:14])
    cfg.setdefault("secret", secrets.token_hex(24))
    gpath = os.path.join(d, "genesis.json")
    try:
        g = requests.get(cfg["join"] + "/genesis", timeout=20).json()
    except Exception:
        g = None
    old = _load(gpath)
    if old and g and old.get("chain_id") != g.get("chain_id"):
        sys.exit(f"{cfg['join']} runs hotel '{g.get('chain_id')}', but this folder belongs to "
                 f"'{old.get('chain_id')}'. Use another --dir for another hotel.")
    if not old:
        if not g:
            sys.exit(f"Cannot reach {cfg['join']}/genesis. Is the hub address right?")
        _save(gpath, g)
    _save(cfg_path, cfg)
    return cfg


def start(d, cfg, api, loop, log=print):
    """Wire up hub + node + housekeeper. Returns (hub, node, housekeeper, shelf)."""
    genesis = _load(os.path.join(d, "genesis.json"))
    key = Key.load(os.path.join(d, "seeder.key"))
    hub = Hub(loop, join=cfg["join"], client=cfg["client"], secret=cfg["secret"], log=log)
    node = Node(cfg["client"], genesis, hub, loop, key=key, data_dir=os.path.join(d, "data"),
                log=lambda *x: log(*x) if "committed" not in str(x[1:2]) else None)
    hub.add(node)
    # our copies are "tg://<us>/<sha>": any hub we are connected to can relay them, so the chain
    # does not depend on the hub's address (a free tunnel gets a new one at every restart)
    shelf = TelegramShelf(api, cfg["shelf_chat"], os.path.join(d, "shelf.json"), os.path.join(d, "tmp", "shelf"),
                          location_base=f"tg://{cfg['client']}/")
    hub.shelves.append(shelf)
    agents.RELAY_BASES[:] = [cfg["join"]]
    keeper = Housekeeper(node, shelf, os.path.join(d, "tmp", "copy"),
                         extra_sources=lambda room: [f"{cfg['join']}/file/{room['sha256']}"])
    node.start()
    return hub, node, keeper, shelf


def summary(node, shelf):
    st = node.state
    mine = [c for c in st.d["claims"].values() if c["housekeeper"] == node.key.address]
    ok = sum(c["status"] == "accepted" for c in mine)
    return (f"block {st.height} · {len(shelf.shas())} videos on your shelf · {ok} rooms you keep · "
            f"keys {st.account(node.key.address)['balance']}")


def cmd_seed(a):
    from hilbert.tg import BotAPI
    d = os.path.abspath(a.dir)
    cfg = prepare(d, a.join, None)
    with open(os.path.join(d, "token.txt"), encoding="utf-8") as f:
        api = BotAPI(f.read().strip())

    def log(*parts):
        print(time.strftime("%H:%M:%S ") + " ".join(map(str, parts)), flush=True)

    loop = RealLoop()
    hub, node, keeper, shelf = start(d, cfg, api, loop, log)
    log(f"Seeding hotel '{node.chain}' via {cfg['join']} as {cfg['client']} (Ctrl-C to stop)")
    last, warned = 0.0, False
    try:
        while True:
            loop.run_for(1.0, log)
            if time.time() - last > STATUS_EVERY:
                log(summary(node, shelf))
                last = time.time()
                quiet = hub.stats["recv"] == getattr(hub, "_last_recv", -1)
                hub._last_recv = hub.stats["recv"]
                if quiet and not warned:
                    log("No news from the hotel for a minute. If its address changed, send /seed to the "
                        "Hilbertx bot and run: hilbertx seed --join <new address>")
                warned = quiet
    except KeyboardInterrupt:
        log("stopped")


def cmd_status(a):
    d = os.path.abspath(a.dir)
    cfg = _load(os.path.join(d, "config.json"))
    if not cfg:
        sys.exit(f"No seeder in {d}. Start one with: hilbertx seed --join <hub URL>")
    loop = RealLoop()
    node = Node(cfg["client"], _load(os.path.join(d, "genesis.json")), Hub(loop), loop,
                key=Key.load(os.path.join(d, "seeder.key")), data_dir=os.path.join(d, "data"))

    class _Index:
        def __init__(self):
            self.index = _load(os.path.join(d, "shelf.json"), {})

        def shas(self):
            return list(self.index)
    print(summary(node, _Index()))
    print(f"address {node.key.address} · shelf '{cfg.get('shelf_title', '')}' · hub {cfg['join']}")


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="hilbertx", description="Seed Hilbertx with your Telegram bot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed", help="hold the network: keep videos in your channel, earn keys")
    s.add_argument("--join", help="URL of a public hotel hub (needed the first time)")
    s.add_argument("--dir", default=default_dir())
    t = sub.add_parser("status", help="your keys and shelf")
    t.add_argument("--dir", default=default_dir())
    a = ap.parse_args(argv)
    {"seed": cmd_seed, "status": cmd_status}[a.cmd](a)


if __name__ == "__main__":
    main()
