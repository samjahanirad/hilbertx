"""Live test on real Telegram with a THROWAWAY network (the real ledger stays untouched).

python tests/live_test.py --node alpha --channel -100123 --minutes 10 [--keep]

Uses the bot token of nodes/<node>. Runs until one video has been archived and delivered
(or the time is up), then deletes every message the test posted in the channel.
"""
import argparse
import json
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")

from hilbert.crypto import Key  # noqa: E402
from hilbert.ledger import Ledger  # noqa: E402
from hilbert.node import Node  # noqa: E402
from hilbert.tg import BotAPI  # noqa: E402


class RecordingAPI(BotAPI):
    """Remembers every message the bot posts in the test channel, for clean-up."""

    def __init__(self, token, channel):
        super().__init__(token)
        self.channel, self.posted = channel, []

    def call(self, method, files=None, **params):
        r = super().call(method, files=files, **params)
        if str(params.get("chat_id")) == str(self.channel) and isinstance(r, dict) and "message_id" in r:
            self.posted.append(r["message_id"])
        return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--node", default="alpha")
    ap.add_argument("--channel", type=int, required=True)
    ap.add_argument("--operator", type=int, default=0)
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--keep", action="store_true", help="do not delete the test messages")
    a = ap.parse_args()

    real = os.path.join(ROOT, "nodes", a.node)
    with open(os.path.join(real, "token.txt"), encoding="utf-8") as f:
        token = f.read().strip()
    with open(os.path.join(real, "config.json"), encoding="utf-8") as f:
        real_cfg = json.load(f)
    bot = Ledger(os.path.join(real, "ledger.jsonl")).state.nodes[a.node]["bot"]

    d = os.path.join(ROOT, "nodes", "_livetest")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    gk, nk = Key.generate(), Key.generate()
    nk.save(os.path.join(d, "node.key"))
    led = Ledger(os.path.join(d, "ledger.jsonl"))
    led.append(led.make("genesis", {"network": "Hilbertx-TEST", "channel": real_cfg["handle"],
                                    "genesis_pub": gk.pub, "first_video_id": 1}, "genesis", gk))
    cert = {"node_id": a.node, "bot": bot, "pub": nk.pub, "rank": 0}
    led.append(led.make("node", {"cert": cert, "cert_sig": gk.sign_obj(cert)}, "genesis", gk))

    cfg = dict(real_cfg, data_dir=d, excel_dir=os.path.join(ROOT, "Database", "Test"), genesis_hash=led.entries[0]["hash"], archive_chat_id=a.channel,
               scratch_chat_id=None, mirror_chat_id=None, sync_secs=10,
               operators=[a.operator] if a.operator else [])
    api = RecordingAPI(token, a.channel)
    node = Node(cfg, api)
    node.start()
    if a.operator:
        node.cmd_help(a.operator)          # puts the 📤 Upload button in the tester's chat
    print(f"\n>>> LIVE TEST RUNNING: send a short video (< 20 MB) to {bot} now. "
          f"Waiting up to {a.minutes:g} min.\n", flush=True)
    end = time.time() + a.minutes * 60
    done_at = None
    while time.time() < end:
        node.tick(poll=10)
        if node.ledger.media_count() and not node.st["pending"] and done_at is None:
            e = node.ledger.by_video(1)
            print(f">>> ARCHIVED #{e['video_id']} code {e['code']}  sha256 {e['sha256'][:16]}…  "
                  f"(delivered to the user)", flush=True)
            done_at = time.time()
        if done_at and time.time() - done_at > 60:      # leave a minute to try /feed, /check, /verify
            break
    print(f">>> test finished: {node.ledger.media_count()} video(s) archived", flush=True)
    if not a.keep:
        n = sum(1 for m in set(api.posted) if api.delete_message(a.channel, m))
        print(f">>> cleaned up {n} test message(s) from the channel", flush=True)


if __name__ == "__main__":
    main()
