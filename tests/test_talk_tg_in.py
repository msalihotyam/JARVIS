"""TALKTG1: Telegram text in over fake client, store and clock (no network, no real talk dir)."""

import ast
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from jarvis import talk_boundary as tb
from jarvis import talk_core as tc
from jarvis import talk_tg_in as tti
from jarvis import telegram_client as tg
from jarvis import telegram_offset as off
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each
from tests.test_talk_core import FakeBrain, FakeClock, FakeLog

ROOT = Path(__file__).resolve().parents[1]
CHAT = 4242
RESULTS = (tg.Ok, tg.Refused, tg.Failed)


def text(uid, body="selam", chat=CHAT, ctype="private", **extra):
    msg = {"message_id": uid, "date": 1700000000, "chat": {"id": chat, "type": ctype},
           "from": {"id": chat, "is_bot": False}, "text": body}
    msg.update(extra)
    return {"update_id": uid, "message": msg}


def media(uid, key, value):
    msg = {"message_id": uid, "date": 1700000000, "chat": {"id": CHAT, "type": "private"}, key: value}
    return {"update_id": uid, "message": msg}


def voice(uid):
    return media(uid, "voice", {"file_id": "f", "duration": 3})


class Client:
    def __init__(self, *answers, repeat=None):
        self.answers, self.repeat, self.calls = list(answers), repeat, []

    def call(self, method, body):
        if method not in tg.ALLOWED_METHODS:  # as the real client: nothing leaves
            return tg.Refused("method_not_allowed")
        self.calls.append((method, dict(body)))
        got = self.answers.pop(0) if self.answers else self.repeat
        if isinstance(got, BaseException):
            raise got
        return tg.Ok([]) if got is None else got


class Store:
    def __init__(self, state=None, fail=False):
        self.state, self.fail, self.loads, self.saves = state, fail, 0, []

    def load(self):
        self.loads += 1
        if self.fail == "load":
            raise OSError("disk")
        return self.state

    def save(self, state):
        self.saves.append(state)
        if self.fail is True:
            raise OSError("disk")
        self.state = state

    @property
    def offset(self):
        return 0 if self.state is None else off.load_state(self.state)


class Clock:
    def __init__(self):
        self.calls = 0

    def now(self):
        self.calls += 1
        return 1700000100


def inbox(*answers, repeat=None, store=None, enabled=True, results=RESULTS):
    client, store, clock = Client(*answers, repeat=repeat), store or Store(), Clock()
    return tti.TgInbox(client, store, CHAT, clock, enabled=enabled, results=results), client, store, clock


def batch(*updates):
    return tg.Ok(list(updates))


class TakeTest(unittest.TestCase):
    def test_allowed_text_becomes_one_item(self):
        box, client, store, _ = inbox(batch(text(5, "merhaba")))
        items = box.take(10)
        self.assertEqual(items, [{"id": "tg.5", "kind": "text", "text": "merhaba", "handle": 5}])
        self.assertIsInstance(items, list)
        self.assertTrue(tb.ID_RE.fullmatch(items[0]["id"]))
        self.assertEqual(client.calls, [("getUpdates", {"offset": 0, "limit": 10, "timeout": 0})])
        self.assertEqual(box.counts, {"text": 1})
        self.assertEqual(store.saves, [])  # the text is pending: nothing passes it

    def test_limit_is_clamped_to_the_api_range(self):
        box, client, _, _ = inbox()
        box.take(500)
        self.assertEqual(client.calls[0][1]["limit"], 100)
        for bad in (0, -1, True, "3", None, 2.0):
            self.assertEqual(box.take(bad), [])
        self.assertEqual(len(client.calls), 1)

    def test_other_updates_are_consumed_and_counted_by_kind(self):
        others = [
            voice(1), media(2, "photo", [{"file_id": "p", "width": 1, "height": 1}]),
            media(3, "document", {"file_id": "d"}),
            {"update_id": 4, "callback_query": {"id": "c", "data": "x", "message": text(4)["message"]}},
            {"update_id": 5, "edited_message": text(5)["message"]}, text(6, chat=777),
            {"update_id": 7, "poll": {}},
        ]
        box, _, store, _ = inbox(batch(*others))
        self.assertEqual(box.take(10), [])
        self.assertEqual(box.counts, {"voice": 1, "photo": 1, "document": 1, "button": 1, "edited": 1,
                                      "chat_not_allowed": 1, "invalid_update": 1})
        self.assertEqual(store.offset, 8)

    def test_same_update_again_gives_the_same_item(self):
        box, client, _, _ = inbox(repeat=batch(text(9, "tekrar")))
        first, second = box.take(4), box.take(4)
        self.assertEqual(first, second)
        self.assertEqual([c[1]["offset"] for c in client.calls], [0, 0])

    def test_counts_carry_no_message_text(self):
        secret = "gizli-metin-7781"
        box, _, _, _ = inbox(batch(text(1, secret), text(2, secret, chat=1), text(3, secret + "\u202e"),
                                   text(4, secret * 500)))
        box.take(10)
        self.assertNotIn("gizli", repr(box.counts))
        self.assertTrue(all(type(k) is str and k.isascii() and type(v) is int for k, v in box.counts.items()))


