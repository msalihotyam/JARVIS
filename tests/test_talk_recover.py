"""TALKRECOVER1: restart recovery from the log alone (pure, fail closed)."""

import ast
import copy
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path

from jarvis import talk_recover as tr
from tests import adversarial as adv

SOURCE = Path(__file__).resolve().parents[1] / "jarvis" / "talk_recover.py"
NOW = 1_800_000_000.0  # 08:00 UTC; frozen, the wall clock is never read
KW = {"threshold": 600, "window": 50}


def entry(id_, who="salih", kind="text", reply_to=None, **extra):
    return {"id": id_, "who": who, "kind": kind, "reply_to": reply_to, "text": "x", **extra}


def dlv(entry_id, view, state):
    return {"entry_id": entry_id, "view": view, "state": state}


def run(entries, deliveries=(), now=NOW, last_alive=NOW - 60, **kw):
    return tr.recover(list(entries), list(deliveries), now, last_alive, **{**KW, **kw})


class RaisingMapping(Mapping):
    def __init__(self, exc):
        self.exc = exc

    def __getitem__(self, key):
        raise self.exc

    def __iter__(self):
        raise self.exc

    def __len__(self):
        return 1

    def get(self, key, default=None):
        raise self.exc


class AcceptanceTests(unittest.TestCase):
    def test_1_unanswered_oldest_first_pending_deliveries_and_downtime(self):
        log = [entry(1), entry(2, "jarvis", reply_to=1), entry(3), entry(4, "system"), entry(5)]
        deliveries = [
            dlv(2, "telegram", "pending"), dlv(2, "telegram", "sent"),  # later record wins
            dlv(2, "ui", "pending"), dlv(2, "desk", "failed"), dlv(4, "ui", "unknown"),
        ]
        got = run(log, deliveries)
        self.assertIsInstance(got, tr.Recovery)
        self.assertEqual(got.brain_queue, (3, 5))
        self.assertEqual(got.pending_deliveries, ((2, "ui", "pending"), (4, "ui", "unknown")))
        self.assertEqual(got.downtime, 60.0)
        self.assertEqual((got.duplicates, got.orphans), ((), ()))

    def test_2_note_only_over_threshold(self):
        got = run([entry(1)], last_alive=NOW - 3600)
        self.assertEqual(got.note, "07:00'den beri kapalıydım")
        got = run([entry(1)], last_alive=NOW - 3600, hhmm=lambda s: "21:15")
        self.assertEqual(got.note, "21:15'den beri kapalıydım")
        for gap in (0, 599, 600):
            got = run([entry(1)], last_alive=NOW - gap)
            self.assertIsNone(got.note, gap)
            self.assertEqual(got.downtime, float(gap))

    def test_2_bad_clock_formatter_refused(self):
        self.assertEqual(run([], last_alive=0, hhmm=lambda s: "7:0").code, "bad_clock")
        self.assertEqual(run([], last_alive=0, hhmm=lambda s: 1 / 0).code, "bad_input")

    def test_3_replied_entry_never_requeued_even_if_delivery_failed(self):
        for state in ("failed", "gave_up", "pending", "unknown"):
            got = run([entry(1), entry(2, "jarvis", reply_to=1)], [dlv(2, "telegram", state)])
            self.assertEqual(got.brain_queue, (), state)

    def test_4_window_bounds_scan_and_counts_older(self):
        log = [entry(1), entry(2), entry(3, "jarvis", reply_to=2), entry(4), entry(5)]
        got = run(log, [dlv(3, "ui", "pending"), dlv(1, "ui", "unknown")], window=2)
        self.assertEqual(got.brain_queue, (4, 5))
        self.assertEqual(got.older_unanswered, 1)
        self.assertEqual(got.pending_deliveries, ())
        self.assertEqual(got.older_undelivered, 2)

    def test_5_deterministic_and_input_untouched(self):
        log = [entry(1), entry(2, "jarvis", reply_to=1), entry(3, "jarvis", reply_to=1), entry(4)]
        deliveries = [dlv(2, "ui", "pending"), dlv(4, "ui", "unknown")]
        before = copy.deepcopy((log, deliveries))
        first = run(log, deliveries, last_alive=NOW - 7200)
        self.assertEqual(first, run(log, deliveries, last_alive=NOW - 7200))
        self.assertEqual((log, deliveries), before)


