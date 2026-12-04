"""Minimal Telegram Bot API client (plain HTTPS, no framework).

`base` can point at a self-hosted Bot API server (telegram-bot-api --local) to lift
the 20 MB download / 50 MB upload limits of api.telegram.org to 2 GB.
"""
import json
import os
import shutil
import time

import requests


class TGError(Exception):
    def __init__(self, code, description):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description or ""

    @property
    def not_found(self):
        d = self.description.lower()
        return self.code == 400 and ("not found" in d or "can't be forwarded" in d
                                     or "can't be copied" in d or "message_id_invalid" in d)


class BotAPI:
    def __init__(self, token, base="https://api.telegram.org", timeout=70):
        self.token = token
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.s = requests.Session()

    def call(self, method, files=None, **params):
        params = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                  for k, v in params.items() if v is not None}
        url = f"{self.base}/bot{self.token}/{method}"
        for attempt in range(5):
            try:
                if files:
                    handles = {k: open(p, "rb") for k, p in files.items()}
                    try:
                        r = self.s.post(url, data=params, files=handles, timeout=600)
                    finally:
                        for h in handles.values():
                            h.close()
                else:
                    r = self.s.post(url, data=params, timeout=self.timeout)
            except requests.RequestException:
                time.sleep(2 + attempt * 3)
                continue
            data = r.json()
            if data.get("ok"):
                return data["result"]
            if data.get("error_code") == 429:
                time.sleep(int(data.get("parameters", {}).get("retry_after", 3)) + 1)
                continue
            raise TGError(data.get("error_code"), data.get("description"))
        raise TGError(0, f"{method}: network failure after retries")

    # --- convenience wrappers (same names as the fake used in tests) ---
    def get_me(self):
        return self.call("getMe")

    def get_updates(self, offset=None, timeout=25, allowed=("message", "callback_query", "channel_post")):
        return self.call("getUpdates", offset=offset, timeout=timeout, allowed_updates=list(allowed))

    def send_message(self, chat_id, text, reply_markup=None, parse_mode=None, reply_to=None):
        return self.call("sendMessage", chat_id=chat_id, text=text, reply_markup=reply_markup,
                         parse_mode=parse_mode, disable_web_page_preview=True,
                         reply_to_message_id=reply_to)

    def send_video(self, chat_id, path, caption=None, reply_markup=None):
        return self.call("sendVideo", files={"video": path}, chat_id=chat_id, caption=caption,
                         reply_markup=reply_markup, supports_streaming=True)

    def send_document(self, chat_id, path, caption=None, disable_content_type_detection=None):
        return self.call("sendDocument", files={"document": path}, chat_id=chat_id, caption=caption,
                         disable_content_type_detection=disable_content_type_detection)

    def copy_message(self, chat_id, from_chat_id, message_id, caption=None, reply_markup=None):
        return self.call("copyMessage", chat_id=chat_id, from_chat_id=from_chat_id,
                         message_id=message_id, caption=caption, reply_markup=reply_markup)

    def forward_message(self, chat_id, from_chat_id, message_id):
        return self.call("forwardMessage", chat_id=chat_id, from_chat_id=from_chat_id,
                         message_id=message_id, disable_notification=True)

    def delete_message(self, chat_id, message_id):
        try:
            return self.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TGError:
            return False

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        return self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                         reply_markup=reply_markup)

    def pin_message(self, chat_id, message_id):
        return self.call("pinChatMessage", chat_id=chat_id, message_id=message_id,
                         disable_notification=True)

    def get_chat(self, chat_id):
        return self.call("getChat", chat_id=chat_id)

    def answer_callback(self, cb_id, text=None):
        try:
            return self.call("answerCallbackQuery", callback_query_id=cb_id, text=text)
        except TGError:
            return False

    def download(self, file_id, dst):
        info = self.call("getFile", file_id=file_id)
        fp = info["file_path"]
        if os.path.isabs(fp) and os.path.exists(fp):          # local Bot API server
            shutil.copyfile(fp, dst)
            return dst
        with self.s.get(f"{self.base}/file/bot{self.token}/{fp}", stream=True, timeout=600) as r:
            r.raise_for_status()
            with open(dst, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
        return dst