class OffsetTest(unittest.TestCase):
    def test_ack_stores_handle_plus_one_and_the_next_take_uses_it(self):
        box, client, store, _ = inbox(batch(text(7)))
        item = box.take(4)[0]
        self.assertTrue(box.ack(item["handle"]))
        self.assertEqual(store.offset, 8)
        box.take(4)
        self.assertEqual(client.calls[1][1]["offset"], 8)

    def test_voice_between_texts_passes_only_after_the_first_text(self):
        for order, offsets in (((3, 1), [None, 4]), ((1, 3), [3, 4])):
            with self.subTest(order=order):
                box, _, store, _ = inbox(batch(text(1, "bir"), voice(2), text(3, "uc")))
                self.assertEqual([i["handle"] for i in box.take(4)], [1, 3])
                self.assertEqual(store.saves, [])
                seen = []
                for handle in order:
                    box.ack(handle)
                    seen.append(store.offset if store.saves else None)
                self.assertEqual(seen, offsets)

    def test_a_lone_voice_is_passed_at_take(self):
        box, _, store, _ = inbox(batch(voice(9)))
        self.assertEqual(box.take(4), [])
        self.assertEqual(store.offset, 10)

    def test_ack_takes_the_core_id_and_refuses_strangers(self):
        box, _, store, _ = inbox(batch(text(11)))
        box.take(4)
        for bad in (99, True, 11.0, "tg.x", "tg.١١", "11", None, object()):
            self.assertIs(box.ack(bad), False)
        self.assertEqual(box.counts["bad_ack"], 8)
        self.assertTrue(box.ack("tg.11"))
        self.assertEqual(store.offset, 12)
        self.assertIs(box.ack("tg.11"), False)  # acked once only


class PcRaw:
    def __init__(self, *items, fail=False):
        self.items, self.fail, self.acked = list(items), fail, []

    def take(self, limit):
        if self.fail == "raise":
            raise OSError("pc")
        return tuple(self.items) if self.fail else list(self.items[:limit])

    def ack(self, value):
        self.acked.append(value)


def pc_item(rid):
    return {"id": rid, "kind": "text", "text": "pc " + rid}


