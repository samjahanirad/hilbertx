# Hilbertx v1: the Proof-of-Authority bot network

The first version of Hilbertx (December 2026): a small group of certified Telegram bots take turns writing one
signed, hash-chained ledger. It still works and its tests still pass (`python tests/sim.py`), but the project moved
on to **Hilbert's Hotel** (`hotel/`, see [HOTEL.md](../HOTEL.md)), which needs no owner key.

## How it works

| Piece | What it is |
|---|---|
| **Genesis key** (`keys/genesis.key`) | The network owner's master key. Signs the first ledger entry and every bot certificate. Keep it offline. |
| **Node** | One bot + its own key + a genesis-signed certificate (`node_id`, `@bot`, key, `rank`). |
| **Ledger** (`nodes/<id>/ledger.jsonl` + `Hilbert_Ledger.xlsx`) | Blockchain-style: each entry has `prev` (hash of the entry before), its own `hash` and a signature. Change one cell → verification fails. |
| **Archive channel** (private) | The shared bus all nodes are admins of: watermarked videos, every ledger entry (`HLB1 …`), relayed submissions, heartbeats, pinned Excel snapshots. |
| **Scratch chat** (one per node) | Bots can't read channel history, so a node reads message N by forwarding it into its scratch chat and deleting the copy. |
| **Official channel** (public, @HilbertxOfficial) | Only guides people to the Hilbertx bots and advertises the ecosystem; pinned verification post (official bot list + genesis fingerprint). Its name is in every watermark. |

**Consensus = Proof of Authority (PoA)** (like VeChain): no mining (PoW) and no locked coins (PoS); only bots with a genesis-signed certificate may write. Possible later: stake TON to run a node (PoS-style), once payments exist.

**Who writes:** the lowest-rank node whose heartbeat is younger than 3 min. Others relay
submissions to it through the archive channel and deliver the result back to their own users.
If the writer is silent > 3 min, the next rank becomes writer automatically; when the first comes
back, it catches up and leads again. If two writers ever collide, the lower rank wins and the other
entries go to `orphans.jsonl` + an operator alert.

**Ledger entry (media):** `index, video_id, code, sha256 (original), sha256_wm (watermarked),
size, duration, archive_msg, file_unique_id, submitter (pseudonymous HMAC), caption, ts, prev,
hash, signer, sig`. The `code` (e.g. `PWKY6MP`) is derived from the SHA-256, so anyone with the
file can recompute it.

**Bot commands:** send a video · `/get 12` / `/get CODE` · `/feed` (◀ 🎲 ▶ buttons) · `/random` ·
`/check` (is this video genuine?) · `/verify` · `/prove <word>` · `/join` (coming soon) ·
`/stats` · operators: `/ledger`, document + caption `/addnode`.

## Set up (one time)

1. **Pick the channel username** (e.g. `@HilbertxArchive` if free). Create a public channel with it,
   photo = `assets/avatar.png`.
2. **Create the network** (once, ever):
   ```powershell
   python hilbert.py init --channel @YourChannel
   ```
   Back up `keys/genesis.key` offline (USB). Losing it = no new bots ever; leaking it = anyone can certify bots.
3. **Create bots** in @BotFather (main bot + at least one backup). For each:
   ```powershell
   python hilbert.py new-node --id alpha --bot @YourMainBot --rank 0
   ```
   (`--id beta --rank 1` for the backup.) Put each token in `nodes/<id>/token.txt`.
4. **Create a private Archive channel** and add every bot as admin (post, edit, delete, pin).
   For each bot also create a private **scratch channel** with only that bot as admin.
5. Post "hi" in each channel, then `hilbert.py chat-ids --node alpha` → copy the ids into
   `nodes/<id>/config.json` (`archive_chat_id`, `scratch_chat_id`) and your Telegram user id into `operators`.
6. `hilbert.py channel-post` → `channel/03-verify.md` (pin it in the official channel).
7. **Run** each node (each can be on a different computer):
   ```powershell
   python hilbert.py run --node alpha
   ```

**Adding a bot later:** `new-node --id gamma --bot @X --rank 2 --later`, send `nodes/gamma/cert.json`
to the writer bot with caption `/addnode`, then run it — it loads the pinned Excel snapshot and syncs.
**Removing a bot:** `hilbert.py revoke --id gamma`, send the json with caption `/addnode`.

## The two Excel files (in `Database/`; set `excel_dir` to move them)

| File | Shows |
|---|---|
| `Hilbertx_Ledger.xlsx` | **The database**: every entry that was added (genesis, bots, videos with ID, code, SHA-256, signatures). Only this one is verified and shared. |
| `Hilbertx_Submissions.xlsx` | **Every video sent to this bot and what happened**: `added` YES/NO + result (ADDED as #N, DUPLICATE of #N, TOO BIG, FAILED, SENT TO WRITER). Local log, not part of the ledger. |

Both are rewritten after every change; keep them closed in Excel/LibreOffice while the bot runs, or it writes them once they're closed.

## Limits / open points

- Cloud Bot API: max **20 MB** download per video. For up to 2 GB run a local `telegram-bot-api`
  server and set `api_base` in the config.
- Telegram's apps may re-compress videos; `/check` then still works for forwards (same `file_unique_id`), but not for re-encoded copies.
- If the private archive channel is banned, videos live on only in `mirror_chat_id` copies — give each node a mirror.
- Payment (TON / Gram) for membership: not built. `/join` says "coming soon".

## Files

`hilbert/crypto.py` keys + SHA-256 · `hilbert/ledger.py` chain, verify, Excel · `hilbert/media.py`
watermark (NVENC, falls back to x264) · `hilbert/tg.py` Bot API · `hilbert/node.py` the bot ·
`hilbert.py` CLI · `tests/sim.py` + `tests/fake_tg.py` offline network test · `channel/` posts ·
`assets/` logo, avatar, Poppins-Bold (OFL).

