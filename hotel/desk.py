"""The front desk: the Telegram bot people talk to.

People only see two glass buttons (📤 Upload / ▶️ Watch) and can type a room number to watch.
Behind the desk everything is the hotel:

  video in  -> SHA-256 + Merkle root -> the desk keeps a copy on its shelf (a folder, or the archive
               channel when the shelf is a TelegramShelf) - that copy is the "source"
            -> a check-in transaction signed with the person's own hotel key -> room #N
            -> housekeepers archive it, receptionists accept it -> the video comes back
               watermarked with #N, and anyone can watch it by typing N.

Each Telegram user gets their own Ed25519 key, kept by this desk (users/<hmac>.key; the
Telegram id is never stored in clear). Their keys and free check-ins live on the chain.
"""
import hashlib
import hmac
import json
import os
import random
import re
import shutil
import time
import uuid

from .agents import describe_file, fetch
from .crypto import Key, file_sha256
from .node import Wallet
from .state import description_problem

UPLOAD_BTN = {"text": "📤 Upload", "callback_data": "up"}
CANCEL_BTN = {"text": "✖ Cancel", "callback_data": "cancel"}
WATCH_BTN = {"text": "▶️ Watch", "callback_data": "watch"}
UPLOAD_MENU = {"inline_keyboard": [[UPLOAD_BTN, WATCH_BTN]]}          # the main menu
WATCH_MENU = {"inline_keyboard": [[{"text": "🆕 Latest", "callback_data": "latest"},
                                   {"text": "🎲 Random", "callback_data": "random"}],
                                  [CANCEL_BTN]]}
CANCEL_MENU = {"inline_keyboard": [[CANCEL_BTN]]}
CONFIRM_MENU = {"inline_keyboard": [[UPLOAD_BTN, CANCEL_BTN]]}
MB = 1024 * 1024
ROOM_RE = re.compile(r"^#?\s*(\d{1,9})$")
WELCOME = ("🛎 Welcome to Hilbertx — Hilbert's Hotel, where every video gets its own room.\n\n"
           "Tap 📤 Upload to check a video in, or ▶️ Watch to see one.\n"
           "Want to hold the network and earn keys? /seed")
REPO = "https://github.com/samjahanirad/hilbertx"


