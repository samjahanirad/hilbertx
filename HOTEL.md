# Hilbert's Hotel — the decentralised back-end of Hilbertx

Protocol `hilbertx-hotel/1`. Code: `hotel/`. Tests: `tests/hotel_test.py`. Demo: `hotel_demo.py`.

Hilbert's paradox: a hotel with infinitely many rooms always has room for one more guest.
Hilbertx works the same way: every video that checks in gets the next room number (#1, #2,
#3 … never a gap), and no single owner can close the hotel.

## Who is who

| Role | Who | What they do | What they get |
|---|---|---|---|
| **Guest** | anyone | checks a video in (SHA-256 + Merkle root + description) → gets the next room number; watches any room | 3 free check-ins, more with a *stay* |
| **Housekeeper** | anyone running the agent | automatically downloads new rooms, keeps a copy, publishes where it can be fetched, answers storage challenges | **keys**: 10 per accepted archive, 1 per storage proof |
| **Receptionist** | validator (needs a key in the receptionist set) | inspects every archive (download → SHA-256 → Merkle root → video format → description) and votes; runs the BFT consensus that orders all blocks | 1 key per vote |
| **Hotel** | the network | all nodes keep the same chain of blocks and compute the same state | — |

**Keys** are what housekeeping earns. A guest spends them on a **stay** (1 key = 100 blocks of
network access beyond the free tier) or sends them to someone else. They can later be bridged to
TON; nothing in the hotel depends on that.

## The maths (the "Bitcoin tricks")

1. **SHA-256 fingerprints.** A room stores the video's SHA-256. Change one bit of the video and the
   fingerprint changes completely, so anyone can check they got the original from any housekeeper.
2. **Merkle trees (RFC 9162).** The video is cut into 1 KiB chunks and hashed into a tree; the root
   is stored in the room. Leaves and inner nodes use different prefixes (0x00 / 0x01) so a leaf can
   never pretend to be a node (a weakness of Bitcoin's original tree). One chunk plus ~log₂(n)
   sibling hashes proves that chunk belongs to the video — a few KB instead of the whole file.
3. **Proof of storage.** Every epoch (default 20 blocks) the hash of the last block becomes a random
   seed. Each archive must reveal chunk `SHA-256(seed | claim) mod chunks` with its Merkle path.
   The seed did not exist before, so the answer can't be prepared without keeping the file.
   Missing 2 epochs in a row → the archive is marked *lost* and earns nothing more.
4. **Ed25519 signatures** on every transaction and vote. Account address = `hx` + base32(SHA-256(public key)).
5. **Nonces + chain id.** Every account's transactions are numbered 1, 2, 3 …, and carry the network
   id, so a transaction can't be replayed, reordered, or copied to another network.
6. **Hashcash proof-of-work** (the anti-spam idea Bitcoin mining came from). Every transaction needs
   a nonce so `SHA-256(tx|nonce)` starts with N zero bits (8 bits normally, 14 for a check-in), so
   flooding the hotel costs real CPU.
7. **BFT consensus (Tendermint).** Receptionists agree on blocks in rounds: propose → prevote →
   precommit. A block is final once more than 2/3 of receptionist power signs a precommit for it
   (the *commit certificate*). With n receptionists the hotel survives f faulty or lying ones when
   n ≥ 3f + 1 (4 survive 1, 7 survive 2). There is never a fork unless more than 1/3 sign two
   conflicting things, and those two signatures are themselves the **evidence** that gets the liar
   removed and half their keys burned (slashing).
8. **State root.** After every block each node hashes its entire state; the next block header carries
   that hash, and receptionists sign it. Any node that computed anything differently is detected at once.

## Flow of one video

```
Guest      checkin {sha256, merkle root, size, format, description, source}   -> room #N (waiting)
Housekeeper  downloads source, checks SHA-256 + root, keeps copy
           archive {room N, location, description}                          -> claim N-1 (pending)
Receptionists  download location, check size / SHA-256 / Merkle root / video format / description
           attest {claim, valid, reason}   ... >2/3 valid -> accepted, housekeeper +10 keys
                                           ... >=1/3 invalid -> rejected
Every epoch  housekeeper proof {claim, chunk, path} -> +1 key   (no proof 2x -> lost)
Guest      watch N -> fetch from any accepted location, SHA-256 must match
```

Up to 3 housekeepers hold each room. A guest can't archive their own room. A rejected
housekeeper may retry a room up to 3 times.

## Transactions

`checkin`, `archive`, `attest`, `proof`, `stay`, `transfer`, `govern` (add/re-weight/remove a
receptionist; needs >2/3 of current power), `evidence` (two conflicting signed votes → slash).

## Description rules (same on every node)

10–280 characters, at least 2 real words, no hidden/control or text-direction characters, not only
links, not repetitive, no spaces at the start or end.

## What was tested (`tests/hotel_test.py`, 58 checks, ~5 s)

Merkle proofs for every leaf of trees 1–40; tampered transactions/keys/networks/PoW refused; the whole
guest → housekeeper → receptionist flow with 5% message loss; a cheating housekeeper rejected with
reasons; storage proofs; a lost copy detected; forged storage proof refused; keys → stay → more
check-ins; 20% message loss; 1 of 4 receptionists crashed; 2 of 4 crashed (stops safely, no fork) and
recovery; a 2|2 network split (no fork) and healing; 7 receptionists with 2 down; a double-signing
receptionist caught and removed automatically; restart from disk with every commit re-verified; a
tampered chain file refused; forged commits refused; a 5th receptionist added by vote; bit-identical
runs from the same seed.

## Telegram front desk and running it for real

People never see the machinery. The bot (`hotel/desk.py`) shows two glass buttons, 📤 Upload and
▶️ Watch (Latest / Random, then ◀ ▶ under every video to browse rooms), and understands a typed room number:

1. Upload → `⏳ 1/3 Downloading` → the desk computes SHA-256 + Merkle root and keeps the original on its shelf.
2. No (valid) caption → `✍️ Write a short description` until it passes the rules.
3. `⏳ 2/3 Checking in` → a check-in signed with **the user's own hotel key** (one Ed25519 key per
   Telegram user, kept by the desk under a salted hash; the Telegram id is never stored in clear).
4. `🛎 3/3 Room #N is yours` → housekeepers archive, receptionists accept → `✅ Archived in room #N`
   and the video comes back watermarked with #N (the rendition is posted once to the desk's archive
   channel and copied from there for every later viewer).