class NegativeTests(unittest.TestCase):
    def test_1_last_alive_missing_future_or_nan_is_unknown(self):
        def check(value):
            got = run([entry(1)], last_alive=value)
            self.assertEqual(got.downtime, tr.UNKNOWN)
            self.assertIsNone(got.note)

        hostile = [v for v in adv.HOSTILE_NUMBERS if not (type(v) is float and v == 0)]
        adv.each(self, hostile + [NOW + 1], check)
        got = run([entry(1)], last_alive=-0.0)  # finite: real downtime, never negative
        self.assertEqual(got.downtime, NOW)

    def test_2_second_reply_is_duplicate_and_not_delivered(self):
        log = [entry(1), entry(2, "jarvis", reply_to=1), entry(3, "jarvis", reply_to=1)]
        got = run(log, [dlv(2, "telegram", "sent"), dlv(3, "telegram", "pending")])
        self.assertEqual(got.duplicates, (3,))
        self.assertEqual(got.pending_deliveries, ())
        self.assertEqual(got.brain_queue, ())

    def test_3_reply_to_missing_entry_is_orphan(self):
        log = [entry(1), entry(2, "jarvis", reply_to=99), entry(3, "jarvis", reply_to=4), entry(4)]
        got = run(log, [dlv(2, "ui", "pending")])
        self.assertEqual(got.orphans, (2, 3))
        self.assertEqual(got.brain_queue, (1, 4))
        self.assertEqual(got.pending_deliveries, ())

    def test_4_approval_tap_and_superseded_never_queued(self):
        log = [entry(1, kind="approval_tap"), entry(2, superseded=True), entry(3)]
        got = run(log)
        self.assertEqual(got.brain_queue, (3,))
        self.assertEqual(run(log, window=1).older_unanswered, 0)

    def test_5_ids_out_of_order_or_duplicated_refused(self):
        for ids in ((2, 1), (1, 1), (-1,)):
            self.assertEqual(run([entry(i) for i in ids]).code, "bad_id_order", ids)
        hostile = [v for v in adv.HOSTILE_NUMBERS if type(v) is not int]
        adv.each(self, hostile, lambda v: self.assertEqual(run([entry(v)]).code, "bad_id_order"))

    def test_hostile_now_threshold_window_refused(self):
        hostile = [v for v in adv.HOSTILE_NUMBERS if not (type(v) is float and v == 0)]
        adv.each(self, hostile, lambda v: self.assertEqual(run([], now=v).code, "bad_now"))
        for value in (-1, float("nan"), True, "1", None):
            self.assertEqual(run([], threshold=value).code, "bad_threshold")
        for value in (0, 1.0, True, None):
            self.assertEqual(run([], window=value).code, "bad_window")

    def test_hostile_text_fields(self):
        def check(text):
            self.assertEqual(run([entry(1, who=text)]).code, "bad_entry")
            got = run([entry(1, kind=text)], [dlv(1, text, "pending")])
            self.assertEqual(got.pending_deliveries, ((1, text, "pending"),))
            self.assertEqual(run([entry(1)], [dlv(1, "ui", text)]).code, "bad_delivery")

        adv.each(self, adv.HOSTILE_TEXT, check)

    def test_bad_shapes_refused(self):
        for value in (None, "x", {"id": 1}, 5):
            self.assertEqual(tr.recover(value, [], NOW, NOW, **KW).code, "bad_entries")
            self.assertEqual(tr.recover([], value, NOW, NOW, **KW).code, "bad_deliveries")
        self.assertEqual(run([entry(1)], [dlv(7, "ui", "pending")]).code, "unknown_delivery_entry")
        self.assertEqual(run([entry(1, superseded=1)]).code, "bad_entry")
        self.assertEqual(run([entry(1, reply_to="1")]).code, "bad_entry")


class NoEscapeTests(unittest.TestCase):
    def test_raising_and_deep_inputs_never_escape(self):
        deep = []
        for _ in range(5000):
            deep = [deep]
        for exc in (RecursionError(), ValueError(), TypeError()):
            self.assertEqual(run([RaisingMapping(exc)]).code, "bad_input")
            self.assertEqual(run([entry(1)], [RaisingMapping(exc)]).code, "bad_input")
        self.assertEqual(run(deep).code, "bad_entries")
        self.assertEqual(run([entry(1, text=adv.deep_json())]).brain_queue, (1,))