class FrontDesk:
    def __init__(self, node, api, cfg, shelf, log=print, render=None):
        """node: a hotel Node; api: BotAPI (or the test fake); shelf: agents.Storage;
        render(src, dst, room_number) makes the watermarked copy (None = send the original)."""
        self.node, self.api, self.cfg, self.shelf, self.log = node, api, cfg, shelf, log
        self.render = render
        self.dir = cfg["data_dir"]
        self.users_dir = os.path.join(self.dir, "users")
        self.tmp = os.path.join(self.dir, "desk-tmp")
        os.makedirs(self.users_dir, exist_ok=True)
        os.makedirs(self.tmp, exist_ok=True)
        self.salt = cfg["salt"].encode()
        self.archive = cfg.get("archive_chat_id")
        self.max_bytes = int(cfg.get("max_mb", 20)) * MB
        self.operators = set(cfg.get("operators", []))
        self.path = os.path.join(self.dir, "desk.json")
        self.st = {"offset": None, "upload": [], "confirm": {}, "desc": {}, "track": {}, "rendition": {},
                   "feed_chat": cfg.get("feed_chat_id"), "feed": []}
        self._username = None
        self.hub_url = cfg.get("public_hub")       # str or a function returning the current address
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.st.update(json.load(f))
        self.wallets = {}
        node.listeners.append(lambda n, b: self.on_block())

    # ---------------------------------------------------------------- users
    def uid(self, tg_id):
        return hmac.new(self.salt, str(tg_id).encode(), hashlib.sha256).hexdigest()[:24]

    def wallet(self, uid):
        if uid not in self.wallets:
            p = os.path.join(self.users_dir, uid + ".key")
            if not os.path.exists(p):
                Key.generate().save(p)
            self.wallets[uid] = Wallet(Key.load(p), self.node)
        return self.wallets[uid]

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.st, f)
        os.replace(tmp, self.path)

    # ---------------------------------------------------------------- telegram helpers
    def reply(self, chat, text, markup=None):
        return self.api.send_message(chat, text, reply_markup=markup)

    def show(self, chat, mid, text, markup=None):
        if mid:
            try:
                return self.api.edit_message_text(chat, mid, text, reply_markup=markup)
            except Exception:
                pass
        return self.reply(chat, text, markup)

    def drop(self, chat, mid):
        if mid:
            try:
                self.api.delete_message(chat, mid)
            except Exception:
                pass

    # ---------------------------------------------------------------- updates
    def tick(self, poll=1):
        for u in self.api.get_updates(self.st["offset"], timeout=poll):
            self.st["offset"] = u["update_id"] + 1
            try:
                self.handle(u)
            except Exception as e:
                self.log("desk: update failed:", repr(e))
        self.save()

    def handle(self, u):
        if "callback_query" in u:
            cb = u["callback_query"]
            self.api.answer_callback(cb["id"])
            chat, mid, data = cb["message"]["chat"]["id"], cb["message"].get("message_id"), cb.get("data", "")
            if any(k in cb["message"] for k in ("video", "animation", "document")):
                mid = None          # a button under a video: answer below it, never overwrite the video
            tg_id = cb.get("from", {}).get("id", chat)
            if data == "up":
                pending = self.st["confirm"].pop(str(chat), None)
                if pending:
                    self.drop(chat, mid)
                    return self.submit(chat, tg_id, pending)
                if chat not in self.st["upload"]:
                    self.st["upload"].append(chat)
                return self.show(chat, mid, "📤 Send your video now, with a short description as the caption.",
                                 CANCEL_MENU)
            if data == "cancel":
                self._forget(chat)
                return self.show(chat, mid, "Cancelled.", UPLOAD_MENU)
            if data == "watch":
                return self.show(chat, mid, self.watch_prompt(), WATCH_MENU)
            if data in ("latest", "random"):
                rooms = self.archived()
                if not rooms:
                    return self.show(chat, mid, "No videos in the hotel yet. Be the first: tap 📤 Upload.",
                                     UPLOAD_MENU)
                self.drop(chat, mid)
                return self.deliver(chat, rooms[-1] if data == "latest" else random.choice(rooms))
            if data.startswith("w:") and data[2:].isdigit():
                return self.watch(chat, int(data[2:]))
            return
        msg = u.get("message")
        if not msg or msg.get("chat", {}).get("type") != "private":
            return
        chat, tg_id = msg["chat"]["id"], msg.get("from", {}).get("id", msg["chat"]["id"])
        text = (msg.get("text") or "").strip()
        doc = msg.get("document") or {}
        media = msg.get("video") or msg.get("animation") or (
            doc if doc.get("mime_type", "").startswith("video/") else None)
        if media:
            if chat in self.st["upload"]:
                self.st["upload"].remove(chat)
                return self.submit(chat, tg_id, {"media": media, "caption": msg.get("caption") or ""})
            self.st["confirm"][str(chat)] = {"media": media, "caption": msg.get("caption") or ""}
            return self.reply(chat, "Check this video in at Hilbertx?", CONFIRM_MENU)
        if str(chat) in self.st["desc"] and text and not text.startswith("/"):
            return self.got_description(chat, text)
        if text.lower() in ("/start", "/help"):
            return self.reply(chat, WELCOME, UPLOAD_MENU)
        deep = re.match(r"^/start r(\d{1,9})$", text)
        if deep:                                  # t.me/<bot>?start=r12 from a Feed post
            return self.watch(chat, int(deep.group(1)))
        if text.lower().split(" ")[0] == "/feed" and tg_id in self.operators:
            return self.set_feed(chat, text[5:].strip())
        if text.lower() == "/keys":
            return self.keys(chat, tg_id)
        if text.lower() == "/seed":
            return self.seed_help(chat)
        if text.lower() == "/cancel":
            self._forget(chat)
            return self.reply(chat, "Cancelled.", UPLOAD_MENU)
        if text.lower() == "/status" and tg_id in self.operators:
            return self.status(chat)
        m = ROOM_RE.match(text)
        if m:
            return self.watch(chat, int(m.group(1)))
        if chat in self.st["upload"]:
            return self.reply(chat, "Waiting for a video… send one, or tap Cancel.", CANCEL_MENU)
        return self.reply(chat, "Tap 📤 Upload to check a video in, or ▶️ Watch to see one.", UPLOAD_MENU)

    def _forget(self, chat):
        if chat in self.st["upload"]:
            self.st["upload"].remove(chat)
        self.st["confirm"].pop(str(chat), None)
        d = self.st["desc"].pop(str(chat), None)
        if d and not self.node.state.room_by_sha(d["sha"]) and d["sha"] not in self.st["track"]:
            self.shelf.delete(d["sha"])

    # ---------------------------------------------------------------- check-in
    def submit(self, chat, tg_id, item):
        media, caption = item["media"], item["caption"].strip()
        if media.get("file_size", 0) > self.max_bytes:
            return self.reply(chat, f"Too big. Max {self.max_bytes // MB} MB per video.", UPLOAD_MENU)
        status = self.reply(chat, "⏳ 1/3 Downloading your video…")
        sid = status.get("message_id")
        part = os.path.join(self.tmp, uuid.uuid4().hex + ".part")
        try:
            self.api.download(media["file_id"], part)
            info = describe_file(part)
        except Exception as e:
            self.log("desk: download failed:", repr(e))
            if os.path.exists(part):
                os.remove(part)
            return self.show(chat, sid, "❌ Could not download that video. Please try again.", UPLOAD_MENU)
        if not info["mime"]:
            os.remove(part)
            return self.show(chat, sid, "❌ That is not a video I can archive (mp4, mov, webm or mkv).", UPLOAD_MENU)
        sha = info["sha256"]
        room = self.node.state.room_by_sha(sha)
        if room:
            os.remove(part)
            self.drop(chat, sid)
            return self.deliver(chat, room, f"This video is already in room #{room['number']}.")
        if sha in self.st["track"]:
            os.remove(part)
            return self.show(chat, sid, "⏳ This video is already checking in.")
        if self.shelf.has(sha):
            os.remove(part)
        else:
            self.shelf.put(part, sha)
        uid = self.uid(tg_id)
        prob = description_problem(caption, self.node.state.p) if caption else "no description yet"
        if prob:
            self.st["desc"][str(chat)] = {"sha": sha, "info": info, "sid": sid, "uid": uid}
            hint = f"\n\n({prob})" if caption else ""
            return self.show(chat, sid, "✍️ Write a short description for your video "
                                        "(10–280 characters, at least 2 words)." + hint, CANCEL_MENU)
        return self.checkin(chat, uid, sha, info, caption, sid)

    def got_description(self, chat, text):
        d = self.st["desc"][str(chat)]
        prob = description_problem(text, self.node.state.p)
        if prob:
            return self.reply(chat, f"✍️ {prob[0].upper() + prob[1:]}. Please write it again.", CANCEL_MENU)
        del self.st["desc"][str(chat)]
        return self.checkin(chat, d["uid"], d["sha"], d["info"], text, d["sid"])

    def checkin(self, chat, uid, sha, info, description, sid):
        st = self.node.state
        w = self.wallet(uid)
        a = st.account(w.address)
        if a["checkins"] >= st.p["free_checkins"] and not st.has_access(w.address):
            return self.show(chat, sid, f"🔑 You have used your {st.p['free_checkins']} free check-ins. "
                                        "More need a stay, paid with keys — keys are earned by housekeeping "
                                        "(archiving videos for the hotel). /keys shows yours.", UPLOAD_MENU)
        body = dict(info, description=description, source=self.shelf.location(sha))
        tx = w.send("checkin", body)
        self.st["track"][sha] = {"chat": chat, "uid": uid, "addr": w.address, "sid": sid, "stage": "sent",
                                 "nonce": tx["nonce"], "since": time.time()}
        self.show(chat, sid, "⏳ 2/3 Checking in at the hotel…")

    # ---------------------------------------------------------------- following the chain
    def on_block(self):
        st = self.node.state
        for w in self.wallets.values():
            if w.pending:
                w.on_block()
        for sha, t in list(self.st["track"].items()):
            w = self.wallet(t["uid"])
            fail = next((f for f in w.failed if f[0] == "checkin" and f[1].get("sha256") == sha), None)
            room = st.room_by_sha(sha)
            if fail and not room:
                w.failed.remove(fail)
                del self.st["track"][sha]
                self.show(t["chat"], t["sid"], f"❌ The hotel refused this check-in: {fail[2]}.", UPLOAD_MENU)
                continue
            if not room:
                continue
            if room["guest"] != t["addr"]:
                del self.st["track"][sha]
                self.drop(t["chat"], t["sid"])
                self.deliver(t["chat"], room, f"This video is already in room #{room['number']}.")
                continue
            if t["stage"] == "sent":
                t["stage"] = "room"
                self.show(t["chat"], t["sid"], f"🛎 3/3 Room #{room['number']} is yours. "
                                               "Housekeepers are archiving it…")
            if room["status"] == "archived":
                del self.st["track"][sha]
                self.drop(t["chat"], t["sid"])
                self.deliver(t["chat"], room, f"✅ Archived in room #{room['number']}.")
        self.post_feed()
        self.save()

    # ---------------------------------------------------------------- watching
    def watch(self, chat, number):
        st = self.node.state
        room = st.room(number)
        if not room:
            n = len(st.d["rooms"])
            return self.reply(chat, f"There is no room #{number} yet — the hotel has {n} room{'s' * (n != 1)}.",
                              UPLOAD_MENU)
        if room["status"] != "archived":
            word = "is still waiting for housekeepers" if room["status"] == "waiting" else "has no archived copy left"
            return self.reply(chat, f"Room #{number} {word}.", UPLOAD_MENU)
        return self.deliver(chat, room)

    def archived(self):
        return [r for r in self.node.state.d["rooms"] if r["status"] == "archived"]

    def watch_prompt(self):
        rooms = self.archived()
        if not rooms:
            return "No videos in the hotel yet. Be the first: tap 📤 Upload."
        return (f"▶️ Type a room number (1–{rooms[-1]['number']}), or pick one:")

    def video_menu(self, room):
        """◀ / ▶ to the neighbouring archived rooms, then the main buttons."""
        n = room["number"]
        rooms = [r["number"] for r in self.archived()]
        prev = max((x for x in rooms if x < n), default=None)
        nxt = min((x for x in rooms if x > n), default=None)
        nav = []
        if prev:
            nav.append({"text": f"◀ #{prev}", "callback_data": f"w:{prev}"})
        if nxt:
            nav.append({"text": f"#{nxt} ▶", "callback_data": f"w:{nxt}"})
        return {"inline_keyboard": ([nav] if nav else []) + [[UPLOAD_BTN, WATCH_BTN]]}

    def caption(self, room, intro=None):
        text = f"Hilbertx #{room['number']} · {room['description']}"
        return (intro + "\n" + text if intro else text)[:1024]

    def deliver(self, chat, room, intro=None):
        cap, menu = self.caption(room, intro), self.video_menu(room)
        mid = self.st["rendition"].get(str(room["number"]))
        if mid and self.archive:
            try:
                return self.api.copy_message(chat, self.archive, mid, caption=cap, reply_markup=menu)
            except Exception as e:
                self.log("desk: rendition gone, making it again:", repr(e))

        def use(mid, out):
            if mid:
                return self.api.copy_message(chat, self.archive, mid, caption=cap, reply_markup=menu)
            return self.api.send_video(chat, out, caption=cap, reply_markup=menu)
        made = self.with_rendition(room, use)
        if made is None:
            return self.reply(chat, f"Room #{room['number']}: no housekeeper is reachable right now. "
                                    "Try again later.", UPLOAD_MENU)
        return made

    def with_rendition(self, room, use):
        """Make room's 9:16 copy once (posted to the archive channel, if any) and call
        use(archive_message_id or None, local_file). None when no copy of the original is reachable."""
        n = str(room["number"])
        src = self.local_copy(room)
        if not src:
            return None
        out = os.path.join(self.tmp, f"Hilbertx-{n}.mp4")
        try:
            if self.render:
                self.render(src, out, room["number"])
            else:
                shutil.copyfile(src, out)
            mid = None
            if self.archive:
                m = self.api.send_video(self.archive, out, caption=self.caption(room))
                mid = self.st["rendition"][n] = m["message_id"]
                self.save()
            return use(mid, out)
        finally:
            if os.path.exists(out):
                os.remove(out)
            self.shelf.release(src)
            if src.startswith(self.tmp) and os.path.exists(src):
                os.remove(src)

    def local_copy(self, room):
        """The original video: from our own shelf, else from any accepted housekeeper (SHA-checked).
        The caller releases it (shelf.release + delete if it is in our tmp folder)."""
        p = self.shelf.local(room["sha256"]) if self.shelf.has(room["sha256"]) else None
        if p:
            return p
        dest = os.path.join(self.tmp, room["sha256"] + ".get")
        for loc in self.node.state.locations(room["number"]):
            try:
                fetch(loc, dest, room["size"])
                if file_sha256(dest) == room["sha256"]:
                    return dest
            except Exception:
                pass
        if os.path.exists(dest):
            os.remove(dest)
        return None

    # ---------------------------------------------------------------- the public Feed channel
    @property
    def username(self):
        if self._username is None:
            try:
                self._username = self.api.get_me().get("username") or ""
            except Exception:
                return ""
        return self._username

    def set_feed(self, chat, arg):
        """Operator: /feed @SomeChannel (the bot must be admin there), /feed off, or /feed to see it."""
        if not arg:
            cur = self.st.get("feed_chat")
            return self.reply(chat, f"Feed channel: {cur or 'none'} · {len(self.st['feed'])} rooms posted.\n"
                                    "Set it with /feed @channel (add me as admin first), or /feed off.")
        if arg.lower() == "off":
            self.st["feed_chat"] = None
            self.save()
            return self.reply(chat, "Feed off.")
        try:
            c = self.api.get_chat(int(arg) if re.match(r"^-?\d+$", arg) else arg)
        except Exception:
            return self.reply(chat, "I can't see that channel. Add me as an admin there first, then try again.")
        self.st["feed_chat"], self.st["feed"] = c["id"], []
        self.save()
        self.post_feed()
        return self.reply(chat, f"Feed = {arg}. Every archived room goes there, one per block.")

    def post_feed(self):
        """Post the next archived room that is not in the Feed yet (one per call: gentle on limits)."""
        feed = self.st.get("feed_chat")
        if not feed:
            return
        done = set(self.st["feed"])
        room = next((r for r in self.archived() if r["number"] not in done), None)
        if not room:
            return
        n = room["number"]
        cap = self.caption(room)
        markup = ({"inline_keyboard": [[{"text": "🛎 Open Hilbertx",
                                         "url": f"https://t.me/{self.username}?start=r{n}"}]]}
                  if self.username else None)
        mid = self.st["rendition"].get(str(n))
        try:
            if mid and self.archive:
                try:
                    self.api.copy_message(feed, self.archive, mid, caption=cap, reply_markup=markup)
                except Exception:
                    self.st["rendition"].pop(str(n), None)     # gone: make it again next time
                    return
            else:
                def use(mid, out):
                    if mid:
                        return self.api.copy_message(feed, self.archive, mid, caption=cap, reply_markup=markup)
                    return self.api.send_video(feed, out, caption=cap, reply_markup=markup)
                if self.with_rendition(room, use) is None:
                    return
        except Exception as e:
            self.log("desk: feed post failed:", repr(e))
            return
        self.st["feed"].append(n)
        self.save()

    # ---------------------------------------------------------------- info
    def seed_help(self, chat):
        url = self.hub_url() if callable(self.hub_url) else self.hub_url
        where = (f"hilbertx seed --join {url}" if url else
                 "(the hotel has no public address right now, try again later)")
        return self.reply(chat, "🧹 Seed Hilbertx: keep videos in your own Telegram channel and earn keys.\n\n"
                                "1. In Telegram: @BotFather → /newbot → copy the token\n"
                                f"2. On your computer: pip install git+{REPO}\n"
                                f"3. Run: {where}\n"
                                "4. Make a private channel and add your bot as admin.\n\n"
                                "Your computer keeps no videos. See your keys with: hilbertx status",
                          UPLOAD_MENU)

    def keys(self, chat, tg_id):
        st = self.node.state
        w = self.wallet(self.uid(tg_id))
        a = st.account(w.address)
        left = max(0, st.p["free_checkins"] - a["checkins"])
        stay = f"active until block {a['stay_until']}" if st.has_access(w.address) else "none"
        return self.reply(chat, f"🔑 Your hotel account\nKeys: {a['balance']}\nFree check-ins left: {left}\n"
                                f"Stay: {stay}\nRooms checked in: {a['checkins']}\nAddress: {w.address}",
                          UPLOAD_MENU)

    def status(self, chat):
        st = self.node.state
        arch = sum(r["status"] == "archived" for r in st.d["rooms"])
        return self.reply(chat, f"🏨 Block {st.height} · {len(st.d['rooms'])} rooms ({arch} archived) · "
                                f"{len(st.validators)} receptionists · {len(self.node.mempool)} waiting txs")
