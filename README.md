<p align="center"><img src="assets/wordmark.png" width="340" alt="Hilbertx"></p>

<h3 align="center">A peer-to-peer short-video hotel. Every video gets its own room.</h3>

<p align="center">
<a href="https://samjahanirad.github.io/hilbertx/">Website</a> ·
<a href="docs/Hilbertx.pdf">Paper (1 page)</a> ·
<a href="https://t.me/Hilbert_temp123_bot">Try the bot</a> ·
<a href="https://t.me/HilbertxOfficial">@HilbertxOfficial</a>
</p>

---

Every short-video platform today belongs to one company: one server, one set of rules, one button that deletes your
video. **Hilbertx** is a short-video archive with no owner. You tap **Upload** in Telegram; your video checks into
*Hilbert's Hotel* and gets the next room number (#1, #2, #3 … never a gap), bound to its SHA-256 fingerprint.
Independent **housekeepers** keep copies and must keep proving they still hold them; **receptionists** check every copy
and agree on everything with Byzantine-fault-tolerant consensus. Type a room number and the video comes back from any
housekeeper, and its hash proves it is the original.

<p align="center"><img src="docs/img/fig1-journey.svg" width="760" alt="One video's journey: guest, room, housekeepers, receptionists"></p>

## How it works

| | Who | Does | Gets |
|---|---|---|---|
| 🧳 | **Guest** | checks a video in: SHA-256 + Merkle root + description, signed with their own key | the next room number |
| 🧹 | **Housekeeper** | downloads rooms, keeps a copy, answers a storage challenge every epoch | **keys**: 10 per accepted archive, 1 per proof |
| 🛎 | **Receptionist** | downloads every copy, checks hash, Merkle root, format, description; votes; runs consensus | 1 key per vote |
| 🏨 | **Hotel** | the network: every node keeps the same chain and computes the same state | — |

Keys buy a *stay* (use beyond the free check-ins) or move between accounts.

<table><tr>
<td width="50%"><img src="docs/img/fig2-proof.svg" alt="Proof of storage"><br><b>Proof of storage.</b> Each epoch the latest block hash picks one 1 KiB chunk of every archive; the housekeeper reveals it with its Merkle path, a few KB anyone can check against the room's root. Two misses and the copy counts as lost.</td>
<td width="50%"><img src="docs/img/fig3-consensus.svg" alt="Consensus"><br><b>Consensus.</b> Tendermint rounds (propose, prevote, precommit). A block signed by more than 2/3 is final at once; n ≥ 3f + 1 receptionists survive f that crash or lie. Double-signing is caught and slashed automatically.</td>
</tr></table>

<p align="center"><img src="docs/img/fig4-visual.svg" width="420" alt="What people see"><br>
<i>What people see: two buttons, three steps, and a 9:16 video whose mark (wordmark, @HilbertxOfficial, room number) jumps corners every 4 s.</i></p>

The maths is the Bitcoin toolbox: SHA-256, RFC 9162 Merkle trees, Ed25519 signatures, nonces and a network id against
replay, hashcash proof-of-work against spam, plus BFT consensus and a state root in every block. Full specification
and **honest limits**: [HOTEL.md](HOTEL.md).

## Seed it (like a torrent, but on Telegram)

Hold the network with your own Telegram bot and a private channel. Telegram keeps the videos in
your channel, so your computer keeps none, and nothing needs to be opened on your router.

| Step by step |
|---|
| 1. In Telegram open @BotFather, send `/newbot`, copy the token |
| 2. `pip install git+https://github.com/samjahanirad/hilbertx` |
| 3. `hilbertx seed --join <address>` and paste the token (send `/seed` to the bot for the current address) |
| 4. Make a **private channel** and add your bot as admin: that channel is your shelf |
| 5. Your bot copies rooms that have fewer than 3 copies into your channel → **+10 keys** each |
| 6. Every epoch the hotel asks for one random piece; your bot reads it from your channel → **+1 key** |
| 7. Post gone or bot offline → no keys, and the room moves to another seeder |
| 8. People upload in the bot (📤 Upload) and watch in the bot (▶️ Watch) or in the public Feed channel |

`hilbertx status` shows your keys and shelf. The seeder only makes outgoing connections: it pulls its messages
from the hub, and the hub relays file requests to it. On the chain a seeder's copy is `tg://<seeder>/<sha>`, so
nothing depends on the hub's address. The live hotel is reached through a free Cloudflare tunnel whose address
changes when the hotel restarts; the bot's `/seed` always shows the current one.

## Run it

Python 3.10+ and ffmpeg.

```bash
pip install -r requirements.txt
python tests/hotel_test.py        # 58 checks: maths, rules, crashes, network splits, a lying receptionist
python tests/hotel_tg_test.py     # 32 checks: the Telegram desk on a fake Telegram, real HTTP between hubs
python tests/hotel_seed_test.py   # 30 checks: Telegram-channel shelves, a seeder behind a router, the Feed
python hotel_demo.py              # a whole simulated hotel in seconds + Excel views of it
```

Run a real hotel (receptionists + a Telegram front desk in one process; other computers join through `peers`,
seeders through `"tunnel": true` in run.json, which starts a free Cloudflare quick tunnel if `cloudflared` is installed):

```bash
python hotel_node.py init --dir hotelnet/main --token-file <bot token file> --archive <channel id> --operator <your id>
python hotel_node.py run  --dir hotelnet/main
```

`hotelnet/` holds private keys: never commit or share it.

## Status

Early and **not audited**. The live hotel currently runs on one computer, so it is not yet decentralised: that happens
as more people run receptionists and housekeepers. Want to run one? Open an issue or write to @HilbertxOfficial.
Payment (TON) for stays is planned, not built.

| Path | What |
|---|---|
| `hotel/` | Hilbert's Hotel: crypto, Merkle, transactions, state machine, Tendermint, node, agents, HTTP hub, Telegram desk, `hilbertx seed` |
| `hilbert/`, `hilbert.py` | v1: the Proof-of-Authority bot network ([docs/v1-bot.md](docs/v1-bot.md)); its watermarking is reused |
| `docs/` | the paper, its figures (`docs/img/make_figures.py`) and the website |
| `tests/` | offline test suites and the fake Telegram |

## License

MIT, see [LICENSE](LICENSE). `assets/Poppins-Bold.ttf` is under the SIL Open Font License.
