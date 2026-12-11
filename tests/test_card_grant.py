"""WIRECARD1A: single-use grant core (pure; no files, no clock, no network)."""

import ast
import collections
import pathlib
import tracemalloc
import unittest
from types import MappingProxyType
from unittest import mock

from jarvis import card_grant as g
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE = ROOT / "jarvis" / "card_grant.py"
NEW_FILES = (MODULE, pathlib.Path(__file__).resolve(), ROOT / "scripts" / "test_durations.d" / "WIRECARD1A.json")

CARD = "card-" + "ab" * 16
CARD2 = "card-" + "cd" * 16
DIGEST = "1a" * 32
OTHER = "1a" * 31 + "1b"  # differs from DIGEST in the last char only
RB = bytes(range(16))
RB2 = bytes(range(1, 17))
NOW = 1000.0
EXP = 1600.0


def issued(book=g.EMPTY, card=CARD, rb=RB):
    return g.issue(card, DIGEST, "APPROVED", EXP, NOW, rb, book=book)


class _Str(str):
    pass


class _Dict(dict):
    pass


class TestIssue(unittest.TestCase):
    def test_issue_happy(self):
        r = issued()
        self.assertIs(type(r), g.Issued)
        self.assertEqual(r.grant.grant_id, "grant-" + RB.hex())
        self.assertEqual(r.grant.expires_at, EXP)  # grant expiry is the card's expiry
        self.assertEqual(r.grant.state, g.ISSUED)
        self.assertEqual(r.record, {"event": "issued", "grant_id": r.grant.grant_id,
                                    "card_id": CARD, "digest": DIGEST, "expires_at": EXP})
        self.assertEqual(g.EMPTY.grants, {})  # input book untouched
        self.assertTrue(g.can_retry(r.book, r.grant.grant_id))

    def test_mutated_record_never_reaches_the_book(self):
        r, pristine = issued(), issued()
        r.record.update(digest=OTHER, expires_at=1.0, card_id=CARD2, state="x")
        self.assertEqual(r.book, pristine.book)
        self.assertEqual(r.book.grants, {pristine.grant.grant_id: g.Grant(
            "grant-" + RB.hex(), CARD, DIGEST, EXP, g.ISSUED)})
        self.assertEqual(g.rebuild([pristine.record]), r.book)

    def test_issue_refusals(self):
        b = issued().book
        rows = [
            ("not_approved", dict(status="PENDING")),
            ("not_approved", dict(status="approved")),
            ("not_approved", dict(status="REJECTED")),
            ("not_approved", dict(status="EXPIRED")),
            ("expired", dict(now=EXP)),
            ("expired", dict(now=EXP + 1)),
            ("expiry_too_far", dict(expires_at=NOW + g.MAX_TTL_SECONDS + 1)),
            ("already_issued", dict(book=b, random_bytes=RB2)),
            ("already_issued", dict(book=b)),  # same random bytes too: the card decides, not the id collision
            ("grant_id_taken", dict(book=b, card_id=CARD2)),
            ("malformed", dict(card_id="card-" + "AB" * 16)),
            ("malformed", dict(card_id="card-" + "ab" * 15)),
            ("malformed", dict(card_id=_Str(CARD))),
            ("malformed", dict(card_id="card-" + "ab" * 15 + "aé")),
            ("malformed", dict(digest=DIGEST.upper())),
            ("malformed", dict(digest=DIGEST[:-1])),
            ("malformed", dict(digest=DIGEST + "1")),
            ("malformed", dict(digest=_Str(DIGEST))),
            ("malformed", dict(status=None)),
            ("malformed", dict(random_bytes=bytes(15))),
            ("malformed", dict(random_bytes=bytes(65))),
            ("malformed", dict(random_bytes=bytearray(16))),
            ("malformed", dict(random_bytes=RB.hex())),
            ("malformed", dict(book={})),
            ("malformed", dict(book=g.Book(MappingProxyType({"x": "junk"})))),
            ("malformed", dict(book=g.Book({}))),
        ]
        base = dict(card_id=CARD, digest=DIGEST, status="APPROVED", expires_at=EXP, now=NOW,
                    random_bytes=RB, book=g.EMPTY)
        for reason, change in rows:
            with self.subTest(reason=reason, change=repr(change)[:80]):
                kw = {**base, **change}
                book = kw.pop("book")
                self.assertEqual(g.issue(**kw, book=book), g.Refused(reason))

    def test_reissue_after_settle_refused(self):
        r = issued()
        c = g.consume(r.grant.grant_id, DIGEST, NOW + 1, book=r.book)
        s = g.settle(r.grant.grant_id, True, book=c.book)
        self.assertEqual(issued(s.book, rb=RB2), g.Refused("already_issued"))

    def test_ttl_edge_and_int_times(self):
        self.assertIs(type(g.issue(CARD, DIGEST, "APPROVED", NOW + g.MAX_TTL_SECONDS, NOW, RB, book=g.EMPTY)),
                      g.Issued)
        r = g.issue(CARD, DIGEST, "APPROVED", 1600, 1000, RB, book=g.EMPTY)
        self.assertIs(type(r.grant.expires_at), float)
        self.assertIs(type(g.issue(CARD, DIGEST, "APPROVED", 1.0, 0, bytes(64), book=g.EMPTY)), g.Issued)


