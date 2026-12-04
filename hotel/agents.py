"""The three hotel roles as automatic agents. Each one watches a node and reacts to new blocks.

Guest         check in a video; later watch any room (fetched from a housekeeper, SHA-checked)
Housekeeper   archive rooms automatically, keep the copy, answer storage challenges -> earns keys
Receptionist  inspect every archive claim (download, SHA-256, Merkle root, video format,
              description) and vote valid / invalid
"""
import os
import shutil
import subprocess
import urllib.parse

from . import merkle
from .crypto import file_sha256, b64
from .state import challenge, description_problem, location_problem

FETCH_TIMEOUT = 60


# ---------------------------------------------------------------- files
def sniff_mime(path):
    """Container type from the first bytes (no trust in file names)."""
    with open(path, "rb") as f:
        head = f.read(64)
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "video/quicktime" if head[8:12] == b"qt  " else "video/mp4"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "video/webm" if b"webm" in head else "video/x-matroska"
    return None


def describe_file(path):
    size = os.path.getsize(path)
    return {"sha256": file_sha256(path), "root": merkle.file_root(path), "size": size, "mime": sniff_mime(path)}


def file_url(path):
    return "file://" + urllib.parse.quote(os.path.abspath(path).replace("\\", "/"))


def fetch(location, dest, max_size):
    """Download `location` to `dest`, never more than max_size bytes. Raises on failure."""
    if location.startswith("file://"):
        src = urllib.parse.unquote(location[len("file://"):])
        if os.name == "nt" and src.startswith("/") and len(src) > 2 and src[2] == ":":
            src = src[1:]
        if os.path.getsize(src) > max_size:
            raise ValueError("file larger than announced")
        shutil.copyfile(src, dest)
        return dest
    if location.startswith(("http://", "https://")):
        import requests
        with requests.get(location, stream=True, timeout=FETCH_TIMEOUT) as r:
            r.raise_for_status()
            got = 0
            with open(dest, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    got += len(chunk)
                    if got > max_size:
                        raise ValueError("file larger than announced")
                    f.write(chunk)
        return dest
    raise ValueError("unsupported location " + location.split(":", 1)[0])


def deep_video_check(path):
    """Optional: ask ffprobe whether the file really decodes as a video stream."""
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    r = subprocess.run([exe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type",
                        "-of", "csv=p=0", path], capture_output=True, text=True, timeout=60)
    return r.returncode == 0 and "video" in r.stdout


class Storage:
    """A housekeeper's shelf: files named by their SHA-256."""

    def __init__(self, folder, public_url=None):
        """public_url: e.g. http://203.0.113.5:7700 when a Hub serves this shelf to other nodes."""
        self.dir = folder
        self.public_url = public_url.rstrip("/") if public_url else None
        os.makedirs(folder, exist_ok=True)

    def path(self, sha):
        return os.path.join(self.dir, sha + ".bin")

    def has(self, sha):
        return os.path.exists(self.path(sha))

    def put(self, src, sha):
        os.replace(src, self.path(sha))
        return self.path(sha)

    def location(self, sha):
        if self.public_url:
            return f"{self.public_url}/file/{sha}"
        return file_url(self.path(sha))

    def delete(self, sha):
        if self.has(sha):
            os.remove(self.path(sha))


# ---------------------------------------------------------------- roles
class Guest:
    def __init__(self, node, inbox):
        self.node, self.wallet = node, node.wallet
        self.inbox = inbox
        os.makedirs(inbox, exist_ok=True)

    @property
    def address(self):
        return self.wallet.address

    def checkin(self, path, description, source=None):
        info = describe_file(path)
        if not info["mime"]:
            raise ValueError("not a video file (mp4/mov/webm/mkv)")
        prob = description_problem(description, self.node.state.p)
        if prob:
            raise ValueError(prob)
        body = dict(info, description=description, source=source or file_url(path))
        return self.wallet.send("checkin", body)

    def stay(self, keys):
        return self.wallet.send("stay", {"keys": keys})

    def watch(self, number):
        """Fetch room #number from any accepted housekeeper; the SHA-256 proves it is the original."""
        st = self.node.state
        room = st.room(number)
        if not room:
            raise KeyError(f"no room #{number}")
        for loc in st.locations(number):
            dest = os.path.join(self.inbox, f"room{number}.tmp")
            try:
                fetch(loc, dest, room["size"])
                if file_sha256(dest) == room["sha256"]:
                    final = os.path.join(self.inbox, f"Hilbertx-{number}.mp4")
                    os.replace(dest, final)
                    return final
            except Exception:
                pass
            if os.path.exists(dest):
                os.remove(dest)
        raise IOError(f"room #{number}: no housekeeper delivered the original")


class Housekeeper:
    MAX_PER_BLOCK = 3

    def __init__(self, node, storage, tmp, describe=None, enabled=True):
        self.node, self.wallet, self.store, self.tmp = node, node.wallet, storage, tmp
        self.describe = describe or (lambda room: room["description"])
        self.enabled = enabled
        self.tried = set()
        self.proofs_sent = set()
        os.makedirs(tmp, exist_ok=True)
        node.listeners.append(lambda n, b: self.tick())

    @property
    def address(self):
        return self.wallet.address

    def tick(self):
        if not self.enabled:
            return
        self._archive_new_rooms()
        self._answer_challenges()

    def _archive_new_rooms(self):
        st, me = self.node.state, self.address
        p = st.p
        done = 0
        for room in st.d["rooms"]:
            if done >= self.MAX_PER_BLOCK:
                break
            n = room["number"]
            if n in self.tried or room["guest"] == me:
                continue
            claims = [st.claim(c) for c in room["archives"]]
            if any(c["housekeeper"] == me for c in claims):
                continue
            if sum(c["status"] in ("pending", "accepted") for c in claims) >= p["replicas"]:
                continue
            self.tried.add(n)
            done += 1
            if not self._copy(room, [room["source"]] + st.locations(n)):
                self.node.log(self.node.name, f"housekeeper: could not get a valid copy of room #{n}")
                continue
            desc = self.describe(room)
            if description_problem(desc, p) or location_problem(self.store.location(room["sha256"])):
                continue
            self.wallet.send("archive", {"room": n, "location": self.store.location(room["sha256"]),
                                         "description": desc})

    def _copy(self, room, sources):
        if self.store.has(room["sha256"]):
            return True
        dest = os.path.join(self.tmp, room["sha256"] + ".part")
        for src in sources:
            try:
                fetch(src, dest, room["size"])
                if (os.path.getsize(dest) == room["size"] and file_sha256(dest) == room["sha256"]
                        and merkle.file_root(dest) == room["root"]):
                    self.store.put(dest, room["sha256"])
                    return True
            except Exception:
                pass
        if os.path.exists(dest):
            os.remove(dest)
        return False

    def _answer_challenges(self):
        st = self.node.state
        ep = st.d["epoch"]
        if ep["seed"] is None:
            return
        for cid, c in st.d["claims"].items():
            if c["housekeeper"] != self.address or c["status"] != "accepted":
                continue
            if c["accepted_at"] > ep["start"] or cid in ep["proved"] or (cid, ep["n"]) in self.proofs_sent:
                continue
            room = st.room(c["room"])
            if not self.store.has(room["sha256"]):
                continue  # we lost it: the network will notice
            idx = challenge(ep["seed"], cid, room["chunks"])
            chunk, path = merkle.file_proof(self.store.path(room["sha256"]), idx)
            self.proofs_sent.add((cid, ep["n"]))
            self.wallet.send("proof", {"claim": cid, "epoch": ep["n"], "index": idx,
                                       "chunk": b64(chunk), "path": path})


class Receptionist:
    def __init__(self, node, tmp, deep=False):
        assert node.wallet, "a receptionist needs its validator key"
        self.node, self.wallet, self.tmp, self.deep = node, node.wallet, tmp, deep
        self.voted = set()
        self.verdicts = {}
        os.makedirs(tmp, exist_ok=True)
        node.listeners.append(lambda n, b: self.tick())

    def tick(self):
        st = self.node.state
        if not st.validators.get(self.node.key.pub):
            return
        for cid, c in sorted(st.d["claims"].items()):
            if c["status"] != "pending" or cid in self.voted or self.node.key.pub in c["votes"]:
                continue
            self.voted.add(cid)
            ok, reason = self.inspect(c)
            self.verdicts[cid] = (ok, reason)
            self.wallet.send("attest", {"claim": cid, "valid": ok, "reason": reason})

    def inspect(self, claim):
        st = self.node.state
        room = st.room(claim["room"])
        prob = description_problem(claim["description"], st.p) or location_problem(claim["location"])
        if prob:
            return False, prob
        dest = os.path.join(self.tmp, claim["id"] + ".check")
        try:
            fetch(claim["location"], dest, room["size"])
        except Exception as e:
            return False, f"cannot download: {type(e).__name__}"[:120]
        try:
            if os.path.getsize(dest) != room["size"]:
                return False, "wrong size"
            if file_sha256(dest) != room["sha256"]:
                return False, "SHA-256 differs from the room (not the original video)"
            if merkle.file_root(dest) != room["root"]:
                return False, "Merkle root differs"
            if sniff_mime(dest) != room["mime"]:
                return False, "not the announced video format"
            if self.deep and deep_video_check(dest) is False:
                return False, "file does not decode as video"
            return True, "ok"
        finally:
            if os.path.exists(dest):
                os.remove(dest)
