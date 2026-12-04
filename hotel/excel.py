"""Plain Excel views of the hotel, only for reading (the chain is the truth, not these files).
One topic per file, one simple sheet, no formatting."""
import datetime
import os

from openpyxl import Workbook

from .crypto import address
from .state import block_id

ROLE_ORDER = ("Receptionist", "Housekeeper", "Guest")


def _save(path, header, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = os.path.splitext(os.path.basename(path))[0][:31]
    ws.append(header)
    for r in rows:
        ws.append(r)
    tmp = path + ".tmp.xlsx"
    wb.save(tmp)
    os.replace(tmp, path)
    return path


def _when(ms):
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def export_all(state, folder, blocks=(), labels=None):
    """Write Hotel_Rooms/Archives/Accounts/Blocks.xlsx into `folder`. labels: {address: name}."""
    os.makedirs(folder, exist_ok=True)
    d = state.d
    names = dict(labels or {})
    for pub, nm in d["names"].items():
        names.setdefault(address(pub), nm)

    def who(addr):
        return names.get(addr, addr)

    rooms = []
    for r in d["rooms"]:
        acc = [d["claims"][c] for c in r["archives"] if d["claims"][c]["status"] == "accepted"]
        rooms.append([r["number"], r["status"], r["description"], who(r["guest"]), r["height"],
                      round(r["size"] / 1e6, 3), r["mime"], len(acc), ", ".join(who(c["housekeeper"]) for c in acc),
                      r["sha256"], r["root"]])
    out = [_save(os.path.join(folder, "Hotel_Rooms.xlsx"),
                 ["Room", "Status", "Description", "Guest", "Checked in at block", "Size MB", "Format",
                  "Copies", "Housekeepers", "SHA-256", "Merkle root"], rooms)]

    arch = []
    for cid in sorted(d["claims"], key=lambda c: tuple(int(x) for x in c.split("-"))):
        c = d["claims"][cid]
        yes = [names.get(address(p), p[:8]) for p, (ok, _) in c["votes"].items() if ok]
        no = [f"{names.get(address(p), p[:8])}: {why}" for p, (ok, why) in c["votes"].items() if not ok]
        arch.append([cid, c["room"], who(c["housekeeper"]), c["status"], c["height"], c["accepted_at"] or "",
                     len(yes), len(no), "; ".join(no), c["proofs"], c["misses"], c["description"], c["location"]])
    out.append(_save(os.path.join(folder, "Hotel_Archives.xlsx"),
                     ["Claim", "Room", "Housekeeper", "Status", "Claimed at block", "Accepted at block",
                      "Valid votes", "Invalid votes", "Why invalid", "Storage proofs", "Missed epochs",
                      "Description", "Location"], arch))

    vals = {address(p): w for p, w in d["validators"].items()}
    hks = {c["housekeeper"] for c in d["claims"].values()}
    accts = []
    for addr, a in d["accounts"].items():
        role = "Receptionist" if addr in vals else ("Housekeeper" if addr in hks else "Guest")
        accts.append([who(addr), role, a["balance"], a["stay_until"], "yes" if a["stay_until"] >= d["height"] else "no",
                      a["checkins"], a["nonce"], vals.get(addr, ""), addr])
    accts.sort(key=lambda r: (ROLE_ORDER.index(r[1]), str(r[0])))
    out.append(_save(os.path.join(folder, "Hotel_Accounts.xlsx"),
                     ["Name", "Role", "Keys", "Stay until block", "Has stay now", "Check-ins", "Txs sent",
                      "Receptionist power", "Address"], accts))

    rows = []
    for b, cm in blocks:
        hd = b["header"]
        kinds = {}
        for t in b["txs"]:
            kinds[t["type"]] = kinds.get(t["type"], 0) + 1
        rows.append([hd["height"], _when(hd["time"]), names.get(address(hd["proposer"]), hd["proposer"][:8]),
                     len(b["txs"]), ", ".join(f"{k} {v}" for k, v in sorted(kinds.items())), cm["r"],
                     len(cm["sigs"]), block_id(b), hd["prev"], hd["state_root"]])
    out.append(_save(os.path.join(folder, "Hotel_Blocks.xlsx"),
                     ["Block", "Time", "Proposer", "Txs", "Tx types", "Round", "Signatures", "Block hash",
                      "Previous block", "State root"], rows))
    return out