class PurityTests(unittest.TestCase):
    BANNED = {"os", "io", "pathlib", "socket", "urllib", "http", "subprocess", "requests",
              "shutil", "sqlite3", "importlib", "ctypes", "tempfile", "jarvis", "telegram"}

    def test_no_io_network_or_sibling_imports(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names = [node.module or ""]
            for name in names:
                self.assertNotIn(name.split(".")[0], self.BANNED, name)
                self.assertFalse(name.split(".")[-1].startswith(("talk_", "telegram_")), name)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"open", "__import__", "eval", "exec"})

    def test_refusal_texts_ascii_under_cp1252_strict(self):
        with adv.narrow_stdout():
            for code, text in tr.REFUSALS.items():
                self.assertTrue(code.isascii() and text.isascii() and text.isprintable(), code)
                refusal = tr._refuse(code)
                print(refusal.code, refusal.text)


class RefusedLike:
    """Stands in for the stop store's Refused(reason): anything but a set of ids."""

    def __init__(self, reason):
        self.reason = reason


class FakeStore:
    def __init__(self, result=frozenset(), corrupt=0, exc=None):
        self.result, self.corrupt, self.exc = result, corrupt, exc

    def load(self):
        if self.exc is not None:
            raise self.exc
        return self.result


def note(id_, turn):
    return entry(id_, "system", kind=tr.STOP_NOTE_KIND, reply_to=turn)


class StopAcceptanceTests(unittest.TestCase):
    """JOBRECOVER1: a stopped brain turn is closed, never re-queued."""

    def test_1_marked_turn_not_requeued(self):
        got = run([entry(1, job="r1"), entry(2, job="r2")], stops={"r1"})
        self.assertEqual(got.brain_queue, (2,))
        self.assertEqual(got.stop_notes, ((1, tr.STOP_NOTE),))
        self.assertEqual(tr.STOP_NOTE, "durduruldu")

    def test_2_one_note_and_second_startup_writes_none(self):
        log = [entry(1, job="r1")]
        first = run(log, stops={"r1"})
        self.assertEqual(first.stop_notes, ((1, tr.STOP_NOTE),))
        log.append(note(2, 1))  # the writer recorded the note
        for stops in ({"r1"}, frozenset(), tr.UNKNOWN, RefusedLike("io")):
            got = run(log, stops=stops)
            self.assertEqual((got.brain_queue, got.stop_notes), ((), ()), stops)

    def test_2_note_closes_only_an_earlier_existing_turn(self):
        log = [note(1, 3), entry(3, job="r1"), note(4, 99)]
        self.assertEqual(run(log, stops={"r1"}).stop_notes, ((3, tr.STOP_NOTE),))

    def test_3_unmarked_turns_recovered_as_before(self):
        log = [entry(1), entry(2, "jarvis", reply_to=1), entry(3, job="r3"), entry(4)]
        before = run(log)
        self.assertEqual(before.brain_queue, (3, 4))
        self.assertEqual(before.stop_notes, ())
        for stops in (frozenset(), {"other"}, frozenset({"r9"})):
            self.assertEqual(run(log, stops=stops), before, stops)
        self.assertEqual(run([entry(1)], stops=tr.UNKNOWN).brain_queue, (1,))  # no job: never stopped

    def test_3_answered_marked_turn_stays_answered(self):
        got = run([entry(1, job="r1"), entry(2, "jarvis", reply_to=1)], stops={"r1"})
        self.assertEqual((got.brain_queue, got.stop_notes), ((), ()))

    def test_out_of_window_marked_turn_only_counted(self):
        got = run([entry(1, job="r1"), entry(2)], stops={"r1"}, window=1)
        self.assertEqual((got.brain_queue, got.stop_notes, got.older_unanswered), ((2,), (), 1))


