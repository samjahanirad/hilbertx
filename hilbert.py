"""Hilbertx command line.

  python hilbert.py init       --network Hilbertx --channel @HilbertxArchive
  python hilbert.py new-node   --id alpha --bot @HilbertArchiveBot --rank 0
  python hilbert.py run        --node alpha
  python hilbert.py verify     <ledger.xlsx|ledger.jsonl> [--genesis HASH]
  python hilbert.py check-proof --ledger FILE --node alpha --nonce WORD --sig SIG
  python hilbert.py revoke     --id alpha          (writes a revoke cert for /addnode)
  python hilbert.py export     --node alpha        (Database/Hilbertx_Ledger.xlsx)
  python hilbert.py chat-ids   --node alpha        (find archive/scratch channel ids)
  python hilbert.py channel-post                   (pinned verification post, filled in)
"""
import argparse
import json
import os
import secrets
import shutil
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ROOT)

from hilbert.crypto import Key, canon, fingerprint, verify_obj  # noqa: E402
from hilbert.ledger import Ledger, LedgerError, export_xlsx, load_entries, verify_chain  # noqa: E402

NET = os.path.join(ROOT, "network")
KEYS = os.path.join(ROOT, "keys")
NODES = os.path.join(ROOT, "nodes")


def net_info():
    with open(os.path.join(NET, "network.json"), encoding="utf-8") as f:
        return json.load(f)