class MergedTest(unittest.TestCase):
    def test_per_source_share_and_rotation(self):
        pc = PcRaw(*(pc_item("p%d" % n) for n in range(5)))
        box, _, _, _ = inbox(repeat=batch(*(text(n) for n in range(1, 6))))
        merged = tti.MergedInbox(pc, box)
        self.assertEqual(len(merged.take(4)), 4)
        firsts = [merged.take(1)[0]["id"][:1] for _ in range(4)]
        self.assertEqual(sorted(firsts), ["p", "p", "t", "t"])
        self.assertEqual(merged.take(0), [])

    def test_ack_reaches_the_right_source(self):
        pc = PcRaw(pc_item("p1"))
        box, _, store, _ = inbox(batch(text(5)))
        merged = tti.MergedInbox(pc, box)
        for raw in merged.take(4):
            merged.ack(tb._ack_value(raw))
        self.assertEqual(pc.acked, ["p1"])
        self.assertEqual(store.offset, 6)
        self.assertIs(merged.ack("p1"), False)

    def test_a_failing_source_does_not_block_the_other(self):
        for fail in ("raise", "tuple"):
            with self.subTest(fail=fail):
                box, _, _, _ = inbox(batch(text(5)))
                merged = tti.MergedInbox(PcRaw(pc_item("p1"), fail=fail), box)
                self.assertEqual([r["id"] for r in merged.take(4)], ["tg.5"])
                self.assertEqual(merged.counts, {"pc_failed": 1})
        broken = SimpleNamespace(take=lambda limit: 1 / 0, ack=lambda v: 1 / 0)
        merged = tti.MergedInbox(PcRaw(pc_item("p1")), broken)
        self.assertEqual([r["id"] for r in merged.take(4)], ["p1"])

    def test_a_pc_item_cannot_take_a_telegram_id(self):
        cases = {"tg.5": "tg..5", "tg.0": "tg..0", "tg..5": "tg...5", "tg...07": "tg....07",
                 "tg.abc": "tg.abc", "tg.": "tg.", "tg..": "tg..", "tg.5a": "tg.5a", "tg.-5": "tg.-5",
                 "TG.5": "TG.5", "Tg.5": "Tg.5", "xtg.5": "xtg.5", "tg_5": "tg_5", "p1": "p1",
                 "tg.٥": "tg.٥", "": ""}
        for enabled in (True, False):  # the same key whether Telegram is on or off
            for rid, want in cases.items():
                with self.subTest(rid=rid, enabled=enabled):
                    pc = PcRaw(pc_item(rid))
                    merged = tti.MergedInbox(pc, inbox(enabled=enabled)[0])
                    raw = merged.take(4)[0]
                    self.assertEqual((raw["id"], raw["text"]), (want, "pc " + rid))
                    self.assertNotRegex(raw["id"], r"\Atg\.[0-9]+\Z")
                    self.assertEqual(merged.counts, {"pc_tg_id": 1} if want != rid else {})
                    merged.ack(raw["id"])
                    self.assertEqual(pc.acked, [rid])  # the source gets its own id back

    def test_a_pc_retry_keeps_its_log_id_target(self):
        # retry text names a turn by its view/log id: "tg.5" is Telegram's turn, "tg..5" the PC's
        pc = PcRaw({"id": "tg.7", "kind": "retry", "text": "tg.5"}, {"id": "p2", "kind": "retry", "text": "tg..5"})
        got = tti.MergedInbox(pc, inbox()[0]).take(4)
        self.assertEqual([(r["id"], r["text"]) for r in got], [("tg..7", "tg.5"), ("p2", "tg..5")])

    def test_a_hostile_pc_item_never_raises_out_of_take(self):
        class Evil:
            def __eq__(self, other):
                raise ValueError("eq")
            __hash__ = object.__hash__

        class Key(str):
            def __hash__(self):
                return hash("id")

            def __eq__(self, other):
                raise ValueError("eq")

        odd = {"id": "tg.5", "kind": Evil(), "text": "x"}
        clash = {Key("q"): 1}
        box, _, _, _ = inbox(batch(text(9)))
        got = tti.MergedInbox(PcRaw(odd, clash), box).take(4)
        self.assertEqual([r["id"] if r is not clash else r for r in got], ["tg..5", clash, "tg.9"])

    def test_a_128_char_pc_tg_id_is_refused_not_merged(self):
        rid = "tg." + "1" * 125
        merged = tti.MergedInbox(PcRaw(pc_item(rid)), inbox()[0])
        raw = merged.take(4)[0]
        self.assertEqual((len(raw["id"]), merged.counts), (129, {"pc_tg_too_long": 1}))
        self.assertIsNone(tb.ID_RE.fullmatch(raw["id"]))

    def test_pc_tg5_and_telegram_update_5_get_two_log_keys(self):
        pc = PcRaw(pc_item("tg.5"))
        box, _, store, _ = inbox(batch(text(5, "tg metni")))
        log, brain = FakeLog(), FakeBrain()
        ports = tb.wrap(tti.MergedInbox(pc, box), log, brain, SimpleNamespace(show=[].append), FakeClock())
        tc.start(ports, tb.config(4, 40)).step()
        keys = sorted(x["key"] for x in log.lines if x["key"].startswith("in:"))
        self.assertEqual(keys, ["in:pc:tg..5", "in:pc:tg.5"])
        self.assertEqual(sorted(brain.asked), ["pc tg.5", "tg metni"])
        self.assertEqual((pc.acked, store.offset), (["tg.5"], 6))