class TestConsume(unittest.TestCase):
    def test_consume_happy_then_no_retry(self):
        r = issued()
        c = g.consume(r.grant.grant_id, DIGEST, NOW + 1, book=r.book)
        self.assertIs(type(c), g.Consumed)
        self.assertEqual(c.grant.state, g.CONSUMED)
        self.assertEqual(c.record, {"event": "consumed", "grant_id": r.grant.grant_id, "digest": DIGEST,
                                    "at": NOW + 1})
        self.assertEqual(r.book.grants[r.grant.grant_id].state, g.ISSUED)  # old book untouched
        self.assertFalse(g.can_retry(c.book, r.grant.grant_id))

    def test_consume_refusals(self):
        r = issued()
        gid = r.grant.grant_id
        used = g.consume(gid, DIGEST, NOW + 1, book=r.book).book
        rows = [
            ("action_changed", gid, OTHER, NOW + 1, r.book),  # only the digest differs
            ("already_consumed", gid, DIGEST, NOW + 2, used),  # matching digest, before expiry
            ("expired", gid, DIGEST, EXP, r.book),
            ("expired", gid, DIGEST, EXP + 5, r.book),
            ("unknown_grant", "grant-" + RB2.hex(), DIGEST, NOW + 1, r.book),
            ("malformed", gid.upper(), DIGEST, NOW + 1, r.book),
            ("malformed", "grant-" + "ab" * 15, DIGEST, NOW + 1, r.book),
            ("malformed", "grant-" + "ab" * 65, DIGEST, NOW + 1, r.book),
            ("malformed", "grant-" + "ab" * 16 + "a", DIGEST, NOW + 1, r.book),
            ("malformed", _Str(gid), DIGEST, NOW + 1, r.book),
            ("malformed", gid, DIGEST.upper(), NOW + 1, r.book),
            ("malformed", gid, DIGEST[:-1] + "é", NOW + 1, r.book),
            ("malformed", gid, _Str(DIGEST), NOW + 1, r.book),
            ("malformed", gid, DIGEST, True, r.book),
            ("malformed", gid, DIGEST, NOW + 1, None),
        ]
        for reason, grant_id, digest, now, book in rows:
            with self.subTest(reason=reason, grant_id=repr(grant_id)[:40], digest=repr(digest)[:40]):
                self.assertEqual(g.consume(grant_id, digest, now, book=book), g.Refused(reason))

    def test_two_grants_independent(self):
        a = issued()
        b = issued(a.book, card=CARD2, rb=RB2)
        c = g.consume(b.grant.grant_id, DIGEST, NOW + 1, book=b.book)
        self.assertTrue(g.can_retry(c.book, a.grant.grant_id))
        self.assertFalse(g.can_retry(c.book, b.grant.grant_id))


