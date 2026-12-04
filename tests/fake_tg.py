"""In-memory Telegram for tests. Mimics the parts of the Bot API Hilbertx uses,
including the hard limits that shape the design:
  * file_id is per bot (bot B cannot download bot A's file_id); file_unique_id is shared
  * bots do NOT receive other bots' channel posts
  * a bot can only forward/copy from chats it is a member of
"""
import copy
import hashlib
import itertools
import os
import uuid
from collections import defaultdict

from hilbert.tg import TGError


class FakeNet:
    def __init__(self):
        self.chats = {}                  # chat key -> {"next": int, "msgs": {}, "pinned": id}
        self.members = defaultdict(set)  # channel id -> bot usernames
        self.blobs = {}                  # file_unique_id -> bytes
        self.fids = {}                   # file_id -> (bot, unique)
        self.queues = defaultdict(list)  # bot -> updates
        self.inbox = defaultdict(list)   # user id -> [(bot, msg)]
        self.upd_id = itertools.count(1)
        self.down = set()                # bots whose API calls fail (bot offline)

    def _chat(self, key):
        return self.chats.setdefault(key, {"next": 1, "msgs": {}, "pinned": None})

    def _key(self, bot, chat_id):
        return ("dm", bot, chat_id) if chat_id > 0 else chat_id

    def _post(self, key, msg):
        c = self._chat(key)
        msg = dict(msg, message_id=c["next"], chat={"id": key[2] if isinstance(key, tuple) else key,
                                                     "type": "private" if isinstance(key, tuple) else "channel"})
        c["msgs"][c["next"]] = msg
        c["next"] += 1
        return msg

    def file_for(self, bot, unique, size, kind="video", name=None):
        fid = f"{bot}|{unique}|{uuid.uuid4().hex[:6]}"
        self.fids[fid] = (bot, unique)
        f = {"file_id": fid, "file_unique_id": unique, "file_size": size}
        if kind == "document":
            f["file_name"] = name or "file"
            f["mime_type"] = "application/octet-stream"
        return f

    def store(self, bot, path, kind="video"):
        data = open(path, "rb").read()
        unique = hashlib.sha256(data).hexdigest()[:16]
        self.blobs[unique] = data
        return self.file_for(bot, unique, len(data), kind, os.path.basename(path))

    def reissue(self, msg, bot):
        m = copy.deepcopy(msg)
        for k in ("video", "document", "animation"):
            if k in m:
                m[k] = dict(m[k], **{"file_id": self.file_for(bot, m[k]["file_unique_id"], m[k]["file_size"])["file_id"]})
        return m

    # ---- user side ----
    def user_send(self, bot, uid, text=None, video=None, caption=None):
        msg = {"from": {"id": uid}}
        if text:
            msg["text"] = text
        if video:
            msg["video"] = self.store(bot, video)
            msg["video"]["duration"] = 2
        if caption:
            msg["caption"] = caption
        m = self._post(("dm", bot, uid), msg)
        self.queues[bot].append({"update_id": next(self.upd_id), "message": m})
        return m

    def user_forward(self, bot, uid, msg):
        """User forwards a video they received (same file_unique_id) to a bot."""
        m = self._post(("dm", bot, uid), dict(self.reissue({k: v for k, v in msg.items()
                                                           if k in ("video", "caption")}, bot),
                                              **{"from": {"id": uid}}))
        self.queues[bot].append({"update_id": next(self.upd_id), "message": m})
        return m


class FakeBot:
    def __init__(self, net: FakeNet, username):
        self.net, self.username = net, username.lstrip("@")

    def _up(self):
        if self.username in self.net.down:
            raise TGError(0, "network failure")

    def _from(self, chat_id):
        key = self.net._key(self.username, chat_id)
        if not isinstance(key, tuple) and self.username not in self.net.members[chat_id]:
            raise TGError(403, "Forbidden: bot is not a member of the channel chat")
        return key

    def get_me(self):
        return {"id": hash(self.username) & 0xffff, "is_bot": True, "username": self.username}

    def get_updates(self, offset=None, timeout=0, allowed=None):
        self._up()
        q = self.net.queues[self.username]
        out = [u for u in q if offset is None or u["update_id"] >= offset]
        q.clear()
        return out

    def _send(self, chat_id, msg):
        self._up()
        key = self._from(chat_id)
        m = self.net._post(key, msg)
        if chat_id > 0:
            self.net.inbox[chat_id].append((self.username, m))
        return m

    def send_message(self, chat_id, text, reply_markup=None, **kw):
        assert len(text) <= 4096, "message too long"
        return self._send(chat_id, {"text": text, "reply_markup": reply_markup})

    def send_video(self, chat_id, path, caption=None, reply_markup=None):
        return self._send(chat_id, {"video": self.net.store(self.username, path), "caption": caption})

    def send_document(self, chat_id, path, caption=None, **kw):
        return self._send(chat_id, {"document": self.net.store(self.username, path, "document"), "caption": caption})

    def _get(self, from_chat_id, message_id):
        key = self._from(from_chat_id)
        m = self.net._chat(key)["msgs"].get(message_id)
        if not m or m.get("service"):
            raise TGError(400, "Bad Request: message to forward not found")
        return m

    def forward_message(self, chat_id, from_chat_id, message_id):
        self._up()
        src = self._get(from_chat_id, message_id)
        body = {k: v for k, v in src.items() if k in ("text", "caption", "video", "document")}
        return self._send(chat_id, self.net.reissue(body, self.username))

    def copy_message(self, chat_id, from_chat_id, message_id, caption=None, reply_markup=None):
        self._up()
        src = self._get(from_chat_id, message_id)
        body = {k: v for k, v in src.items() if k in ("text", "caption", "video", "document")}
        if caption is not None:
            body["caption"] = caption
        body["reply_markup"] = reply_markup
        m = self._send(chat_id, self.net.reissue(body, self.username))
        return {"message_id": m["message_id"]}

    def delete_message(self, chat_id, message_id):
        self.net._chat(self.net._key(self.username, chat_id))["msgs"].pop(message_id, None)
        return True

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self._up()
        m = self.net._chat(self._from(chat_id))["msgs"].get(message_id)
        if not m:
            raise TGError(400, "Bad Request: message to edit not found")
        m["text"] = text
        m["reply_markup"] = reply_markup
        if chat_id > 0:
            self.net.inbox[chat_id].append((self.username, m))
        return m

    def pin_message(self, chat_id, message_id):
        self._up()
        c = self.net._chat(self._from(chat_id))
        c["pinned"] = message_id
        self.net._post(chat_id, {"service": True, "pinned_message": message_id})   # like Telegram
        return True

    def get_chat(self, chat_id):
        self._up()
        c = self.net._chat(self._from(chat_id))
        out = {"id": chat_id}
        if c["pinned"] and c["pinned"] in c["msgs"]:
            out["pinned_message"] = self.net.reissue(c["msgs"][c["pinned"]], self.username)
        return out

    def answer_callback(self, cb_id, text=None):
        return True

    def download(self, file_id, dst):
        self._up()
        owner, unique = self.net.fids.get(file_id, (None, None))
        if owner != self.username:
            raise TGError(400, "Bad Request: wrong file_id or the file is temporarily unavailable")
        with open(dst, "wb") as f:
            f.write(self.net.blobs[unique])
        return dst