class DisabledTest(unittest.TestCase):
    def test_off_makes_no_call(self):
        for flag in ({}, {"enabled": False}, {"enabled": 1}, {"enabled": "yes"}):
            with self.subTest(flag=flag):
                client, store, clock = Client(batch(text(1))), Store(), Clock()
                box = tti.TgInbox(client, store, CHAT, clock, **flag)
                self.assertEqual(box.take(4), [])
                self.assertIs(box.ack(1), False)
                self.assertEqual((client.calls, store.loads, store.saves, clock.calls), ([], 0, [], 0))

    def test_a_bad_allowed_chat_stays_off(self):
        for chat in ("4242", 0, -4242, True, None, 4242.0):
            with self.subTest(chat=chat):
                client, store = Client(batch(text(1))), Store()
                box = tti.TgInbox(client, store, chat, Clock(), enabled=True)
                self.assertEqual(box.take(4), [])
                self.assertEqual((client.calls, store.saves), ([], []))

    def test_a_float_clock_is_accepted_and_a_bad_one_counted(self):
        for now, want in ((1700000100.5, 1), (float("nan"), 0), (float("inf"), 0), ("1", 0)):
            with self.subTest(now=now):
                box, _, _, clock = inbox(batch(text(1)))
                clock.now = lambda: now
                self.assertEqual(len(box.take(4)), want)
                if not want:
                    self.assertEqual(box.counts, {"clock_bad": 1})


class UpdateMatrixTest(unittest.TestCase):
    def test_only_a_clean_private_text_becomes_an_item(self):
        cases = {
            "group": text(1, ctype="group"),
            "forwarded": text(2, forward_origin={"type": "user", "date": 1}),
            "bot": text(3, **{"from": {"id": CHAT, "is_bot": True}}),
            "sender": text(4, **{"from": {"id": 9, "is_bot": False}}),
            "edited": {"update_id": 5, "edited_message": text(5)["message"]},
            "too_long": text(6, "a" * 5000),
            "nul": text(7, "a\x00b"),
            "bidi": text(8, "a\u202eb"),
            "invalid_update": text(9, ""),
            "empty": text(10, " \t "),
        }
        box, _, store, _ = inbox(batch(*cases.values()))
        self.assertEqual(box.take(20), [])
        self.assertEqual(box.counts, dict.fromkeys(cases, 1))
        self.assertEqual(store.offset, 11)

    def test_bad_update_ids_give_no_item(self):
        def check(entry):
            box, _, store, _ = inbox(batch(entry))
            self.assertEqual(box.take(4), [])
            self.assertEqual(box.counts, {"bad_update_id": 1})
            self.assertEqual(store.saves, [])

        def with_id(uid):
            update = text(1)
            update["update_id"] = uid
            return update
        missing = text(1)
        del missing["update_id"]
        entries = [with_id(uid) for uid in (-1, 2**63, True, *HOSTILE_NUMBERS)]
        each(self, entries + [missing, "x", 3, None, [1]], check)

    def test_hostile_text_never_raises_and_passes_only_clean(self):
        def check(value):
            box, _, _, _ = inbox(batch(text(1, value)))
            items = box.take(4)
            self.assertIsInstance(items, list)
            dirty = "\x00" in value or any(ch in tti._BIDI for ch in value) or len(value) > tti.MAX_TEXT
            try:
                value.encode("utf-8")  # parse_update refuses unpaired surrogates
            except UnicodeEncodeError:
                dirty = True
            self.assertEqual(len(items), 0 if dirty or not value.strip() else 1)
            for item in items:
                self.assertEqual((item["kind"], item["text"]), ("text", value))
        each(self, HOSTILE_TEXT, check)


