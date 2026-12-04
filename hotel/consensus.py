"""BFT consensus between receptionists: Tendermint (Buchman, Kwon, Milosevic 2018,
"The latest gossip on BFT consensus", Algorithm 1), with voting power instead of head counts.

Why this and not Bitcoin's proof-of-work?  Proof-of-work makes everyone burn electricity and a
block is only "probably final" after several confirmations.  Tendermint-style BFT is what most
proof-of-stake chains use: with n receptionists it tolerates f faulty or malicious ones as long as
n >= 3f + 1 (4 receptionists survive 1 bad one, 7 survive 2), and a block with a commit
certificate (>2/3 signed precommits) is final at once: there are never two valid blocks at one
height unless more than 1/3 of the power signs conflicting votes - and those signatures are
themselves the evidence that gets them slashed (state.py, tx type "evidence").

Each height runs rounds.  In round r the proposer for (h, r) proposes a block, then everyone
prevotes, then precommits.  Locks (locked value/round) make sure that once >2/3 precommit a block
nobody can be convinced to commit a different one; timeouts make sure a dead proposer only
costs one round.
"""
from .crypto import H
from .state import block_id
from .tx import vote_bytes, vote_ok

ANY = object()


def proposer_for(validators, chain, h, r):
    """Deterministic, power-weighted choice of the proposer for height h, round r."""
    total = sum(validators.values())
    x = int.from_bytes(H(chain.encode(), b"|", str(h).encode(), b"|", str(r).encode()), "big") % total
    for pub in sorted(validators):
        x -= validators[pub]
        if x < 0:
            return pub
    raise AssertionError("unreachable")