class TestSettle(unittest.TestCase):
    def setUp(self):
        r = issued()
        self.gid = r.grant.grant_id
        self.issued_book = r.book
        self.used = g.consume(self.gid, DIGEST, NOW + 1, book=r.book).book

    def test_settle_transitions(self):
        for ok, state in ((True, g.DONE), (False, g.UNKNOWN_OUTCOME)):
            with self.subTest(ok=ok):
                s = g.settle(self.gid, ok, book=self.used)
                self.assertIs(type(s), g.Settled)
                self.assertEqual(s.grant.state, state)
                self.assertEqual(s.record, {"event": "settled", "grant_id": self.gid, "outcome": state})
                self.assertFalse(g.can_retry(s.book, self.gid))
                self.assertEqual(g.settle(self.gid, ok, book=s.book), g.Refused("already_settled"))

    def test_missing_settle_stays_consumed(self):
        self.assertEqual(self.used.grants[self.gid].state, g.CONSUMED)
        self.assertFalse(g.can_retry(self.used, self.gid))

    def test_settle_refusals(self):
        rows = [
            ("not_consumed", self.gid, True, self.issued_book),
            ("unknown_grant", "grant-" + RB2.hex(), True, self.used),
            ("malformed", self.gid, 1, self.used),
            ("malformed", self.gid, None, self.used),
            ("malformed", self.gid, "true", self.used),
            ("malformed", 7, True, self.used),
            ("malformed", self.gid, True, "book"),
        ]
        for reason, gid, ok, book in rows:
            with self.subTest(reason=reason, ok=repr(ok)):
                self.assertEqual(g.settle(gid, ok, book=book), g.Refused(reason))

    def test_can_retry_hostile(self):
        for book, gid in ((None, self.gid), (self.issued_book, None), (self.issued_book, _Str(self.gid)),
                          (self.issued_book, "grant-" + RB2.hex())):
            with self.subTest(gid=repr(gid)[:40]):
                self.assertFalse(g.can_retry(book, gid))


class TestRebuild(unittest.TestCase):
    def chain(self):
        r = issued()
        c = g.consume(r.grant.grant_id, DIGEST, NOW + 1, book=r.book)
        s = g.settle(r.grant.grant_id, False, book=c.book)
        r2 = issued(s.book, card=CARD2, rb=RB2)
        return [r.record, c.record, s.record, r2.record], r2.book

    def test_rebuild_equals_live(self):
        records, live = self.chain()
        self.assertEqual(g.rebuild(records), live)
        self.assertEqual(g.rebuild(tuple(records)), live)
        self.assertEqual(g.rebuild([]), g.EMPTY)

    def test_rebuild_round_trip_per_end_state(self):
        r = issued()
        gid = r.grant.grant_id
        c = g.consume(gid, DIGEST, NOW + 1, book=r.book)
        ends = [(g.ISSUED, [r], True), (g.CONSUMED, [r, c], False)]
        for ok, state in ((True, g.DONE), (False, g.UNKNOWN_OUTCOME)):
            ends.append((state, [r, c, g.settle(gid, ok, book=c.book)], False))
        for state, steps, retry in ends:
            with self.subTest(state=state):
                book = g.rebuild([step.record for step in steps])
                self.assertEqual(book, steps[-1].book)
                self.assertEqual(book.grants[gid].state, state)
                self.assertIs(g.can_retry(book, gid), retry)
                self.assertEqual(issued(book, rb=RB2), g.Refused("already_issued"))

    def test_rebuild_is_linear(self):
        # No timing: one freeze for the whole log, and a full log (a scan or copy per record would never finish).
        records = [{"event": "issued", "grant_id": f"grant-{i:032x}", "card_id": f"card-{i:032x}",
                    "digest": DIGEST, "expires_at": EXP} for i in range(g.MAX_RECORDS)]
        with mock.patch.object(g, "MappingProxyType", wraps=MappingProxyType) as freeze:
            book = g.rebuild(records)
        self.assertEqual(freeze.call_count, 1)
        self.assertEqual(len(book.grants), g.MAX_RECORDS)

    def test_rebuild_uses_one_snapshot(self):
        record = issued().record
        real = g._text

        def drop(value, pattern):
            record.pop("digest", None)  # another thread changes the record after its shape check
            return real(value, pattern)

        with mock.patch.object(g, "_text", drop):
            self.assertEqual(g.rebuild([record]), issued().book)
        records = [issued().record]
        real_apply = g._apply

        def grow(*args):
            if len(records) < 5:
                records.append("junk")  # another thread appends after the cap check
            return real_apply(*args)

        with mock.patch.object(g, "_apply", grow):
            self.assertEqual(g.rebuild(records), issued().book)

    def test_oversized_input_is_not_copied(self):
        huge = {**issued().record, **{f"k{i}": i for i in range(200_000)}}
        for name, recs in (("log", [None] * (20 * g.MAX_RECORDS)), ("record", [huge])):
            with self.subTest(name=name):
                tracemalloc.start()
                self.addCleanup(tracemalloc.stop)
                res = g.rebuild(recs)
                peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
                self.assertEqual(res, g.Refused("malformed"))
                self.assertLess(peak, 2_000_000)  # a full copy is 5 MB or more

    def test_replayed_consume_refuses(self):
        records, _ = self.chain()
        self.assertEqual(g.rebuild(records[:2] + [records[1]]), g.Refused("already_consumed"))
        self.assertEqual(g.rebuild(records + [records[1]]), g.Refused("already_consumed"))

    def test_rebuild_refusals(self):
        records, _ = self.chain()
        r, c, s, r2 = records
        dup_card = {**r2, "card_id": CARD}
        rows = [
            ("already_issued", [r, r]),
            ("grant_id_taken", [r, {**r, "card_id": CARD2}]),
            ("already_issued", [r, dup_card]),
            ("unknown_grant", [c, r]),
            ("unknown_grant", [s]),
            ("not_consumed", [r, s]),
            ("already_settled", [r, c, s, s]),
            ("action_changed", [r, {**c, "digest": OTHER}]),
            ("expired", [r, {**c, "at": EXP}]),
            ("malformed", [r, {**c, "extra": 1}]),
            ("malformed", [{k: v for k, v in r.items() if k != "digest"}]),
            ("malformed", [{**r, "event": "deleted"}]),
            ("malformed", [{**r, 1: "x"}]),
            ("malformed", [{**r, "expires_at": float("nan")}]),
            ("malformed", [{**r, "expires_at": True}]),
            ("malformed", [{**r, "expires_at": 0.0}]),  # live never issues a grant that expires at 0
            ("malformed", [{**r, "expires_at": -0.0}]),
            ("malformed", [{**r, "expires_at": 0}]),
            ("malformed", [_Dict(r)]),
            ("malformed", [{_Str(k): v for k, v in r.items()}]),
            ("malformed", [{**r, "expires_at": 10**400}]),
            ("malformed", [r, c, {**s, "outcome": "consumed"}]),
            ("malformed", [r, c, {**s, "outcome": ["done"]}]),
            ("malformed", [{**r, "grant_id": "grant-é" * 20}]),
            ("malformed", [list(r.items())]),
            ("malformed", "records"),
            ("malformed", None),
            ("malformed", [r] * (g.MAX_RECORDS + 1)),
        ]
        for reason, recs in rows:
            with self.subTest(reason=reason, recs=repr(recs)[:80]):
                self.assertEqual(g.rebuild(recs), g.Refused(reason))

    def test_records_are_ascii_and_closed(self):
        records, _ = self.chain()
        for rec in records:
            self.assertTrue(repr(rec).isascii())
            self.assertEqual(set(rec), g._KEYS[rec["event"]])


