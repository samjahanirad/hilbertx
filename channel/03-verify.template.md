🔐 Official Hilbertx network — pinned verification

Authority nodes (the only official Hilbertx bots, in turn order):
{BOTS}

Network fingerprint (genesis key): {GENESIS_FP}
Genesis hash: {GENESIS_HASH}

How to be sure a bot is real:
1. Send it /verify. Its "Genesis key" and "Genesis hash" must match exactly what is written above.
2. Its username must be in the list above. Copy-cat bots can copy the name "Hilbertx", but not the username and not the keys.
3. Want proof with math? Send /prove <any word>. The bot signs your word with its private key; anyone can check it with the open-source tool (hilbert.py check-proof).

Archive channels and mirrors: any copy of the chain (the Excel ledger) can be checked with `hilbert.py verify Hilbert_Ledger.xlsx --genesis <hash above>`. One changed cell and it fails.

Only {CHANNEL} publishes this list. Bots and copies that are not listed here are not Hilbertx.