class Tendermint:
    """One receptionist's consensus engine. The node supplies the hooks:

    validators() -> {pub: power} for the height being decided
    propose(h)   -> a new block for height h (or None)
    valid(block) -> bool, deterministic validity of a block for this height
    decide(block, commit)
    broadcast(msg)
    schedule(delay_seconds, fn)
    evidence(vote_a, vote_b)  - called when someone signs two conflicting messages
    """

    T_PROPOSE, T_PREVOTE, T_PRECOMMIT, T_DELTA, T_GOSSIP = 3.0, 1.0, 1.0, 0.5, 1.5

    def __init__(self, key, chain, hooks):
        self.key, self.chain, self.hk = key, chain, hooks
        self.h = 0
        self.future = {}
        self.stopped = False

    # ---------------------------------------------------------------- height / round
    def start(self, h):
        self.h, self.r, self.step = h, -1, None
        self.vals = dict(self.hk.validators())
        self.total = sum(self.vals.values())
        self.is_val = self.key.pub in self.vals
        self.locked, self.locked_r, self.valid_b, self.valid_r = None, -1, None, -1
        self.props, self.votes = {}, {"prevote": {}, "precommit": {}}
        self.fired, self.decided, self.mine = set(), False, []
        self.valid_cache = {}
        self._start_round(0)
        for m in self.future.pop(h, []):
            self._receive(m)
        for old in [x for x in self.future if x < h]:
            del self.future[old]
        self._process()
        self.hk.schedule(self.T_GOSSIP, lambda: self._gossip(h))

    def proposer(self, r):
        return proposer_for(self.vals, self.chain, self.h, r)

    def _start_round(self, r):
        self.r, self.step = r, "propose"
        if self.is_val and self.proposer(r) == self.key.pub:
            if self.valid_b is not None:
                self._send_proposal(self.valid_b, self.valid_r)
            else:
                b = self.hk.propose(self.h)
                if b is not None:
                    self._send_proposal(b, -1)
        h = self.h
        self.hk.schedule(self.T_PROPOSE + r * self.T_DELTA, lambda: self._timeout_propose(h, r))

    # ---------------------------------------------------------------- sending
    def _sign(self, kind, r, bid, vr=None):
        m = {"t": kind, "kind": kind, "h": self.h, "r": r, "id": bid, "pub": self.key.pub}
        if kind == "proposal":
            m["vr"] = vr
        m["sig"] = self.key.sign(vote_bytes(self.chain, kind, self.h, r, bid, vr))
        return m

    def _send_proposal(self, block, vr):
        m = self._sign("proposal", self.r, block_id(block), vr)
        m["block"] = block
        self._emit(m)

    def _vote(self, kind, bid):
        if self.is_val:
            self._emit(self._sign(kind, self.r, bid))

    def _emit(self, m):
        self.mine.append(m)
        self._add(m)
        self.hk.broadcast(m)

    def _gossip(self, h):
        """Re-send this height's own messages (and the current proposal) for lossy networks."""
        if self.stopped or h != self.h or self.decided:
            return
        for m in self.mine[-12:]:
            self.hk.broadcast(m)
        if self.r in self.props:
            self.hk.broadcast(self.props[self.r])
        self.hk.schedule(self.T_GOSSIP, lambda: self._gossip(h))

    # ---------------------------------------------------------------- receiving
    def on_message(self, m):
        if self.stopped or not isinstance(m, dict) or not isinstance(m.get("h"), int):
            return
        if m["h"] > self.h:
            box = self.future.setdefault(m["h"], [])
            if len(box) < 5000 and m["h"] <= self.h + 50:
                box.append(m)
            return
        if m["h"] == self.h and not self.decided:
            self._receive(m)
            self._process()

    def _receive(self, m):
        if m.get("t") not in ("proposal", "prevote", "precommit") or m.get("kind") != m.get("t"):
            return
        if m.get("pub") not in self.vals or not isinstance(m.get("r"), int) or m["r"] > self.r + 1000:
            return
        if not vote_ok(self.chain, m):
            return
        if m["t"] == "proposal":
            if m["pub"] != self.proposer(m["r"]) or not isinstance(m.get("block"), dict):
                return
            try:
                if block_id(m["block"]) != m["id"]:
                    return
            except Exception:
                return
        self._add(m)

    def _add(self, m):
        r = m["r"]
        if m["t"] == "proposal":
            old = self.props.get(r)
            if old is None:
                self.props[r] = m
            elif old["id"] != m["id"]:
                self.hk.evidence(_bare(old), _bare(m))
            return
        box = self.votes[m["t"]].setdefault(r, {})
        old = box.get(m["pub"])
        if old is None:
            box[m["pub"]] = m
        elif old["id"] != m["id"]:
            self.hk.evidence(_bare(old), _bare(m))

    # ---------------------------------------------------------------- the rules of Algorithm 1
    def _power(self, kind, r, bid=ANY):
        return sum(self.vals[p] for p, m in self.votes[kind].get(r, {}).items() if bid is ANY or m["id"] == bid)

    def _q(self, power):  # more than 2/3 of the power ("2f+1")
        return 3 * power > 2 * self.total

    def _valid(self, pm):
        bid = pm["id"]
        if bid not in self.valid_cache:
            try:
                self.valid_cache[bid] = bool(self.hk.valid(pm["block"]))
            except Exception:
                self.valid_cache[bid] = False
        return self.valid_cache[bid]

    def _process(self):
        while not self.stopped and not self.decided and self._rules():
            pass

    def _rules(self):
        r = self.r
        # line 49: >2/3 precommits for a proposed block in any round -> decide
        for rr, pm in sorted(self.props.items()):
            if self._q(self._power("precommit", rr, pm["id"])) and self._valid(pm):
                self._decide(pm, rr)
                return True
        # line 55: f+1 power is already in a higher round -> jump there
        later = {x for kind in self.votes for x in self.votes[kind] if x > r} | {x for x in self.props if x > r}
        for rr in sorted(later, reverse=True):
            who = set(self.votes["prevote"].get(rr, {})) | set(self.votes["precommit"].get(rr, {}))
            if rr in self.props:
                who.add(self.props[rr]["pub"])
            if 3 * sum(self.vals[p] for p in who) > self.total:
                self._start_round(rr)
                return True
        pm = self.props.get(r)
        # lines 22 and 28: prevote on the proposal
        if self.step == "propose" and pm:
            vr, bid = pm["vr"], pm["id"]
            if vr == -1:
                ok = self._valid(pm) and (self.locked_r == -1 or self.locked == bid)
            elif 0 <= vr < r and self._q(self._power("prevote", vr, bid)):
                ok = self._valid(pm) and (self.locked_r <= vr or self.locked == bid)
            else:
                ok = None
            if ok is not None:
                self._vote("prevote", bid if ok else None)
                self.step = "prevote"
                return True
        # line 34: >2/3 prevotes for anything -> start the prevote timer
        if self.step == "prevote" and ("tpv", r) not in self.fired and self._q(self._power("prevote", r)):
            self.fired.add(("tpv", r))
            h = self.h
            self.hk.schedule(self.T_PREVOTE + r * self.T_DELTA, lambda: self._timeout_prevote(h, r))
            return True
        # line 36: >2/3 prevotes for the proposal -> lock and precommit it
        if (pm and self.step in ("prevote", "precommit") and ("lock", r) not in self.fired
                and self._q(self._power("prevote", r, pm["id"])) and self._valid(pm)):
            self.fired.add(("lock", r))
            if self.step == "prevote":
                self.locked, self.locked_r = pm["id"], r
                self._vote("precommit", pm["id"])
                self.step = "precommit"
            self.valid_b, self.valid_r = pm["block"], r
            return True
        # line 44: >2/3 prevotes for nil -> precommit nil
        if self.step == "prevote" and self._q(self._power("prevote", r, None)):
            self._vote("precommit", None)
            self.step = "precommit"
            return True
        # line 47: >2/3 precommits for anything -> start the precommit timer
        if ("tpc", r) not in self.fired and self._q(self._power("precommit", r)):
            self.fired.add(("tpc", r))
            h = self.h
            self.hk.schedule(self.T_PRECOMMIT + r * self.T_DELTA, lambda: self._timeout_precommit(h, r))
            return True
        return False

    def _decide(self, pm, rr):
        self.decided = True
        sigs = {p: m["sig"] for p, m in self.votes["precommit"][rr].items() if m["id"] == pm["id"]}
        self.hk.decide(pm["block"], {"h": self.h, "r": rr, "id": pm["id"], "sigs": sigs})

    # ---------------------------------------------------------------- timeouts
    def _timeout_propose(self, h, r):
        if not self.stopped and (h, r) == (self.h, self.r) and self.step == "propose" and not self.decided:
            self._vote("prevote", None)
            self.step = "prevote"
            self._process()

    def _timeout_prevote(self, h, r):
        if not self.stopped and (h, r) == (self.h, self.r) and self.step == "prevote" and not self.decided:
            self._vote("precommit", None)
            self.step = "precommit"
            self._process()

    def _timeout_precommit(self, h, r):
        if not self.stopped and (h, r) == (self.h, self.r) and not self.decided:
            self._start_round(r + 1)
            self._process()


def _bare(m):
    return {k: m[k] for k in ("kind", "h", "r", "id", "pub", "sig", "vr") if k in m}


def verify_commit(chain, validators, block, commit):
    """A commit certificate is >2/3 of the power signing PRECOMMIT for this exact block."""
    try:
        bid = block_id(block)
        h, r = commit["h"], commit["r"]
        if commit["id"] != bid or h != block["header"]["height"] or not isinstance(r, int) or r < 0:
            return False
        power = 0
        for pub, sig in commit["sigs"].items():
            if pub in validators and vote_ok(chain, {"kind": "precommit", "h": h, "r": r, "id": bid,
                                                     "pub": pub, "sig": sig}):
                power += validators[pub]
        return 3 * power > 2 * sum(validators.values())
    except (KeyError, TypeError, AttributeError):
        return False