class TestHostile(unittest.TestCase):
    """Every argument is untrusted: no public function raises, nothing hostile issues or consumes."""

    def test_hostile_text_everywhere(self):
        r = issued()

        def check(v):
            self.assertEqual(g.issue(v, DIGEST, "APPROVED", EXP, NOW, RB, book=g.EMPTY), g.Refused("malformed"))
            self.assertEqual(g.issue(CARD, v, "APPROVED", EXP, NOW, RB, book=g.EMPTY), g.Refused("malformed"))
            self.assertEqual(g.issue(CARD, DIGEST, v, EXP, NOW, RB, book=g.EMPTY), g.Refused("not_approved"))
            self.assertEqual(g.consume(v, DIGEST, NOW, book=r.book), g.Refused("malformed"))
            self.assertEqual(g.consume(r.grant.grant_id, v, NOW, book=r.book), g.Refused("malformed"))
            self.assertEqual(g.settle(v, True, book=r.book), g.Refused("malformed"))
            self.assertFalse(g.can_retry(r.book, v))
            self.assertIs(type(g.rebuild([{**r.record, "card_id": v}])), g.Refused)

        each(self, HOSTILE_TEXT, check)

    def test_hostile_numbers_everywhere(self):
        r = issued()
        numbers = [v for v in HOSTILE_NUMBERS if not (type(v) is float and v == 0.0)]  # -0.0 is a valid zero

        def check(v):
            for res in (g.issue(CARD, DIGEST, "APPROVED", v, NOW, RB, book=g.EMPTY),
                        g.issue(CARD, DIGEST, "APPROVED", EXP, v, RB, book=g.EMPTY),
                        g.issue(CARD, DIGEST, "APPROVED", EXP, NOW, v, book=g.EMPTY),
                        g.issue(CARD, DIGEST, "APPROVED", EXP, NOW, RB, book=v),
                        g.consume(r.grant.grant_id, DIGEST, v, book=r.book),
                        g.consume(v, DIGEST, NOW, book=r.book),
                        g.settle(r.grant.grant_id, v if type(v) is not bool else int(v), book=r.book),
                        g.rebuild(v),
                        g.rebuild([{**r.record, "expires_at": v}])):
                self.assertEqual(res, g.Refused("malformed"))
            self.assertFalse(g.can_retry(v, r.grant.grant_id))

        each(self, numbers, check)

    def test_bounds_and_negative_zero(self):
        for bad in (-1, -1.0, g.MAX_TIME * 2, 2**53 + 1, float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                self.assertEqual(g.consume(issued().grant.grant_id, DIGEST, bad, book=issued().book),
                                 g.Refused("malformed"))
        self.assertIs(type(g.issue(CARD, DIGEST, "APPROVED", EXP, -0.0, RB, book=g.EMPTY)), g.Issued)

    def test_forged_book_entries(self):
        gid = "grant-" + RB.hex()
        good = issued().grant
        forged = [
            {gid: "junk"},
            {"grant-" + RB2.hex(): good},
            {gid: g.Grant(gid, 1, DIGEST, EXP, g.ISSUED)},
            {gid: g.Grant(gid, CARD, None, EXP, g.ISSUED)},
            {gid: g.Grant(gid, CARD, DIGEST, 1600, g.ISSUED)},
            {gid: g.Grant(gid, CARD, DIGEST, float("nan"), g.ISSUED)},
            {gid: g.Grant(gid, CARD, DIGEST, EXP, "open")},
            {1: good},
            {"x": g.Grant("x", CARD, DIGEST, EXP, g.ISSUED)},
            {gid: g.Grant(_Str(gid), CARD, DIGEST, EXP, g.ISSUED)},
            {gid: g.Grant(gid, CARD, DIGEST, EXP, _Str(g.ISSUED))},
            {gid: g.Grant(gid, CARD, DIGEST, 0.0, g.ISSUED)},
            {gid: good, "grant-" + RB2.hex(): g.Grant("grant-" + RB2.hex(), CARD, DIGEST, EXP, g.ISSUED)},
            range(1), range(0), "ab", "", b"ab", bytearray(2), memoryview(b"ab"),  # a proxy wraps these too
            collections.OrderedDict({gid: good}), collections.UserDict({gid: good}),
        ]
        for grants in forged:
            with self.subTest(grants=repr(grants)[:80]):
                book = g.Book(MappingProxyType(grants))
                for res in (issued(book, card=CARD2, rb=bytes(17)), g.consume(gid, DIGEST, NOW, book=book),
                            g.settle(gid, True, book=book)):
                    self.assertEqual(res, g.Refused("malformed"))
                self.assertIs(g.can_retry(book, gid), False)

    def test_caller_dict_behind_the_proxy(self):
        r = issued()
        gid = r.grant.grant_id
        mine = {gid: r.grant}
        c = g.consume(gid, DIGEST, NOW + 1, book=g.Book(MappingProxyType(mine)))
        self.assertEqual(mine, {gid: r.grant})  # the input is not written
        mine.clear()  # and clearing it later does not reach the returned book
        self.assertEqual(c.book.grants, {gid: c.grant})
        mine[gid] = r.grant
        real = g._text

        def grow(value, pattern):
            mine[len(mine)] = "junk"  # another thread writes while the book is being checked
            return real(value, pattern)

        with mock.patch.object(g, "_text", grow):
            self.assertIs(g.can_retry(g.Book(MappingProxyType(mine)), gid), True)


class TestGuards(unittest.TestCase):
    def test_name_guard(self):
        banned = ("talk" + "_card", "brain" + "_fs")
        for path in NEW_FILES:
            text = path.read_text(encoding="utf-8")
            for word in banned:
                with self.subTest(path=path.name, word=word):
                    self.assertNotIn(word, text)

    def test_no_conveyor_key_or_approval_file(self):
        text = MODULE.read_text(encoding="utf-8")
        for word in ("key" + "1", "appro" + "vals"):
            with self.subTest(word=word):
                self.assertNotIn(word, text)

    def test_module_is_pure(self):
        tree = ast.parse(MODULE.read_text(encoding="utf-8"))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add(node.module)
        self.assertEqual(imports, {"hmac", "re", "dataclasses", "types"})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertFalse(names & {"open", "eval", "exec", "__import__", "print"})

    def test_book_is_immutable(self):
        r = issued()
        with self.assertRaises(TypeError):
            r.book.grants["x"] = 1
        with self.assertRaises(AttributeError):
            r.book.grants = {}


if __name__ == "__main__":
    unittest.main()
