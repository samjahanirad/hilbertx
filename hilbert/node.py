"""A Hilbertx node = one Telegram bot that is a member of the network.

All nodes are admins of one private ARCHIVE channel. That channel is the shared bus:
  <video>                         the watermarked video (caption "@handle #12 · CODE")
  HLB1 {entry}                    every signed ledger entry, in order
  HLB-INBOX {..} + video          a submission a non-writer node passes to the writer
  HLB-HELLO {node, status_msg}    a node announcing where its heartbeat lives
  HLB-STATUS {node, ts, head}     each node's heartbeat (one message, edited every minute)
  HLB-SNAPSHOT {..} + .xlsx       full ledger every N videos, pinned (fast start for new nodes)

Bots cannot read channel history directly, and do not see other bots' posts, so a node
"reads" message N by forwarding it into its private scratch chat (the API returns the
full message, with a file_id valid for this bot) and deleting the copy. This works
for any node, so the network keeps running when any single bot is gone.

Exactly one node writes at a time: the lowest-rank node whose heartbeat is fresh.
If it goes quiet, the next rank takes over and continues the same numbering.
"""
import json
import os
import random
import tempfile
import time
import uuid

from .crypto import Key, canon, fingerprint, hmac_id, sha256_file, verify_obj
from .ledger import Ledger, LedgerError, derive_code, load_entries, verify_chain
from .media import watermark
from .tg import TGError

MAX_MISS = 3                      # empty message ids in a row = end of the channel
UPLOAD_BTN = {"text": "📤 Upload", "callback_data": "up"}
CANCEL_BTN = {"text": "✖ Cancel", "callback_data": "cancel"}
UPLOAD_MENU = {"inline_keyboard": [[UPLOAD_BTN]]}
CANCEL_MENU = {"inline_keyboard": [[CANCEL_BTN]]}
CONFIRM_MENU = {"inline_keyboard": [[UPLOAD_BTN, CANCEL_BTN]]}
MB = 1024 * 1024