5. Typing `12` or `#12` sends room #12. `/keys` shows keys, free check-ins left and stay.

Nodes talk over **HTTP** (`hotel/hub.py`): Telegram bots cannot read each other's posts and cannot
open channels they are not members of (tested live), so Telegram is the place for people and
videos, while receptionists and housekeepers gossip blocks and votes directly, as in other
blockchains. One computer can host several nodes; other computers join by listing each other in
`peers`. Housekeepers serve their copies at `GET /file/<sha256>`, which is the archive location
receptionists check. A quiet hotel makes no empty blocks (`idle_gap`, default 60 s).

```
python hotel_node.py init --dir hotelnet/main --token-file <bot token file> --archive <channel id> --operator <your id>
python hotel_node.py run  --dir hotelnet/main          # Excel views refresh in Database/Hotel every 30 s
```

Tests: `tests/hotel_tg_test.py` (32 checks: the whole chat flow on a fake Telegram, two hubs over
real HTTP, init/export).

## Seeders: a bot and a channel (`hilbertx seed`)

A housekeeper's shelf does not have to be a disk. `TelegramShelf` (`hotel/agents.py`) keeps every
video as one document post in a Telegram channel (exact bytes, so the SHA-256 still matches) and
keeps only a small index locally (sha → message id, file id, size). To answer a storage challenge
it downloads the file for a moment, reads the one chunk, and deletes it again. Bots may download at
most 20 MB, so a Telegram shelf only takes rooms up to 20 MB.

`hilbertx seed --join <hub URL>` (`hotel/seed.py`, installed by `pip install`):

1. asks for a bot token (@BotFather → /newbot) and waits until the bot is made admin of a channel
   where it may post (the `my_chat_member` update): that channel is the shelf;
2. makes a seeder key, fetches the hotel's genesis from `GET /genesis`;
3. runs a node + a housekeeper whose shelf is the channel. It never listens: it posts to the hub
   (`POST /hx`) and long-polls its mailbox (`POST /pull`, named by a client id + secret). Its
   archive location is `<hub>/relay/<client>/<sha>`: the hub asks the seeder for the file and the
   seeder uploads it (`POST /give/<rid>`), so receptionists can check it like any other copy.
   On the chain the location is `tg://<seeder>/<sha>` ("in that seeder's Telegram channel"): every
   node resolves it through a hub it is connected to (`agents.RELAY_BASES`), so the chain never holds
   a hub address that can change. `GET /file/<sha>` on a hub also falls back to a connected seeder
   that holds the room, and seeders copy new rooms from `<hub>/file/<sha>` when the original source
   is not reachable from the internet. At most 8 relays run at once.