class ClientFailureTest(unittest.TestCase):
    def test_a_bad_answer_gives_nothing_and_keeps_the_offset(self):
        answers = (("client_refused", tg.Refused("x")), ("client_failed", tg.Failed("network")),
                   ("client_bad", tg.Ok("notalist")), ("client_bad", object()),
                   ("client_raised", OSError("net")))
        for kind, answer in answers:
            with self.subTest(kind=kind, answer=type(answer).__name__):
                box, client, store, _ = inbox(answer, batch(text(3)))
                self.assertEqual(box.take(4), [])
                self.assertEqual(box.counts, {kind: 1})
                self.assertEqual(store.saves, [])
                box.take(4)
                self.assertEqual([c[1]["offset"] for c in client.calls], [0, 0])

    def test_without_injected_result_types_every_answer_is_bad(self):
        bad = (None, (), list(RESULTS), RESULTS[:2], RESULTS + (tg.Ok,), (tg.Ok, tg.Refused, "Failed"),
               (tg.Ok(1), tg.Refused, tg.Failed))
        for results in bad:
            for answer in (batch(text(3)), tg.Refused("x"), tg.Failed("network")):
                with self.subTest(results=repr(results)[:60], answer=type(answer).__name__):
                    box, client, store, _ = inbox(answer, results=results)
                    self.assertEqual(box.take(4), [])
                    self.assertEqual(box.counts, {"client_bad": 1})
                    self.assertEqual((store.saves, len(client.calls)), ([], 1))

    def test_an_unreadable_store_makes_no_call(self):
        for store, kind in ((Store(fail="load"), "store_load_failed"), (Store(state="{bad"), "offset_bad")):
            with self.subTest(kind=kind):
                box, client, _, _ = inbox(batch(text(1)), store=store)
                self.assertEqual(box.take(4), [])
                self.assertEqual((box.counts, client.calls), ({kind: 1}, []))


class StoreFailureTest(unittest.TestCase):
    def test_a_failed_save_brings_the_item_again_and_the_core_logs_it_once(self):
        store = Store(fail=True)
        box, client, _, _ = inbox(repeat=batch(text(5)), store=store)
        log, brain, shown = FakeLog(), FakeBrain(), []
        ports = tb.wrap(tti.MergedInbox(PcRaw(), box), log, brain, SimpleNamespace(show=shown.append),
                        FakeClock())
        core = tc.start(ports, tb.config(4, 40))
        core.step()
        core.step()
        self.assertTrue(client.calls and all(c[1]["offset"] == 0 for c in client.calls))
        self.assertGreaterEqual(box.counts["store_failed"], 2)
        self.assertEqual([x["key"] for x in log.lines if x["key"].startswith("in:")], ["in:pc:tg.5"])
        self.assertEqual(brain.asked, ["selam"])
        store.fail = False
        core.step()
        self.assertEqual(store.offset, 6)
        self.assertEqual(brain.asked, ["selam"])