class Node:
    def __init__(self, cfg, api, clock=time.time, log=None):
        self.cfg = cfg
        self.api = api
        self.clock = clock
        self.dir = cfg["data_dir"]
        os.makedirs(self.dir, exist_ok=True)
        # the two Excel files the operator opens live in one fixed folder (default: next to the data)
        self.excel_dir = cfg.get("excel_dir") or self.dir
        os.makedirs(self.excel_dir, exist_ok=True)
        self.ledger_xlsx = os.path.join(self.excel_dir, "Hilbertx_Ledger.xlsx")
        self.subs_xlsx = os.path.join(self.excel_dir, "Hilbertx_Submissions.xlsx")
        self.tmp = os.path.join(self.dir, "tmp")
        os.makedirs(self.tmp, exist_ok=True)
        self._logf = os.path.join(self.dir, "node.log")
        self._log = log
        self.id = cfg["node_id"]
        self.ledger = Ledger(os.path.join(self.dir, "ledger.jsonl"), cfg.get("genesis_hash"))
        if not len(self.ledger):
            raise RuntimeError("empty ledger: copy the network's ledger.jsonl into " + self.dir)
        self.key = Key.load(os.path.join(self.dir, "node.key"))
        self.archive = cfg["archive_chat_id"]
        self.scratch = cfg.get("scratch_chat_id") or cfg["archive_chat_id"]
        self.handle = cfg["handle"]
        self.salt = cfg.get("submitter_salt", "hilbert")
        self.max_bytes = int(cfg.get("max_mb", 20)) * MB
        self.alive_secs = cfg.get("alive_secs", 180)
        self.sync_secs = cfg.get("sync_secs", 20)
        self.hb_secs = cfg.get("heartbeat_secs", 60)
        self.snapshot_every = cfg.get("snapshot_every", 10)
        self.operators = set(cfg.get("operators", []))
        self.state_path = os.path.join(self.dir, "state.json")
        self.st = {"offset": None, "cursor": 0, "status_msg": None, "peers": {},
                   "pending": {}, "own": [], "work": [], "check": [], "snap_at": 0,
                   "upload": [], "confirm": {}}
        if os.path.exists(self.state_path):
            with open(self.state_path, encoding="utf-8") as f:
                self.st.update(json.load(f))
        self.peer_cache = {}
        self.future = {}
        self.dirty = True                 # write the Excel files once at start
        self.subs_dirty = True
        self.subs_path = os.path.join(self.dir, "submissions.jsonl")
        self.last_sync = self.last_hb = 0
        self._fuid = {}
        for e in self.ledger.entries:
            if e.get("file_unique_id"):
                self._fuid[e["file_unique_id"]] = e
        self.bot_username = None

    # ------------------------------------------------------------------ util
    def log(self, *a):
        line = time.strftime("%Y-%m-%d %H:%M:%S") + f" [{self.id}] " + " ".join(str(x) for x in a)
        with open(self._logf, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        (self._log or print)(line)

    def save(self):
        self.st["own"] = [m for m in self.st["own"] if m > self.st["cursor"]]
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.st, f, indent=1)
        os.replace(tmp, self.state_path)
        if self.dirty:
            try:
                self.ledger.export_xlsx(self.ledger_xlsx)
                self.dirty = False
            except PermissionError:
                self.log("Hilbertx_Ledger.xlsx is open elsewhere; will export later")
        if self.subs_dirty:
            try:
                self.export_submissions()
                self.subs_dirty = False
            except PermissionError:
                self.log("Hilbertx_Submissions.xlsx is open elsewhere; will export later")

    SUB_COLUMNS = ["time_utc", "result", "added", "video_id", "code", "size_mb", "submitter",
                   "caption", "received_by", "written_by", "sha256", "detail"]

    def record(self, result, added, submitter=None, e=None, sha=None, size=None, caption=None,
               received_by=None, detail=""):
        """One row per video sent to the network: added to the database or not, and why."""
        row = {"time_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(self.clock())),
               "result": result, "added": "YES" if added else "NO",
               "video_id": e["video_id"] if e else None, "code": e["code"] if e else None,
               "size_mb": round(size / MB, 2) if size else None, "submitter": submitter,
               "caption": caption or (e or {}).get("caption"), "received_by": received_by or self.id,
               "written_by": e["signer"] if e and added else None,
               "sha256": sha or (e or {}).get("sha256"), "detail": detail}
        with open(self.subs_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.subs_dirty = True

    def export_submissions(self):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Submissions"
        ws.append(self.SUB_COLUMNS)
        if os.path.exists(self.subs_path):
            with open(self.subs_path, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        r = json.loads(line)
                        ws.append([r.get(c) for c in self.SUB_COLUMNS])
        path = self.subs_xlsx
        tmp = path + ".tmp.xlsx"
        wb.save(tmp)
        os.replace(tmp, path)

    def _own(self, msg):
        self.st["own"].append(msg["message_id"])
        return msg

    @property
    def rank(self):
        return self.ledger.state.nodes[self.id]["rank"]

    def node_bot(self, node_id):
        n = self.ledger.state.nodes.get(node_id)
        return n["bot"] if n else node_id

    # ------------------------------------------------------------ heartbeat
    def status_text(self):
        body = {"node": self.id, "ts": int(self.clock()), "head": len(self.ledger),
                "head_hash": self.ledger.state.head_hash}
        return "HLB-STATUS " + canon(dict(body, sig=self.key.sign_obj(body)))

    def announce(self):
        m = self._own(self.api.send_message(self.archive, self.status_text()))
        self.st["status_msg"] = m["message_id"]
        body = {"node": self.id, "status_msg": m["message_id"], "ts": int(self.clock())}
        self._own(self.api.send_message(self.archive, "HLB-HELLO " + canon(dict(body, sig=self.key.sign_obj(body)))))
        self.st["peers"][self.id] = m["message_id"]
        self.save()

    def heartbeat(self):
        self.last_hb = self.clock()
        if not self.st["status_msg"]:
            return self.announce()
        try:
            self.api.edit_message_text(self.archive, self.st["status_msg"], self.status_text())
        except TGError as e:
            if "not modified" not in e.description:
                self.log("heartbeat failed, re-announcing:", e)
                self.announce()

    def read(self, chat, mid):
        """Read message `mid` of a channel by forwarding it into the scratch chat."""
        try:
            fm = self.api.forward_message(self.scratch, chat, mid)
        except TGError as e:
            if e.not_found:
                return None
            raise
        if self.scratch == self.archive:          # no separate scratch: never re-read our own copy
            self.st["own"].append(fm["message_id"])
        self.api.delete_message(self.scratch, fm["message_id"])
        return fm

    def peer_status(self, node_id):
        now = self.clock()
        c = self.peer_cache.get(node_id)
        if c and now - c[0] < 30:
            return c[1]
        st = None
        mid = self.st["peers"].get(node_id)
        node = self.ledger.state.nodes.get(node_id)
        if mid and node:
            m = self.read(self.archive, mid)
            txt = (m or {}).get("text", "")
            if txt.startswith("HLB-STATUS "):
                d = json.loads(txt[11:])
                sig = d.pop("sig", "")
                if d.get("node") == node_id and verify_obj(node["pub"], d, sig):
                    st = d
        self.peer_cache[node_id] = (now, st)
        return st

    def writer(self):
        """Current writer: the lowest-rank certified node that is alive."""
        nodes = sorted(((v["rank"], k) for k, v in self.ledger.state.nodes.items() if not v["revoked"]))
        for rank, nid in nodes:
            if nid == self.id:
                return self.id
            s = self.peer_status(nid)
            if s and self.clock() - s["ts"] <= self.alive_secs:
                return nid
        return self.id

    def is_writer(self):
        return self.writer() == self.id

    # ----------------------------------------------------------------- sync
    def bootstrap(self):
        """Fast start: import the pinned ledger snapshot if it is ahead of us."""
        try:
            pin = self.api.get_chat(self.archive).get("pinned_message")
        except TGError:
            return
        cap = (pin or {}).get("caption", "")
        if cap.startswith("HLB-SNAPSHOT "):
            self.import_snapshot(json.loads(cap[13:]), pin["document"]["file_id"])

    def import_snapshot(self, info, file_id):
        if info.get("head", 0) <= len(self.ledger):
            return False
        path = os.path.join(self.tmp, "snapshot.xlsx")
        self.api.download(file_id, path)
        entries = load_entries(path)
        os.remove(path)
        try:
            verify_chain(entries, self.cfg.get("genesis_hash") or self.ledger.state.genesis_hash)
        except LedgerError as e:
            self.log("REJECTED snapshot:", e)
            return False
        mine = self.ledger.entries
        if [e["hash"] for e in entries[:len(mine)]] != [e["hash"] for e in mine]:
            self.log("snapshot disagrees with my ledger; ignored (fork rules apply per entry)")
            return False
        for e in entries[len(mine):]:
            self.ledger.append(e)
            self.after_append(e, quiet=True)
        self.st["cursor"] = max(self.st["cursor"], info.get("cursor", 0))
        for k, v in (info.get("peers") or {}).items():
            self.st["peers"].setdefault(k, v)
        self.dirty = True
        self.log(f"imported snapshot -> {len(self.ledger)} entries")
        return True

    def sync(self):
        self.last_sync = self.clock()
        mid, misses = self.st["cursor"] + 1, 0
        while misses < MAX_MISS:
            if mid in self.st["own"]:
                self.st["cursor"], mid, misses = mid, mid + 1, 0
                continue
            m = self.read(self.archive, mid)
            if m is None:
                misses, mid = misses + 1, mid + 1
                continue
            misses = 0
            self.ingest(m, mid)
            self.st["cursor"] = mid
            mid += 1
        self.save()

    def ingest(self, m, mid):
        text = m.get("text") or m.get("caption") or ""
        try:
            if text.startswith("HLB1 "):
                self.receive_entry(json.loads(text[5:]))
            elif text.startswith("HLB-INBOX "):
                item = json.loads(text[10:])
                f = m.get("video") or m.get("document") or m.get("animation")
                if f and not self.ledger.by_inbox(item["ref"]) and \
                        all(w["ref"] != item["ref"] for w in self.st["work"]):
                    item["file"] = f["file_id"]
                    self.st["work"].append(item)
            elif text.startswith("HLB-HELLO "):
                d = json.loads(text[10:])
                sig = d.pop("sig", "")
                node = self.ledger.state.nodes.get(d.get("node"))
                if node and verify_obj(node["pub"], d, sig):
                    self.st["peers"][d["node"]] = d["status_msg"]
                    self.peer_cache.pop(d["node"], None)
            elif text.startswith("HLB-SNAPSHOT ") and m.get("document"):
                self.import_snapshot(json.loads(text[13:]), m["document"]["file_id"])
        except (ValueError, KeyError) as e:
            self.log(f"ignored malformed message {mid}: {e}")

    def receive_entry(self, e):
        i, n = e.get("index", -1), len(self.ledger)
        if i < n:
            if self.ledger.entries[i]["hash"] != e.get("hash"):
                self.fork(e)
            return
        if i > n:
            self.future[i] = e
            return
        try:
            self.ledger.append(e)
        except LedgerError as x:
            self.log("REJECTED entry:", x)
            return
        self.after_append(e)
        while len(self.ledger) in self.future:
            nxt = self.future.pop(len(self.ledger))
            try:
                self.ledger.append(nxt)
                self.after_append(nxt)
            except LedgerError as x:
                self.log("REJECTED entry:", x)
                break

    def fork(self, theirs):
        """Two writers used the same index. Lower rank wins (then earlier time)."""
        i = theirs["index"]
        mine = self.ledger.entries[i]
        try:
            prefix = verify_chain(self.ledger.entries[:i])
            prefix.apply(theirs, check=True)
        except LedgerError as x:
            self.log("REJECTED fork entry:", x)
            return
        nodes = self.ledger.state.nodes
        r = lambda e: (nodes.get(e["signer"], {}).get("rank", 99), e["ts"], e["hash"])
        if r(theirs) < r(mine):
            dropped = self.ledger.truncate(i)
            with open(os.path.join(self.dir, "orphans.jsonl"), "a", encoding="utf-8") as f:
                for d in dropped:
                    f.write(canon(d) + "\n")
            self._fuid = {e["file_unique_id"]: e for e in self.ledger.entries if e.get("file_unique_id")}
            self.ledger.append(theirs)
            self.after_append(theirs)
            self.log(f"FORK at #{i}: adopted {theirs['signer']}, {len(dropped)} entries -> orphans.jsonl")
            for op in self.operators:
                self.api.send_message(op, f"Hilbertx fork at entry {i}; {len(dropped)} of my entries were orphaned. See orphans.jsonl")

    def after_append(self, e, quiet=False):
        self.dirty = True
        if e.get("kind") != "media":
            return
        if e.get("file_unique_id"):
            self._fuid[e["file_unique_id"]] = e
        mirror = self.cfg.get("mirror_chat_id")
        if mirror and not quiet:
            try:
                self.api.copy_message(mirror, self.archive, e["archive_msg"], caption=self.caption(e))
            except TGError as x:
                self.log("mirror copy failed:", x)
        ref = e.get("inbox")
        if ref and ref in self.st["pending"]:
            p = self.st["pending"].pop(ref)
            self.record(f"ADDED as #{e['video_id']} (written by {e['signer']})", True, e["submitter"], e,
                        received_by=self.id)
            self.deliver(e, p["chat"], intro="✅ Archived.")
        self.st["work"] = [w for w in self.st["work"] if w["ref"] != ref]

    # --------------------------------------------------------------- writing
    def process_work(self):
        if not self.st["work"] or not self.is_writer():
            return
        for item in list(self.st["work"]):
            if self.ledger.by_inbox(item["ref"]):
                self.st["work"].remove(item)
                continue
            src = os.path.join(self.tmp, f"in_{uuid.uuid4().hex[:8]}.mp4")
            try:
                self.api.download(item["file"], src)
                sha = sha256_file(src)
                dup = self.ledger.by_sha(sha)
                if dup:
                    self.log(f"inbox {item['ref']} is a duplicate; skipped")
                    self.record(f"DUPLICATE of #{dup['video_id']}", False, item.get("submitter"), dup, sha=sha,
                                received_by=item.get("node"), detail="relayed by another bot")
                else:
                    e = self.publish(src, sha, item.get("submitter"), item.get("caption"), inbox=item["ref"])
                    if item.get("node") != self.id:
                        self.record(f"ADDED as #{e['video_id']} (relayed)", True, e["submitter"], e,
                                    size=e.get("size"), received_by=item.get("node"))
            except Exception as x:
                self.log("inbox item failed:", item["ref"], x)
                self.record("FAILED (will retry)", False, item.get("submitter"), received_by=item.get("node"),
                            detail=str(x)[:200])
                continue
            finally:
                if os.path.exists(src):
                    os.remove(src)
            if item in self.st["work"]:
                self.st["work"].remove(item)
        self.maybe_snapshot()
        self.save()

    def publish(self, src, sha, submitter, caption, inbox=None, progress=None, timing=None):
        """Mark + archive + ledger entry. Slow work only; Excel/snapshot run later (after delivery)."""
        progress = progress or (lambda text: None)
        timing = timing if timing is not None else {}
        st = self.ledger.state
        vid, code = st.next_video_id, derive_code(sha, st.codes)
        wm = os.path.join(self.tmp, f"wm_{vid}.mp4")
        progress("⏳ 2/3 Adding the Hilbertx mark…")
        t = time.time()
        info = watermark(src, wm, vid, self.handle, self.cfg.get("logo"), self.cfg.get("font"),
                         self.cfg.get("encoder", "auto"))
        timing["mark"] = time.time() - t
        progress("⏳ 3/3 Saving to the archive…")
        t = time.time()
        try:
            sha_wm = sha256_file(wm)
            m = self._own(self.api.send_video(self.archive, wm, caption=f"{self.handle} #{vid} · {code}"))
        finally:
            os.remove(wm)
        timing["upload"] = time.time() - t
        e = self.ledger.make_media(
            sha, self.id, self.key, ts=self.clock(), sha256_wm=sha_wm, size=os.path.getsize(src),
            duration=info["duration"], archive_msg=m["message_id"],
            file_unique_id=m["video"]["file_unique_id"], submitter=submitter,
            caption=(caption or "")[:200], inbox=inbox)
        self.ledger.append(e)
        self._own(self.api.send_message(self.archive, "HLB1 " + canon(e)))
        self.after_append(e)
        self.log(f"published #{vid} {code}" + (f" (inbox {inbox})" if inbox else "") + " | "
                 + " ".join(f"{k} {v:.1f}s" for k, v in timing.items()) + f" | {info.get('mb')} MB")
        return e

    def maybe_snapshot(self):
        if self.ledger.media_count() - self.st["snap_at"] >= self.snapshot_every:
            self.snapshot()

    def snapshot(self):
        path = self.ledger_xlsx
        self.ledger.export_xlsx(path)
        self.dirty = False
        info = {"head": len(self.ledger), "hash": self.ledger.state.head_hash,
                "videos": self.ledger.media_count(), "cursor": max(self.st["own"] or [self.st["cursor"]]),
                "peers": self.st["peers"]}
        m = self._own(self.api.send_document(self.archive, path, caption="HLB-SNAPSHOT " + canon(info)))
        try:
            self.api.pin_message(self.archive, m["message_id"])
        except TGError as x:
            self.log("pin failed:", x)
        self.st["snap_at"] = self.ledger.media_count()

    # ------------------------------------------------------------ users
    def caption(self, e):
        return f"{self.handle} #{e['video_id']} · code {e['code']}"

    def buttons(self, vid):
        last = self.ledger.state.next_video_id - 1
        first = self.ledger.state.first_video_id
        row = []
        if vid > first:
            row.append({"text": f"◀ #{vid - 1}", "callback_data": f"v:{vid - 1}"})
        row.append({"text": "🎲", "callback_data": "r"})
        if vid < last:
            row.append({"text": f"#{vid + 1} ▶", "callback_data": f"v:{vid + 1}"})
        return {"inline_keyboard": [row, [UPLOAD_BTN]]}

    def deliver(self, e, chat, intro=None):
        cap = self.caption(e)
        if intro:
            cap = intro + "\n" + cap
        try:
            self.api.copy_message(chat, self.archive, e["archive_msg"], caption=cap,
                                  reply_markup=self.buttons(e["video_id"]))
        except TGError as x:
            self.log("deliver failed:", x)
            self.api.send_message(chat, f"#{e['video_id']} is in the ledger but this bot cannot reach the archive copy right now.")

    def reply(self, chat, text, markup=None):
        return self.api.send_message(chat, text, reply_markup=markup)

    def show(self, chat, mid, text, markup=None):
        """Turn the tapped button message into the next screen (or send a new one)."""
        if mid:
            try:
                return self.api.edit_message_text(chat, mid, text, reply_markup=markup)
            except TGError:
                pass
        return self.reply(chat, text, markup)

    # ----- glass buttons: 📤 Upload -> upload mode -> send video; ✖ Cancel -> back -----
    def on_upload(self, chat, mid):
        held = self.st["confirm"].pop(str(chat), None)
        if held:                                   # "Upload this video?" -> yes
            self.show(chat, mid, "⏳ Uploading your video…")
            return self.submit(held, held["_media"])
        if chat not in self.st["upload"]:
            self.st["upload"].append(chat)
        return self.show(chat, mid, "📤 Upload mode is on.\n\nSend your video now "
                                    f"(max {self.max_bytes // MB} MB).", CANCEL_MENU)

    def on_cancel(self, chat, mid):
        if chat in self.st["upload"]:
            self.st["upload"].remove(chat)
        self.st["confirm"].pop(str(chat), None)
        return self.show(chat, mid, "✖ Cancelled. Nothing was uploaded.", UPLOAD_MENU)

    def handle_update(self, u):
        self.st["offset"] = u["update_id"] + 1
        if "callback_query" in u:
            cb = u["callback_query"]
            chat = cb["message"]["chat"]["id"]
            self.api.answer_callback(cb["id"])
            data = cb.get("data", "")
            mid = cb["message"].get("message_id")
            if data == "up":
                return self.on_upload(chat, mid)
            if data == "cancel":
                return self.on_cancel(chat, mid)
            if data == "r":
                return self.cmd_random(chat)
            if data.startswith("v:"):
                e = self.ledger.by_video(int(data[2:]))
                return self.deliver(e, chat) if e else self.reply(chat, "Not found.")
            return
        if "channel_post" in u:
            p = u["channel_post"]
            if p["chat"]["id"] == self.archive and p["message_id"] == self.st["cursor"] + 1:
                self.ingest(p, p["message_id"])
                self.st["cursor"] = p["message_id"]
            return
        msg = u.get("message")
        if not msg or msg["chat"].get("type") != "private":
            return
        chat = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        media = msg.get("video") or msg.get("animation") or (
            msg["document"] if msg.get("document", {}).get("mime_type", "").startswith("video/") else None)
        cap = (msg.get("caption") or "").strip()
        if media:
            if chat in self.st["check"] or cap.lower().startswith("/check"):
                if chat in self.st["check"]:
                    self.st["check"].remove(chat)
                return self.cmd_check_media(chat, media)
            if chat in self.st["upload"]:
                self.st["upload"].remove(chat)
                return self.submit(msg, media)
            self.st["confirm"][str(chat)] = dict(msg, _media=media)   # sent without tapping Upload
            return self.reply(chat, "Upload this video to Hilbertx?", CONFIRM_MENU)
        if msg.get("document") and cap.startswith("/addnode") and msg["from"]["id"] in self.operators:
            return self.cmd_addnode(chat, msg["document"])
        if not text.startswith("/"):
            if chat in self.st["upload"]:
                return self.reply(chat, "Waiting for a video… send one, or tap Cancel.", CANCEL_MENU)
            return self.reply(chat, "Tap 📤 Upload to add a video.", UPLOAD_MENU)
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        fn = {"/start": self.cmd_help, "/help": self.cmd_help, "/get": self.cmd_get,
              "/feed": self.cmd_feed, "/latest": self.cmd_feed, "/random": self.cmd_random,
              "/verify": self.cmd_verify, "/prove": self.cmd_prove, "/check": self.cmd_check,
              "/join": self.cmd_join, "/ledger": self.cmd_ledger, "/stats": self.cmd_stats}.get(cmd)
        if not fn:
            return self.reply(chat, "Unknown command. /help")
        return fn(chat, arg, msg) if fn in (self.cmd_get, self.cmd_prove, self.cmd_ledger) else fn(chat)

    def submit(self, msg, media):
        chat = msg["chat"]["id"]
        submitter = hmac_id(self.salt, msg["from"]["id"])
        caption = (msg.get("caption") or "")[:200]
        size = media.get("file_size", 0)
        if size > self.max_bytes:
            self.record("TOO BIG", False, submitter, size=size, caption=caption,
                        detail=f"limit {self.max_bytes // MB} MB")
            return self.reply(chat, f"Too big. Max {self.max_bytes // MB} MB per video.")
        e = self._fuid.get(media.get("file_unique_id"))
        if e:
            self.record(f"DUPLICATE of #{e['video_id']}", False, submitter, e, size=size, caption=caption,
                        detail="same Telegram file (forward)")
            return self.deliver(e, chat, intro="Already archived.")
        src = os.path.join(self.tmp, f"up_{uuid.uuid4().hex[:8]}.mp4")
        status = self.reply(chat, "⏳ 1/3 Downloading your video…")
        sid = status.get("message_id")
        progress = lambda text: self.show(chat, sid, text)
        done = lambda: sid and self.api.delete_message(chat, sid)
        timing, t0 = {}, time.time()
        try:
            self.api.download(media["file_id"], src)
            timing["download"] = time.time() - t0
            sha = sha256_file(src)
            e = self.ledger.by_sha(sha)
            if e:
                self.record(f"DUPLICATE of #{e['video_id']}", False, submitter, e, sha=sha, size=size,
                            caption=caption, detail="same SHA-256")
                done()
                return self.deliver(e, chat, intro="Already archived.")
            t = time.time()
            self.sync()
            timing["sync"] = time.time() - t
            if self.is_writer():
                try:
                    e = self.publish(src, sha, submitter, caption, progress=progress, timing=timing)
                except Exception as x:
                    self.record("FAILED", False, submitter, sha=sha, size=size, caption=caption,
                                detail=str(x)[:200])
                    self.save()
                    return progress("❌ Something went wrong while archiving. Please try again later.")
                self.deliver(e, chat, intro="✅ Archived.")
                done()
                self.log(f"#{e['video_id']} delivered {time.time() - t0:.1f}s after download started")
                self.record(f"ADDED as #{e['video_id']}", True, submitter, e, size=size)
                self.maybe_snapshot()
                self.save()
                return
            ref = f"{self.id}:{uuid.uuid4().hex[:10]}"
            item = {"ref": ref, "node": self.id, "submitter": submitter, "caption": caption, "sha256": sha}
            self._own(self.api.copy_message(self.archive, chat, msg["message_id"],
                                            caption="HLB-INBOX " + canon(item)))
            self.st["pending"][ref] = {"chat": chat, "ts": int(self.clock())}
            self.record(f"SENT TO WRITER {self.node_bot(self.writer())}", False, submitter, sha=sha, size=size,
                        caption=caption, detail=f"waiting; ref {ref}")
            self.st["work"].append(dict(item, file=media["file_id"]))
            self.save()
            return progress(f"⏳ Sent to the network writer ({self.node_bot(self.writer())}). "
                            "Your video and its ID will arrive here.")
        finally:
            if os.path.exists(src):
                os.remove(src)

    def cmd_help(self, chat):
        s = self.ledger.state
        return self.reply(chat, (
            f"🎞 {s.network} — a video archive that lives on many bots.\n\n"
            "Tap 📤 Upload and send a video → it gets the Hilbertx mark + a public video ID.\n\n"
            f"IDs never skip: #102 and #104 means #103 exists.\nOfficial channel: {self.handle}"), UPLOAD_MENU)

    def cmd_get(self, chat, arg, msg=None):
        e = self.ledger.find(arg) if arg else None
        if not e:
            return self.reply(chat, "Usage: /get 12  or  /get CODE")
        return self.deliver(e, chat)

    def cmd_feed(self, chat):
        last = self.ledger.state.next_video_id - 1
        e = self.ledger.by_video(last) if last >= self.ledger.state.first_video_id else None
        return self.deliver(e, chat) if e else self.reply(chat, "The archive is empty. Send the first video!")

    def cmd_random(self, chat):
        vids = list(self.ledger.state.vids)
        return self.deliver(self.ledger.by_video(random.choice(vids)), chat) if vids else self.cmd_feed(chat)

    def cmd_stats(self, chat):
        s = self.ledger.summary()
        return self.reply(chat, f"Videos: {s['videos']}  (last #{s['last_video_id']})\nEntries: {s['entries']}\n"
                                f"Nodes: {len(s['nodes'])}  · writer now: {self.node_bot(self.writer())}")

    def cmd_verify(self, chat):
        s = self.ledger.summary()
        me = s["nodes"][self.id]
        return self.reply(chat, (
            f"🔐 {s['network']} node verification\n\n"
            f"This bot: {me['bot']} (node '{self.id}', rank {me['rank']})\n"
            f"Node key: {me['fingerprint']}\n"
            f"Genesis key: {s['genesis_fingerprint']}\n"
            f"Genesis hash: {s['genesis_hash'][:16]}…{s['genesis_hash'][-8:]}\n"
            f"Ledger: {s['entries']} entries, {s['videos']} videos, head {s['head_hash'][:12]}…\n"
            f"Writer now: {self.node_bot(self.writer())}\n\n"
            f"Check these against the pinned post in {self.handle}. A copy-cat bot can copy the name "
            "but not the keys. For a cryptographic test send /prove <any random word>."))

    def cmd_prove(self, chat, arg, msg=None):
        if not arg:
            return self.reply(chat, "Usage: /prove <random word>")
        body = {"proof": "hilbert", "node": self.id, "nonce": arg[:64]}
        return self.reply(chat, f"node={self.id}\nnonce={arg[:64]}\nsig={self.key.sign_obj(body)}\n\n"
                                "Verify: python hilbert.py check-proof --ledger <ledger.xlsx> "
                                f"--node {self.id} --nonce \"{arg[:64]}\" --sig <sig>")

    def cmd_check(self, chat):
        if chat not in self.st["check"]:
            self.st["check"].append(chat)
        return self.reply(chat, "Send (or forward) the video you want to check.")

    def cmd_check_media(self, chat, media):
        e = self._fuid.get(media.get("file_unique_id"))
        if not e:
            if media.get("file_size", 0) > self.max_bytes:
                return self.reply(chat, "Too big to check here.")
            src = os.path.join(self.tmp, f"chk_{uuid.uuid4().hex[:8]}.mp4")
            try:
                self.api.download(media["file_id"], src)
                e = self.ledger.by_sha(sha256_file(src))
            finally:
                if os.path.exists(src):
                    os.remove(src)
        if not e:
            return self.reply(chat, "❌ Not in the Hilbertx ledger (or it was re-encoded).")
        return self.reply(chat, f"✅ Genuine Hilbertx video #{e['video_id']} · code {e['code']}\n"
                                f"Archived {time.strftime('%Y-%m-%d', time.gmtime(e['ts']))} by node {e['signer']}, "
                                f"ledger entry {e['index']}.")

    def cmd_join(self, chat):
        return self.reply(chat, "Network membership (full archive + latest ledger, paid in TON) is coming soon. "
                                f"Follow {self.handle} for the launch.")

    def cmd_ledger(self, chat, arg, msg):
        if msg["from"]["id"] not in self.operators:
            return self.reply(chat, "The full ledger comes with membership (/join).")
        path = self.ledger_xlsx
        self.ledger.export_xlsx(path)
        return self.api.send_document(chat, path, caption=f"Ledger head {self.ledger.state.head_hash[:16]}")

    def cmd_addnode(self, chat, doc):
        path = os.path.join(self.tmp, "cert.json")
        self.api.download(doc["file_id"], path)
        with open(path, encoding="utf-8") as f:
            c = json.load(f)
        os.remove(path)
        self.sync()
        if not self.is_writer():
            return self.reply(chat, f"Send this to the writer: {self.node_bot(self.writer())}")
        kind = "revoke" if "revoke" in c["cert"] else "node"
        try:
            e = self.ledger.make(kind, {"cert": c["cert"], "cert_sig": c["cert_sig"]}, self.id, self.key, self.clock())
            self.ledger.append(e)
        except LedgerError as x:
            return self.reply(chat, f"Rejected: {x}")
        self._own(self.api.send_message(self.archive, "HLB1 " + canon(e)))
        self.after_append(e)
        self.save()
        return self.reply(chat, f"Added: {kind} {c['cert'].get('node_id') or c['cert'].get('revoke')} (entry {e['index']})")

    # ---------------------------------------------------------------- loop
    def start(self):
        me = self.api.get_me()
        self.bot_username = "@" + me.get("username", "")
        self.bootstrap()
        self.sync()                      # catch up BEFORE saying we are alive
        cert = self.ledger.state.nodes.get(self.id)
        if not cert or cert["pub"] != self.key.pub or cert["revoked"]:
            raise RuntimeError(f"node '{self.id}' has no valid genesis certificate in the ledger yet "
                               "(send its cert.json to the writer with caption /addnode)")
        if cert["bot"].lower() != self.bot_username.lower():
            raise RuntimeError(f"certificate is for {cert['bot']}, but this token is {self.bot_username}")
        self.heartbeat()
        self.process_work()
        self.log(f"started as {self.bot_username}, rank {self.rank}, {len(self.ledger)} entries, "
                 f"writer = {self.node_bot(self.writer())}")

    def tick(self, poll=20):
        for u in self.api.get_updates(self.st["offset"], timeout=poll):
            try:
                self.handle_update(u)
            except Exception as x:
                self.log("update failed:", repr(x))
                self.st["offset"] = u["update_id"] + 1
        now = self.clock()
        if now - self.last_sync >= self.sync_secs:
            self.sync()
            self.process_work()
        if now - self.last_hb >= self.hb_secs:
            self.heartbeat()
        self.save()

    def run_forever(self):
        self.start()
        while True:
            try:
                self.tick()
            except KeyboardInterrupt:
                raise
            except Exception as x:
                self.log("tick error:", repr(x))
                time.sleep(5)