class StopInputContractTests(unittest.TestCase):
    """GİRDİ: the store's load() result (set or Refused); anything else fails closed."""

    def test_refused_or_non_set_is_unknown_note(self):
        def check(stops):
            got = run([entry(1, job="r1"), entry(2)], stops=stops)
            self.assertEqual(got.brain_queue, (2,))
            self.assertEqual(got.stop_notes, ((1, tr.STOP_UNKNOWN_NOTE),))

        bad = [RefusedLike("io"), RefusedLike("too large"), tr.UNKNOWN, None, ["r1"], ("r1",), {"r1": 1},
               {1}, {None}, {""}, {"x" * 65}]
        adv.each(self, bad + [{t} for t in adv.HOSTILE_TEXT if not tr._job_ok(t)], check)

    def test_read_stops_fails_closed(self):
        self.assertEqual(tr.read_stops(FakeStore({"r1"})), {"r1"})
        for store in (FakeStore({"r1"}, corrupt=1), FakeStore({"r1"}, corrupt="0"),
                      FakeStore({"r1"}, corrupt=None), FakeStore(exc=OSError()),
                      FakeStore(exc=RecursionError()), object()):
            self.assertEqual(tr.read_stops(store), tr.UNKNOWN, store)

    def test_real_mark_file_bytes(self):
        from jarvis import job_registry as jr

        with tempfile.TemporaryDirectory() as tmp:
            store = jr.FileStopMarkStore(tmp)
            path = Path(tmp) / jr.STOPS_FILE
            self.assertEqual(tr.read_stops(store), set())  # absent file: nothing stopped
            self.assertEqual(run([entry(1, job="r1")], stops=tr.read_stops(store)).brain_queue, (1,))
            self.assertIsNone(store.append("r1"))
            got = run([entry(1, job="r1")], stops=tr.read_stops(store))
            self.assertEqual(got.stop_notes, ((1, tr.STOP_NOTE),))
            for raw in (b'{"root":"r1"}\n{"root":"r', b'{"root":"r1"}\n\xff\xfe\n', b"garbage\n"):
                path.write_bytes(raw)
                got = run([entry(1, job="r1"), entry(2, job="r2")], stops=tr.read_stops(store))
                self.assertEqual(got.stop_notes, ((1, tr.STOP_UNKNOWN_NOTE), (2, tr.STOP_UNKNOWN_NOTE)), raw)
            path.unlink()
            path.mkdir()  # not a plain file -> Refused
            got = run([entry(1, job="r1")], stops=tr.read_stops(store))
            self.assertEqual(got.stop_notes, ((1, tr.STOP_UNKNOWN_NOTE),))

    def test_hostile_job_field_refused(self):
        bad = [v for v in adv.HOSTILE_TEXT if not tr._job_ok(v)] + ["", "x" * 65, "-a", 1, True, ["r1"]]
        adv.each(self, bad, lambda v: self.assertEqual(run([entry(1, job=v)]).code, "bad_entry"))
        self.assertEqual(run([entry(1, job="a" * 64)]).brain_queue, (1,))


class StopNegativeTests(unittest.TestCase):
    def test_1_broken_mark_file_is_not_unmarked(self):
        got = run([entry(1, job="r1")], stops=tr.read_stops(FakeStore(set(), corrupt=1)))
        self.assertEqual((got.brain_queue, got.stop_notes), ((), ((1, tr.STOP_UNKNOWN_NOTE),)))

    def test_2_no_half_answer_text_in_result(self):
        def check(text):
            got = run([entry(1, job="r1", text=text + "HALF-ANSWER-MARKER")], stops={"r1"})
            self.assertNotIn("HALF-ANSWER-MARKER", repr(got))
            self.assertEqual(got.stop_notes, ((1, tr.STOP_NOTE),))

        adv.each(self, adv.HOSTILE_TEXT, check)
        self.assertTrue(tr.STOP_NOTE.isascii() and tr.STOP_UNKNOWN_NOTE.isascii())

    def test_3_note_never_delivered_to_the_phone(self):
        log = [entry(1, job="r1"), note(2, 1), entry(3, "system")]
        deliveries = [dlv(2, "telegram", "pending"), dlv(2, "pc", "pending"), dlv(2, "ui", "unknown"),
                      dlv(3, "telegram", "pending")]
        got = run(log, deliveries, stops={"r1"})
        self.assertEqual(got.pending_deliveries, ((2, "pc", "pending"), (3, "telegram", "pending")))