class StaticTest(unittest.TestCase):
    SOURCE = (ROOT / "jarvis" / "talk_tg_in.py").read_text(encoding="utf-8")

    def test_no_network_no_secret_no_logging(self):
        tree = ast.parse(self.SOURCE)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                mods.update(node.module if node.module != "jarvis" else "jarvis." + a.name
                            for a in node.names)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"print", "open", "eval", "exec", "__import__"})
        self.assertLessEqual(mods, {"__future__", "json", "sys", "jarvis.telegram_offset",
                                    "jarvis.telegram_wire", "jarvis.talk_boundary"})
        low = self.SOURCE.lower()
        # tests.test_telegram_client scans jarvis/ for the client module's name (code, comment, any form)
        self.assertNotIn("telegram_client", low)
        self.assertNotIn("sys.modules", low)
        self.assertNotIn("importlib", low)
        for word in ("token","environ", "getenv", "urllib", "socket", "ssl", "requests",
                     "import logging", "project_folders", "def " + "heartbeat"):
            self.assertNotIn(word, low)


class CaptionBox(unittest.TestCase):
    """An inbox with a caption wait, over fakes."""

    def box(self, *answers, put=None, store=None):
        from tests import test_talk_tg_media_in as tmi  # it imports this module: only at call time
        self.tmi, self.put = tmi, put or tmi.FakePut()
        self.store = store or Store()
        return tti.TgInbox(Client(*answers), self.store, CHAT, Clock(), enabled=True, results=RESULTS,
                           put=self.put, notice=lambda text: None, wait=tti.CAPTION_WAIT)

    def own(self, uid, key, value, **extra):
        got = media(uid, key, value)
        got["message"].update({"from": {"id": CHAT, "is_bot": False}}, **extra)
        return got

    def photo(self, uid=1):
        return self.own(uid, "photo", [{"file_id": "p%d" % uid, "width": 2, "height": 2}])

    def captions(self):
        return [(uid, rec.caption) for uid, rec in self.put.calls]


class CaptionTurnTest(CaptionBox):
    """PK5TGIN1: what the user sends right after a photo decides whose words the next text is. Negatives first."""

    def turns(self, middle):
        """(caption of the photo, texts of the turns) for photo, middle, text."""
        box = self.box(batch(self.photo(), middle, text(3, "soru")))
        items = box.take(10)
        return self.captions(), [i["text"] for i in items]

    def test_update_of_someone_else_leaves_the_photo_open(self):
        clip = {"file_id": "v", "duration": 1}
        bot = self.own(2, "video", clip)
        bot["message"]["from"]["is_bot"] = True
        other = self.own(2, "video", clip)
        other["message"]["from"]["id"] = 777
        odd = self.own(2, "video", clip)
        odd["message"]["from"]["id"] = float(CHAT)
        chat = self.own(2, "video", clip)
        chat["message"]["chat"]["id"] = 777
        odd_chat = self.own(2, "video", clip)
        odd_chat["message"]["chat"]["id"] = float(CHAT)
        group = self.own(2, "video", clip)
        group["message"]["chat"]["type"] = "group"
        for name, update in {
            "bot": bot, "sender": other, "float sender": odd, "chat": chat, "float chat": odd_chat, "group": group,
            "no sender": media(2, "video", clip), "poll": {"update_id": 2, "poll": {}},
            "message list": {"update_id": 2, "message": ["video"]},
            "chat list": {"update_id": 2, "message": {"chat": [], "video": clip}},
            "edited": {"update_id": 2, "edited_message": text(2, "eski")["message"]},
        }.items():
            with self.subTest(name=name):
                self.assertEqual(self.turns(update), ([(1, "soru")], []))

    def test_refused_message_never_leaves_the_photo_open(self):
        for key, value in (("video", {"file_id": "v"}), ("audio", {"file_id": "a"}), ("video_note", {"file_id": "n"}),
                           ("sticker", {"file_id": "s"}), ("location", {"latitude": 1, "longitude": 2})):
            with self.subTest(key=key):
                self.assertEqual(self.turns(self.own(2, key, value)), ([(1, None)], ["soru"]))

    def test_unusable_text_never_leaves_the_photo_open(self):
        for name, body in {"too_long": "a" * (tti.MAX_TEXT + 1), "nul": "a\x00b", "bidi": "a\u202eb",
                           "empty": "  "}.items():
            with self.subTest(name=name):
                self.assertEqual(self.turns(text(2, body)), ([(1, None)], ["soru"]))

    def test_forwarded_message_never_leaves_the_photo_open(self):
        for name, update in {
            "text": text(2, "haber", forward_date=1700000000),
            "photo": self.own(2, "photo", [{"file_id": "x", "width": 2, "height": 2}], forward_date=1700000000),
            "video": self.own(2, "video", {"file_id": "v"}, forward_date=1700000000),
        }.items():
            with self.subTest(name=name):
                self.assertEqual(self.turns(update), ([(1, None)], ["soru"]))

    def test_disk_fault_does_not_hand_the_text_over_twice(self):
        both = batch(self.photo(), text(2, "soru"))
        store = Store(fail=True)  # the save fails while the batch is taken: the offset stays before the photo
        box = self.box(both, both, both, store=store)
        self.put.answers = [SimpleNamespace(reason="file_full")]  # refused for good: the words are their own turn
        self.assertEqual([i["id"] for i in box.take(10)], ["tg.2"])
        self.assertFalse(box.ack(2))
        store.fail = False
        items = box.take(10)  # both come again and the queue has room now
        self.assertEqual([c for _, c in self.captions()][1:], [None])  # never the photo's caption as well
        self.assertTrue(all(i["id"] == "tg.2" for i in items))  # at most the same id: the core's log keeps it once

    def test_an_acked_text_is_no_longer_remembered(self):
        box = self.box(batch(self.photo(), text(2, "soru")), batch())
        self.put.answers = [SimpleNamespace(reason="file_full")]
        box.take(10)
        self.assertEqual(box._alone, {2})
        self.assertTrue(box.ack(2))
        box.take(10)
        self.assertEqual((self.store.offset, box._alone), (3, set()))