def cmd_init(a):
    lp = os.path.join(NET, "ledger.jsonl")
    if os.path.exists(lp):
        sys.exit("network already initialised (network/ledger.jsonl exists)")
    gk_path = a.genesis_key or os.path.join(KEYS, "genesis.key")
    gk = Key.generate()
    gk.save(gk_path)
    led = Ledger(lp)
    e = led.make("genesis", {"network": a.network, "channel": a.channel, "genesis_pub": gk.pub,
                             "first_video_id": a.first_id, "rules": "sequential video ids; "
                             "lowest-rank live node writes; media entries signed by certified nodes"},
                 "genesis", gk)
    led.append(e)
    info = {"network": a.network, "channel": a.channel, "genesis_hash": e["hash"],
            "genesis_fingerprint": fingerprint(gk.pub), "genesis_pub": gk.pub,
            "submitter_salt": secrets.token_hex(16)}
    with open(os.path.join(NET, "network.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2)
    print(f"Network '{a.network}' created.")
    print(f"  genesis hash        {e['hash']}")
    print(f"  genesis fingerprint {info['genesis_fingerprint']}")
    print(f"  genesis key         {gk_path}   <-- the master key. Back it up OFFLINE.")


def cmd_new_node(a):
    info = net_info()
    d = os.path.join(NODES, a.id)
    if os.path.exists(os.path.join(d, "node.key")):
        sys.exit(f"node {a.id} already exists")
    os.makedirs(d, exist_ok=True)
    nk = Key.generate()
    nk.save(os.path.join(d, "node.key"))
    gk = Key.load(a.genesis_key or os.path.join(KEYS, "genesis.key"))
    cert = {"node_id": a.id, "bot": a.bot if a.bot.startswith("@") else "@" + a.bot,
            "pub": nk.pub, "rank": a.rank}
    signed = {"cert": cert, "cert_sig": gk.sign_obj(cert)}
    with open(os.path.join(d, "cert.json"), "w", encoding="utf-8") as f:
        json.dump(signed, f, indent=2)
    net = Ledger(os.path.join(NET, "ledger.jsonl"), info["genesis_hash"])
    if a.later:
        # network already running: copy only genesis; the node imports the rest on start
        with open(os.path.join(d, "ledger.jsonl"), "w", encoding="utf-8") as f:
            f.write(canon(net.entries[0]) + "\n")
        print(f"Send {d}\\cert.json to the current writer bot with caption /addnode")
    else:
        e = net.make("node", signed, "genesis", gk)
        net.append(e)
        for other in os.listdir(NODES):           # keep every bootstrap node's copy equal
            if os.path.isdir(os.path.join(NODES, other)):
                shutil.copyfile(net.path, os.path.join(NODES, other, "ledger.jsonl"))
    cfg = {"node_id": a.id, "data_dir": d, "genesis_hash": info["genesis_hash"],
           "excel_dir": os.path.join(ROOT, "Database") if a.rank == 0 else os.path.join(ROOT, "Database", a.id),
           "handle": info["channel"], "archive_chat_id": 0, "scratch_chat_id": 0,
           "mirror_chat_id": None, "operators": [], "submitter_salt": info["submitter_salt"],
           "max_mb": 20, "api_base": "https://api.telegram.org", "encoder": "auto",
           "alive_secs": 180, "heartbeat_secs": 60, "sync_secs": 20, "snapshot_every": 10}
    with open(os.path.join(d, "config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    print(f"Node {a.id} ({cert['bot']}, rank {a.rank}) ready in {d}")
    print(f"  node key fingerprint {fingerprint(nk.pub)}")
    print(f"  next: put the BotFather token in {d}\\token.txt and fill archive/scratch chat ids in config.json")


def cmd_run(a):
    from hilbert.node import Node
    from hilbert.tg import BotAPI
    d = os.path.join(NODES, a.node)
    with open(os.path.join(d, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    token = os.environ.get(f"HILBERT_TOKEN_{a.node.upper()}")
    if not token:
        if not os.path.exists(os.path.join(d, "token.txt")):
            sys.exit(f"no token: put the BotFather token in {d}\\token.txt")
        with open(os.path.join(d, "token.txt"), encoding="utf-8") as f:
            token = f.read().strip()
    if not cfg["archive_chat_id"]:
        sys.exit("fill archive_chat_id in config.json first (see README); scratch_chat_id is optional")
    Node(cfg, BotAPI(token, cfg.get("api_base", "https://api.telegram.org"))).run_forever()


def cmd_verify(a):
    entries = load_entries(a.file)
    try:
        st = verify_chain(entries, a.genesis)
    except LedgerError as e:
        print("❌ INVALID:", e)
        sys.exit(1)
    if a.file.lower().endswith(".xlsx"):
        _check_visible_columns(a.file)
    print(f"✅ valid ledger: {st.length} entries, {len(st.vids)} videos "
          f"(#{st.first_video_id}..#{st.next_video_id - 1}), no gaps, all signatures OK")
    print(f"   network {st.network}  channel {st.channel}")
    print(f"   genesis hash {st.genesis_hash}")
    print(f"   genesis fingerprint {fingerprint(st.genesis_pub)}")
    print(f"   head hash {st.head_hash}")
    for k, v in st.nodes.items():
        print(f"   node {k:10s} {v['bot']:28s} rank {v['rank']}  {fingerprint(v['pub'])}"
              + ("  REVOKED" if v["revoked"] else ""))
    if not a.genesis:
        print("   (compare the genesis hash with the pinned post in the official channel, or pass --genesis)")


def _check_visible_columns(path):
    """The 'data' column is what is signed; make sure nobody edited the readable columns."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True)
    rows = list(wb.active.iter_rows(values_only=True))
    wb.close()
    rows = iter(rows)
    h = list(next(rows))
    for r in rows:
        e = json.loads(r[h.index("data")])
        for col in ("index", "kind", "video_id", "code", "sha256", "sha256_wm", "hash", "sig"):
            if (r[h.index(col)] or None) != (e.get(col) or None):
                print(f"❌ row {e['index']}: column '{col}' was edited by hand (does not match the signed data)")
                sys.exit(1)


def cmd_check_proof(a):
    st = verify_chain(load_entries(a.ledger))
    n = st.nodes.get(a.node)
    if not n or n["revoked"]:
        sys.exit(f"❌ '{a.node}' is not a certified node of {st.network}")
    ok = verify_obj(n["pub"], {"proof": "hilbert", "node": a.node, "nonce": a.nonce}, a.sig)
    print(f"✅ genuine: {n['bot']} holds the key of node '{a.node}'" if ok else "❌ FAKE: signature does not match")
    sys.exit(0 if ok else 1)


def cmd_revoke(a):
    gk = Key.load(a.genesis_key or os.path.join(KEYS, "genesis.key"))
    cert = {"revoke": a.id}
    out = os.path.join(NODES, f"revoke-{a.id}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"cert": cert, "cert_sig": gk.sign_obj(cert)}, f, indent=2)
    print(f"Send {out} to the writer bot with caption /addnode")


def cmd_export(a):
    d = os.path.join(NODES, a.node)
    led = Ledger(os.path.join(d, "ledger.jsonl"))
    with open(os.path.join(d, "config.json"), encoding="utf-8") as f:
        xd = json.load(f).get("excel_dir") or d
    os.makedirs(xd, exist_ok=True)
    print(led.export_xlsx(os.path.join(xd, "Hilbertx_Ledger.xlsx")))


def cmd_channel_post(a):
    """The pinned verification post for the official channel, filled from the real ledger."""
    led = Ledger(os.path.join(NET, "ledger.jsonl") if not a.node else os.path.join(NODES, a.node, "ledger.jsonl"))
    s = led.summary()
    bots = "\n".join(f"  {i + 1}. {v['bot']}  (rank {v['rank']}, key {v['fingerprint']})"
                     for i, (k, v) in enumerate(sorted(s["nodes"].items(), key=lambda kv: kv[1]["rank"]))
                     if not v["revoked"])
    with open(os.path.join(ROOT, "channel", "03-verify.template.md"), encoding="utf-8") as f:
        t = f.read()
    t = (t.replace("{CHANNEL}", s["channel"]).replace("{BOTS}", bots)
          .replace("{GENESIS_HASH}", s["genesis_hash"]).replace("{GENESIS_FP}", s["genesis_fingerprint"]))
    out = os.path.join(ROOT, "channel", "03-verify.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write(t)
    print(t)
    print("\n-> saved", out)


def cmd_chat_ids(a):
    """Add the bot to your channels, post any message there, then run this to see their ids."""
    from hilbert.tg import BotAPI
    d = os.path.join(NODES, a.node)
    with open(os.path.join(d, "token.txt"), encoding="utf-8") as f:
        api = BotAPI(f.read().strip())
    print("bot:", "@" + api.get_me()["username"])
    seen = {}
    for u in api.get_updates(timeout=5):
        m = u.get("channel_post") or u.get("message") or u.get("my_chat_member") or {}
        c = m.get("chat") or {}
        if c:
            seen[c["id"]] = (c.get("type"), c.get("title") or c.get("username") or c.get("first_name"))
    for cid, (t, name) in seen.items():
        print(f"  {cid:>16}  {t:8s} {name}")
    if not seen:
        print("  nothing yet: post a message in each channel (bot must be admin), then run again")


def main():
    p = argparse.ArgumentParser(description="Hilbertx decentralised Telegram video archive")
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("init"); s.add_argument("--network", default="Hilbertx")
    s.add_argument("--channel", required=True); s.add_argument("--first-id", type=int, default=1)
    s.add_argument("--genesis-key"); s.set_defaults(f=cmd_init)
    s = sp.add_parser("new-node"); s.add_argument("--id", required=True); s.add_argument("--bot", required=True)
    s.add_argument("--rank", type=int, required=True); s.add_argument("--genesis-key")
    s.add_argument("--later", action="store_true", help="network already running"); s.set_defaults(f=cmd_new_node)
    s = sp.add_parser("run"); s.add_argument("--node", required=True); s.set_defaults(f=cmd_run)
    s = sp.add_parser("verify"); s.add_argument("file"); s.add_argument("--genesis"); s.set_defaults(f=cmd_verify)
    s = sp.add_parser("check-proof"); s.add_argument("--ledger", required=True); s.add_argument("--node", required=True)
    s.add_argument("--nonce", required=True); s.add_argument("--sig", required=True); s.set_defaults(f=cmd_check_proof)
    s = sp.add_parser("revoke"); s.add_argument("--id", required=True); s.add_argument("--genesis-key"); s.set_defaults(f=cmd_revoke)
    s = sp.add_parser("export"); s.add_argument("--node", required=True); s.set_defaults(f=cmd_export)
    s = sp.add_parser("channel-post"); s.add_argument("--node"); s.set_defaults(f=cmd_channel_post)
    s = sp.add_parser("chat-ids"); s.add_argument("--node", required=True); s.set_defaults(f=cmd_chat_ids)
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
