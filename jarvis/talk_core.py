"""PC konuşma çekirdeği: the smallest text conversation loop from the PC window.

One step: clock -> one log read -> held keys -> PC items -> keyed "in:pc:<id>"
line -> brain asked once (only when "reply:<id>" is absent) -> clock -> keyed
reply line -> ack -> view model. The core sees only the records of jarvis.talk_boundary
and does no shape checks of its own. Every port call first spends one unit of
the step budget; the last unit is kept for the view. A restart is a new Core:
its first read rebuilds the state.
"""

from jarvis.talk_boundary import (
    ABSENT, EXISTS, FAILED_TEXT, OK, REFUSED_TEXT, UNKNOWN, LogLine, Refused,
)

NO_BUDGET = Refused("budget")
_ZEROS = str.maketrans("123456789", "000000000")  # a YYYY-MM-DD day reads "0000-00-00"; other numerals stay


class _Inline:
    """The lock of the single-worker path: nothing runs beside the step."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def start(ports, config, lane=None, lock=None, cap=None):
    """A Core, or the Refused config value as it came."""
    return config if config.refused else Core(ports, config, lane, lock, cap)


class Core:
    """TURNLANE1: with lane=None one step takes, logs and asks inline (the rollback path).

    With a lane callable, step() only takes and logs and hands each unanswered in key to
    lane(key) once; the lane thread calls turn(key) under self.lock, the one writer lock: it is
    released only around brain.ask, so every log write and every state change stays serial.
    """

    def __init__(self, ports, config, lane=None, lock=None, cap=None):
        self.p, self.cfg = ports, config
        self.cap = cap  # POLISHB-TURNLANE1RB2 F3: most keys handed at once; past it items wait in the inbox
        self.lines, self.held, self.left, self.now = {}, set(), 0, 0
        self.pending = {}  # reply key -> answer line not yet in the log (in-process only)
        self.lane, self.handed = lane, {}  # in key -> (stored, end, handle) handed to the lane, not yet done
        self.fresh = 0  # TURNLANE1FIX F2: items the last take saw that were not already handed
        if lane is not None and lock is None:
            raise ValueError("a lane needs its lock")
        self.lock = _Inline() if lane is None else lock  # a threading.Lock from the caller with a lane

    def _call(self, fn, *args, need=2, **kw):
        """need: units this call and what must follow it in the step require."""
        if self.left < need:
            return NO_BUDGET
        self.left -= 1
        return fn(*args, **kw)

    def _write(self, line):
        """OK / EXISTS when the key holds a line, else something to retry."""
        got = self._call(self.p.log.append, line)
        if got is OK:
            self.lines[line.key] = line
            return OK
        if got is not EXISTS and got is not UNKNOWN:
            return got
        found = self._lookup(line.key)
        if found is NO_BUDGET and got is UNKNOWN:
            self.held.add(line.key)  # unknown = hold, even when its get is not afforded
        return found

    def _lookup(self, key):
        got = self._call(self.p.log.get, key)
        if got is UNKNOWN:
            self.held.add(key)
        elif got is not ABSENT and got is not NO_BUDGET:
            self.lines[key] = got
            self.held.discard(key)
            return EXISTS
        return got

    def step(self):
        """One bounded pass; returns the view model it published."""
        with self.lock:
            return self._step()

    def turn(self, key):
        """TURNLANE1: the lane's half of _item for one handed key; the caller holds self.lock.

        True when the turn ends with its reply line (TURNLANE1FIX F1).
        """
        got = self.handed.get(key)
        if got is None:
            return False
        stored, end, _handle = got
        self.left = self.cfg.budget
        try:
            if end not in self.lines:
                self._answer(stored, end)
            if end in self.lines:
                self._call(self.p.inbox.ack, self.handed[key][2])  # the newest take's handle (F3)
            return end in self.lines
        finally:
            del self.handed[key]  # not answered: a later step hands it again (pending / held rules, no re-ask)

    def _step(self):
        self.left = self.cfg.budget
        tick = self._call(self.p.clock.now)
        read = UNKNOWN if tick is UNKNOWN or tick is NO_BUDGET else self._call(self.p.log.read)
        if read is not UNKNOWN and read is not NO_BUDGET:
            self.now = tick.now
            for line in read:
                self.lines.setdefault(line.key, line)
            for key in sorted(self.held):
                if key in self.lines:
                    self.held.discard(key)
                elif self._lookup(key) is ABSENT:
                    self.held.discard(key)
            self.fresh = 0
            # TURNLANE1FIX F3: handed items stay in the inbox until acked; room past them for max_pc new ones
            room = self.cfg.max_pc + sum(1 for _ in self.handed)  # a count of own keys, not a record shape check
            items = self._call(self.p.inbox.take, room)
            if items is not UNKNOWN and items is not NO_BUDGET:
                for item in items:
                    key = "in:pc:" + item.item_id
                    if key in self.handed:
                        self.handed[key] = (*self.handed[key][:2], item.handle)  # a take renews the handles
                    elif self.fresh < self.cfg.max_pc:
                        self.fresh += 1
                        self._item(item)
        self.pending = {k: v for k, v in self.pending.items() if k not in self.lines}
        model = self.model()
        self._call(self.p.view.publish, model, need=1)
        return model

    def _item(self, item):
        key = "in:pc:" + item.item_id
        if key in self.held:
            return
        if key not in self.lines:
            if item.refused:
                line = LogLine(key, "refused", REFUSED_TEXT, self.now)
            else:
                line = LogLine(key, item.kind, item.text, self.now)
            if self._write(line) is not OK and key not in self.lines:
                return
        stored = self.lines[key]
        end = key if stored.kind == "refused" else "reply:" + item.item_id
        if end not in self.lines and self.lane is not None:
            full = self.cap is not None and sum(1 for _ in self.handed) >= self.cap  # logged, unacked: a later take hands it
            if key not in self.handed and not full:  # K114: one turn per input; the lane answers and acks it
                self.handed[key] = (stored, end, item.handle)
                self.lane(key)
            return
        if end not in self.lines:
            self._answer(stored, end)
        if end in self.lines:
            self._call(self.p.inbox.ack, item.handle)

    def _answer(self, stored, rkey):
        if rkey in self.held or self._lookup(rkey) is not ABSENT:
            return
        if rkey in self.pending:  # asked before, the write did not land: retry it, never re-ask
            self._write(self.pending[rkey])
            return
        question = stored.text
        if stored.kind == "retry":
            target = self.lines.get("in:pc:" + stored.text)
            failed = self.lines.get("reply:" + stored.text)
            if target is None or target.kind != "text" or failed is None or failed.kind != "failed":
                self._write(LogLine(rkey, "refused", REFUSED_TEXT, self.now))
                return
            question = target.text
        # K44: the entry is this turn's view Row.entry_id ("in:pc:<id>"); it only rides to the brain runtime.
        entry = stored.key  # TGMEDIAINDEX1: a phone turn's photo is bound to this same key
        # ask + clock + reply append + its get + ack + view: within one Core an answer is never dropped
        if self.lane is None:
            got = self._call(self.p.brain.ask, question, need=6, entry=entry)
        elif self.left < 6:
            got = NO_BUDGET
        else:
            left = self.left - 1
            self.lock.release()  # TURNLANE1: the worker keeps stepping while the brain thinks
            try:
                got = self.p.brain.ask(question, entry=entry)
            finally:
                self.lock.acquire()
                self.left = left  # the worker's steps reset the shared budget meanwhile
        if got is NO_BUDGET:
            return
        # E1TURNCLOCK1: reply.time - in.time is the ask's duration; the ask's need=6 affords this call.
        # The boundary clock never runs backwards (else UNKNOWN), so a bad read keeps the step tick.
        tick = self._call(self.p.clock.now, need=5)
        when = self.now if tick is UNKNOWN else tick.now
        if got is UNKNOWN or got.refused:
            line = LogLine(rkey, "failed", FAILED_TEXT, when)
        else:
            line = LogLine(rkey, "reply", got.text, when)
        self.pending[rkey] = line  # released by step() once the key holds a line; EXISTS: stored one wins
        self._write(line)

    def model(self):
        """Plain mappings: one turn per in line, oldest first.

        DAYSHOW1: a "reply:daysum-<day>" line (the screened text the phone sent) is one system turn of its own;
        kind "refused" is the only shape the window draws as a single system row. Other reply keys draw nothing.
        """
        turns = []
        for line in sorted(self.lines.values(), key=lambda x: (x.time, x.key)):
            if line.key.startswith("reply:daysum-"):  # only the reply the day tick writes: kind reply, YYYY-MM-DD
                if line.kind == "reply" and line.key[13:].translate(_ZEROS) == "0000-00-00":
                    turns.append({"id": line.key[6:], "kind": "refused", "text": line.text, "state": "refused",
                                  "reply": None})
            elif line.key.startswith("in:pc:"):
                ident = line.key[6:]
                end = self.lines.get(line.key if line.kind == "refused" else "reply:" + ident)
                turns.append({
                    "id": ident, "kind": line.kind, "text": line.text,
                    "state": "pending" if end is None else end.kind,
                    "reply": None if end is None else end.text,
                })
        return {"turns": turns, "held": sorted(self.held)}