**Public address.** `"tunnel": true` in run.json makes `hotel_node.py run` start a free Cloudflare
quick tunnel (`cloudflared tunnel --url http://127.0.0.1:7700`): no account, no router change, a random
`*.trycloudflare.com` address that is new at every start. The bot's `/seed` shows the current address
with the four steps; a seeder that hears nothing for a minute says where to get the new one.

The public hub relays messages from a seeder to the other seeders and to its peers, and from peers
to its seeders (never peer to peer, so nothing loops). The front desk itself can use the archive
channel as its shelf (`"store_in_telegram": true` in run.json): then the laptop that runs the bot
keeps no videos either; `hotel_node.py run` moves an old disk shelf into the channel and deletes a
local file only after it came back from Telegram with the same SHA-256.

**Feed channel.** An operator sends `/feed @SomeChannel` to the bot (bot = admin there). Every
archived room is then posted to that public channel, one per block, with a button that opens the
bot on that room (`t.me/<bot>?start=r12`). Watching in the Feed costs nobody anything: Telegram
serves it.

Tests: `tests/hotel_seed_test.py` (30 checks: the channel shelf, first-run setup, a seeder that
only pulls from a real HTTP hub, archives into its own channel, earns keys for proofs read from
Telegram, keeps no video on disk; the Feed and its deep link).

## Honest limits (read before publishing)

* **Not audited.** Built for clarity, tested in a simulator. Have it reviewed before real value moves.
* **Receptionists are permissioned.** Joining needs a vote of >2/3 of current receptionists (like
  early proof-of-stake networks). Open staking can come later with TON.
* **Proof of storage ≠ proof of replication.** A housekeeper could answer challenges by fetching the
  chunk from another housekeeper on demand. Receptionists re-download each archive when it is claimed;
  more frequent random audits would make that harder.
* **Sybil farming.** Someone could check in junk videos from one account and archive them from another
  to earn keys. Check-in proof-of-work and the free-tier limit slow this down; real defence needs
  stake or fees (later, TON).
* **Clock.** Block times come from the proposer and must be within 30 s of each receptionist's clock.
* **State size.** The whole state is hashed every block (simple and safe; fine for thousands of rooms,
  a Merkle-ised state is the upgrade path).
* **Custodial user keys.** The desk holds its users' keys (like an exchange wallet). A user can't
  yet take their key elsewhere; export/import is a later step.
* **HTTP is open.** Everything that arrives is signature-checked, but there is no rate limiting per
  sender yet; put the hub behind a firewall or tunnel and only open it to known peers.
* **Telegram shelves depend on Telegram.** A channel shelf is only as safe as that bot and channel;
  the hotel's answer is many seeders with their own bots and channels (3 copies per room), plus
  disk housekeepers. Bots can only download files up to 20 MB (a self-hosted Bot API server lifts that).
* **Quick tunnels change address.** After a restart seeders need the new address (`/seed`); a fixed
  address needs a Cloudflare account and a domain (named tunnel), or a server with a public IP.
* **The relay hub sees seeder traffic.** Seeders behind routers go through a public hub; it can delay
  or drop their messages (never forge them: everything is signed). Several public hubs are the fix.
* **One computer today.** With all 4 receptionists on one laptop the hotel works but is not yet
  decentralised; it becomes so as other people run receptionists and housekeepers.

## Files

| File | What |
|---|---|
| `hotel/crypto.py` | SHA-256, Ed25519 keys, addresses, canonical JSON, hashcash |
| `hotel/merkle.py` | RFC 9162 Merkle trees, file chunk proofs |
| `hotel/tx.py` | transaction format, checks, signed votes |
| `hotel/state.py` | the hotel rules (deterministic state machine), blocks |
| `hotel/consensus.py` | Tendermint BFT, commit certificates |
| `hotel/node.py` | node: chain, mempool, sync/catch-up, persistence (`blocks.jsonl`), wallet |
| `hotel/agents.py` | Guest, Housekeeper, Receptionist automation; fetch + storage |
| `hotel/sim.py` | network simulator (delay, loss, crashes, splits, attacks) |
| `hotel/excel.py` | plain Excel views (read-only copies, the chain is the truth) |
| `hotel/hub.py` | real clock + HTTP transport between computers + file server |
| `hotel/desk.py` | the Telegram front desk (buttons, check-in, watching by room number) |
| `hotel_node.py` | init / run / export a real hotel |