class LateTextTest(CaptionBox):
    """PK6TGIN1: a text that comes after the album wait ran out is a new message. Negatives first."""

    T0 = 1700000100

    def late(self, *answers, **kw):
        box = self.box(*answers, **kw)
        box._clock = SimpleNamespace(at=self.T0)
        box._clock.now = lambda: box._clock.at
        return box

    def at(self, box, seconds):
        box._clock.at = self.T0 + seconds
        return [(i["id"], i["text"]) for i in box.take(10)]

    def test_late_text_is_not_a_caption(self):
        for after in (tti.CAPTION_WAIT, tti.CAPTION_WAIT + 100, -5):  # a clock that went back counts as over too
            with self.subTest(after=after):
                box = self.late(batch(self.photo()), batch(self.photo(), text(2, "soru")))
                self.assertEqual(self.at(box, 0), [])
                self.assertEqual(self.captions(), [])
                self.assertEqual(self.at(box, after), [("tg.2", "soru")])
                self.assertEqual(self.captions(), [(1, None)])

    def test_late_text_after_a_failed_put_is_not_a_caption(self):
        box = self.late(batch(self.photo()), batch(self.photo()), batch(self.photo(), text(2, "soru")))
        self.put.answers = [self.tmi.mq.Refused("write_failed")]
        self.assertEqual(self.at(box, 0), [])
        self.assertEqual(self.at(box, 100), [])  # the wait is over, the put fails: the photo stays held
        self.assertEqual(self.at(box, 200), [("tg.2", "soru")])
        self.assertEqual(self.captions(), [(1, None), (1, None)])

    def test_text_inside_the_wait_is_still_a_caption(self):
        for after in (0, tti.CAPTION_WAIT - 1):
            with self.subTest(after=after):
                box = self.late(batch(self.photo()), batch(self.photo(), text(2, "soru")))
                self.assertEqual(self.at(box, 0), [])
                self.assertEqual(self.at(box, after), [])
                self.assertEqual(self.captions(), [(1, "soru")])

    def test_a_caption_whose_put_failed_stays_the_caption_after_the_wait(self):
        both = batch(self.photo(), text(2, "soru"))
        box = self.late(batch(self.photo()), both, both)
        self.put.answers = [self.tmi.mq.Refused("write_failed")]
        self.assertEqual(self.at(box, 0), [])
        self.assertEqual(self.at(box, 1), [])  # inside the wait: joined, but the queue could not write
        self.assertEqual(self.at(box, 200), [])
        self.assertEqual(self.captions(), [(1, "soru"), (1, "soru")])

    def test_a_late_text_stays_a_turn_when_the_clock_goes_back(self):
        both = batch(self.photo(), text(2, "soru"))
        box = self.late(batch(self.photo()), both, both)
        self.put.answers = [self.tmi.mq.Refused("write_failed")]
        self.assertEqual(self.at(box, 0), [])
        self.assertEqual(self.at(box, 100), [("tg.2", "soru")])
        self.assertEqual(self.at(box, 1), [("tg.2", "soru")])  # the same id: the core's log keeps it once
        self.assertEqual(self.captions(), [(1, None), (1, None)])

    def test_a_used_caption_is_never_a_turn_while_an_older_text_is_unanswered(self):
        """PK6TGIN1FIX F1: the offset stays at text 1, so every poll brings the photo and its words again."""
        scan = self.own(2, "document", {"file_id": "d", "file_name": "a.pdf", "mime_type": "application/pdf"})
        older = [("tg.1", "eski")]
        for name, file in (("photo", self.photo(2)), ("document", scan)):
            for after in (tti.CAPTION_WAIT, tti.CAPTION_WAIT + 100, -5):  # -5: the clock went back
                with self.subTest(name=name, after=after):
                    both = batch(text(1, "eski"), file, text(3, "soru"))
                    box = self.late(batch(text(1, "eski"), file), both, both, both)
                    self.assertEqual(self.at(box, 0), older)
                    self.assertEqual(self.at(box, 1), older)  # inside the wait: the words are the caption
                    self.assertEqual(self.at(box, after), older)
                    self.assertEqual(self.at(box, after + 100), older)
                    self.assertEqual(self.captions(), [(2, "soru")] * 3)
                    self.assertTrue(box.ack(1))
                    self.assertEqual(self.store.offset, 4)  # all three are done

    def test_a_caption_written_late_is_never_a_turn_while_an_older_text_is_unanswered(self):
        both = batch(text(1, "eski"), self.photo(2), text(3, "soru"))
        box = self.late(batch(text(1, "eski"), self.photo(2)), both, both, both)
        self.put.answers = [self.tmi.mq.Refused("write_failed")]
        for seconds in (0, 1, 100, 200):  # joined at 1, written at 100
            self.assertEqual(self.at(box, seconds), [("tg.1", "eski")])
        self.assertEqual(self.captions(), [(2, "soru")] * 3)

    def test_the_worker_gets_a_used_caption_only_with_its_photo(self):
        """The same through the intake thread's round and the real queue, one round every half second."""
        from jarvis import talk_tg_media_queue as mq
        from jarvis import talk_tg_wire as ttw
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        queue = mq.MediaQueue(Path(tmp.name) / mq.QUEUE_NAME)
        self.addCleanup(queue.close)  # LIFO: closed before tmp.cleanup
        both = batch(text(1, "eski"), self.photo(2), text(3, "soru"))
        box = self.late(batch(text(1, "eski"), self.photo(2)), *[both] * 31, put=queue.put)  # one per round
        intake = ttw.Background(box, self.store)
        for half in range(31):
            box._clock.at = self.T0 + half / 2
            intake._round()
            self.assertEqual(sorted(intake._admitted), [1], "second %s" % (half / 2))
        self.assertEqual(intake.rounds, 31)
        self.assertEqual(queue.get(2).descriptor.caption, "soru")
        self.assertTrue(intake.ack(1))
        intake._round()  # acks text 1 to the inbox: the offset passes the photo and its words
        self.assertEqual((self.store.offset, intake._admitted), (4, {}))
