"""Draws the four figures of the Hilbertx paper as SVG (white-paper style: thin grey boxes,
black arrows, small sans labels).  python docs/img/make_figures.py"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
HEAD = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs><marker id="a" viewBox="0 0 8 8" refX="7.5" refY="4" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" fill="#000"/></marker></defs>
<style>text{{font-family:Arial,Helvetica,sans-serif;font-size:9px;fill:#000}}.t{{text-anchor:middle}}.s{{font-size:7.5px;fill:#333}}.g{{fill:#fff;stroke:#b0b0b0;stroke-width:1}}.b{{fill:#fff;stroke:#8a8a8a;stroke-width:1}}.k{{stroke:#000;stroke-width:1.7}}.f{{fill:#e4e4e4}}.l{{stroke:#000;stroke-width:1;fill:none;marker-end:url(#a)}}.d{{stroke-dasharray:3 2}}</style>
<rect width="{w}" height="{h}" fill="#fff"/>
"""


def box(x, y, w, h, label=None, cls="b", sub=None):
    out = f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="3" class="{cls}"/>'
    if label:
        cy = y + h / 2 + (3 if not sub else -1)
        out += f'<text x="{x + w / 2}" y="{cy}" class="t">{label}</text>'
    if sub:
        out += f'<text x="{x + w / 2}" y="{y + h / 2 + 8}" class="t s">{sub}</text>'
    return out


def group(x, y, w, h, title):
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="4" class="g"/><text x="{x + 6}" y="{y + 12}">{title}</text>'


def arrow(x1, y1, x2, y2, dashed=False):
    return f'<path d="M{x1},{y1} L{x2},{y2}" class="l{" d" if dashed else ""}"/>'


def text(x, y, s, cls=""):
    return f'<text x="{x}" y="{y}" class="{cls}">{s}</text>'


def save(name, w, h, body):
    with open(os.path.join(HERE, name), "w", encoding="utf-8") as f:
        f.write(HEAD.format(w=w, h=h) + body + "</svg>\n")


# ---- Figure 1: one video's journey
b = group(4, 6, 124, 128, "Guest")
b += box(16, 26, 100, 22, "Video") + box(16, 56, 100, 22, "SHA-256", sub=None) + box(16, 86, 100, 22, "Merkle root")
b += text(66, 124, "signed with own key", "t s")
b += arrow(128, 70, 168, 70) + text(148, 63, "check in", "t s")
b += group(170, 6, 128, 128, "Room #13")
b += box(182, 24, 104, 20, "SHA-256") + box(182, 50, 104, 20, "Merkle root")
b += box(182, 76, 104, 20, "Description") + box(182, 102, 104, 20, "Status: archived")
b += arrow(298, 52, 338, 52) + text(318, 45, "archive", "t s")
b += arrow(338, 92, 298, 92, dashed=True) + text(318, 85, "location", "t s")
b += group(340, 6, 124, 128, "Housekeepers")
b += box(352, 24, 100, 22, "Copy A") + box(352, 52, 100, 22, "Copy B") + box(352, 80, 100, 22, "Copy C")
b += text(402, 124, "prove storage each epoch", "t s")
b += arrow(464, 52, 504, 52) + text(484, 45, "download", "t s")
b += arrow(504, 92, 464, 92, dashed=True) + text(484, 85, "+10 keys", "t s")
b += group(506, 6, 128, 128, "Receptionists")
b += box(518, 26, 48, 26, "R1") + box(574, 26, 48, 26, "R2") + box(518, 60, 48, 26, "R3") + box(574, 60, 48, 26, "R4")
b += text(570, 104, "check SHA, root,", "t s") + text(570, 114, "format, description", "t s")
b += text(570, 126, "&gt; 2/3 valid = accepted", "t s")
save("fig1-journey.svg", 638, 138, b)

# ---- Figure 2: proof of storage
xs = [10, 82, 160, 232]
b = box(105, 6, 90, 22, "Root (in room)")
b += box(40, 48, 70, 22, "Hash 01", "b k") + box(190, 48, 70, 22, "Hash 23")
for i, x in enumerate(xs):
    b += box(x, 90, 58, 22, f"Hash {i}", "b k" if i == 3 else "b")
    b += box(x, 132, 58, 22, f"Chunk {i}", "b f k" if i == 2 else "b")
    b += arrow(x + 29, 132, x + 29, 113)
    b += arrow(x + 29, 90, 75 if i < 2 else 225, 71)
b += arrow(75, 48, 140, 29) + arrow(225, 48, 160, 29)
b += text(150, 170, "challenge = chunk H(seed ‖ claim) mod n, seed = last block hash", "t s")
b += text(150, 181, "proof = the chunk + bold hashes (a few KB), checked against the root", "t s")
save("fig2-proof.svg", 300, 186, b)

# ---- Figure 3: consensus and blocks
xs = [6, 80, 154, 228]
b = ""
for x, lab in zip(xs, ("Propose", "Prevote", "Precommit", "Commit")):
    b += box(x, 14, 66, 22, lab)
for x in xs[:3]:
    b += arrow(x + 66, 25, x + 74, 25)
b += text(150, 9, "&gt; 2/3", "t s") + text(224, 9, "&gt; 2/3", "t s")
b += f'<path d="M187,37 C187,64 39,64 39,38" class="l d"/>' + text(113, 70, "timeout: next round", "t s")
for x, n in ((6, 42), (160, 43)):
    b += group(x, 80, 134, 100, f"Block {n}")
    b += box(x + 10, 96, 114, 18, "Prev block hash") + box(x + 10, 118, 114, 18, "State root")
    b += box(x + 10, 140, 114, 18, "Check-ins, votes, proofs")
    b += text(x + 67, 173, "signed by 3 of 4", "t s")
b += arrow(140, 105, 168, 105)
save("fig3-consensus.svg", 300, 186, b)

# ---- Figure 4: what people see
b = ""
for x, top, lab in ((8, True, "0–4 s"), (92, False, "4–8 s")):
    b += f'<rect x="{x}" y="6" width="74" height="132" rx="9" class="b"/>'
    b += f'<rect x="{x + 5}" y="16" width="64" height="112" rx="2" fill="#f2f2f2" stroke="#bbb"/>'
    mx, my = (x + 8, 22) if top else (x + 22, 100)
    b += f'<rect x="{mx}" y="{my}" width="44" height="22" rx="2" fill="#fff" stroke="#000"/>'
    b += f'<text x="{mx + 22}" y="{my + 9}" class="t" style="font-size:7.5px;font-weight:bold">Hilbertx</text>'
    b += f'<text x="{mx + 22}" y="{my + 18}" class="t" style="font-size:6px">#13</text>'
    b += text(x + 37, 150, lab, "t s")
cx = 186
b += box(cx, 6, 108, 20, "[ Upload ]  [ Cancel ]")
for i, s in enumerate(("1/3 Downloading", "2/3 Checking in", "3/3 Room #13 is yours", "Archived: video #13")):
    b += f'<rect x="{cx}" y="{32 + i * 22}" width="108" height="18" rx="6" class="b"/>'
    b += text(cx + 6, 44 + i * 22, s, "s")
b += f'<rect x="{cx + 70}" y="124" width="38" height="18" rx="6" class="b f"/>' + text(cx + 89, 136, "13", "t")
b += arrow(cx + 70, 133, cx + 50, 133) + text(cx + 2, 136, "room #13", "s")
b += text(cx + 54, 158, "type a number to watch", "t s")
save("fig4-visual.svg", 300, 164, b)
print("figures written")