class StopRestartSetupTests(unittest.TestCase):
    """GERÇEK KURULUM: service restarts twice; the windows see one note, the phone none."""

    def test_two_restarts(self):
        log = [entry(1, job="r1"), entry(2, job="r2")]
        first = run(log, stops={"r1"})
        self.assertEqual((first.brain_queue, first.stop_notes), ((2,), ((1, tr.STOP_NOTE),)))
        log += [note(3, 1), entry(4, "jarvis", reply_to=2)]
        deliveries = [dlv(3, "pc", "pending"), dlv(3, "telegram", "pending"), dlv(4, "telegram", "pending")]
        second = run(log, deliveries, stops={"r1"})
        self.assertEqual((second.brain_queue, second.stop_notes), ((), ()))
        self.assertEqual(second.pending_deliveries, ((3, "pc", "pending"), (4, "telegram", "pending")))


class CountedStore(FakeStore):
    """A store with load_counted(); load() raises so only the counted read can be used."""

    def __init__(self, counted, corrupt=0):
        super().__init__(corrupt=corrupt, exc=AssertionError("load() must not be used"))
        self.counted = counted

    def load_counted(self):
        if isinstance(self.counted, BaseException):
            raise self.counted
        return self.counted


class ReadStopsTogetherTests(unittest.TestCase):
    """JOBREGHARD1: read_stops takes marks and corruption from one read."""

    def real_store(self):
        from jarvis import job_registry as jr

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return jr.FileStopMarkStore(tmp.name), Path(tmp.name) / jr.STOPS_FILE

    def test_neg1_torn_record_then_append_is_unknown(self):
        store, path = self.real_store()
        path.write_bytes(b'{"root":"a"}')
        self.assertIsNone(store.append("b"))
        self.assertEqual(store.load(), {"b"})
        self.assertEqual(store.corrupt, 1)
        self.assertEqual(tr.read_stops(store), tr.UNKNOWN)
        got = run([entry(1, job="a"), entry(2, job="b")], stops=tr.read_stops(store))
        self.assertEqual(got.stop_notes, ((1, tr.STOP_UNKNOWN_NOTE), (2, tr.STOP_UNKNOWN_NOTE)))

    def test_neg2_read_stops_races_load_always_unknown(self):
        import threading

        store, path = self.real_store()
        path.write_bytes(b'{"root":"a"}\n{"ro')
        rounds, barrier = 200, threading.Barrier(2)
        results, errors = [], []

        def reader():
            try:
                for _ in range(rounds):
                    barrier.wait()
                    results.append(tr.read_stops(store))
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assert below
                errors.append(exc)
                barrier.abort()

        def loader():
            try:
                for _ in range(rounds):
                    barrier.wait()
                    store.load()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
                barrier.abort()

        threads = [threading.Thread(target=reader), threading.Thread(target=loader)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), rounds)
        self.assertTrue(all(result == tr.UNKNOWN for result in results))

    def test_neg3_store_without_load_counted_uses_load(self):
        self.assertFalse(hasattr(FakeStore, "load_counted"))
        self.assertEqual(tr.read_stops(FakeStore({"r1"})), {"r1"})
        self.assertEqual(tr.read_stops(FakeStore({"r1"}, corrupt=1)), tr.UNKNOWN)
        self.assertEqual(tr.read_stops(FakeStore(exc=OSError())), tr.UNKNOWN)

    def test_counted_result_wins_over_shared_counter(self):
        self.assertEqual(tr.read_stops(CountedStore(({"r1"}, 1), corrupt=0)), tr.UNKNOWN)
        self.assertEqual(tr.read_stops(CountedStore(({"r1"}, 0), corrupt=1)), {"r1"})

    def test_malformed_counted_result_is_unknown(self):
        def check(counted):
            self.assertEqual(tr.read_stops(CountedStore(counted)), tr.UNKNOWN)

        bad = [{"r1"}, ({"r1"},), ({"r1"}, 0, 0), None, RefusedLike("io"), [{"r1"}, 0], OSError(),
               RecursionError(), ({"r1"}, "0"), ({"r1"}, None), ({"r1"}, True)]
        bad += [({"r1"}, n) for n in adv.HOSTILE_NUMBERS if not (type(n) is int and n == 0)]
        adv.each(self, bad, check)


if __name__ == "__main__":
    unittest.main()
